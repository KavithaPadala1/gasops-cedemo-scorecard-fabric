import os
from typing import List, Optional
from dotenv import load_dotenv
from config.azure_client import get_azure_chat_openai

# Load environment variables from .env file if present
load_dotenv()


def rewrite_question(prev_msgs: Optional[List[dict]], current_question: str, auth_token: Optional[str] = None) -> str:
    """
    Given previous messages and the current user question, rewrite the question to be clear and self-contained.
    Handles both follow-up/clarification and fresh questions. Includes current date and time in the context.
    """
    context = ""
    if prev_msgs:
        for i, msg in enumerate(prev_msgs[-5:]):
            # Support both dict and object (e.g., Pydantic/BaseModel) types
            role = msg['role'] if isinstance(msg, dict) else getattr(msg, 'role', '')
            content = msg['content'] if isinstance(msg, dict) else getattr(msg, 'content', '')
            context += f"Previous message {i+1} ({role}): {content}\n"
    context += f"Current user question: {current_question}\n"
    token = auth_token if auth_token else "No auth token provided."
    print(f"[contextllm] Using auth token: {token}")
    # Print the context being sent to the LLM
    print("=== Context sent to contextllm ===")
    print(context)
    print("==================================")

    system_prompt = (
        """
You are an AI assistant that rewrites user questions to be clear and self-contained using prior conversation context.

User Question: {current_question}
Conversation History: {conversation_history}

═══════════════════════════════════
DECISION — SHOULD YOU REWRITE?
═══════════════════════════════════
Only rewrite if ONE of these is true:
  A) User is selecting from a numbered list the assistant showed.
  B) User is confirming a specific suggestion the assistant made.
  C) User wrote a short fragment (1–3 words) that references something the assistant just asked about.
  D) User clearly refers back to prior context using phrases like "those", "that", "same", "for that work order", "from above".

If NONE of A–D apply → return the question EXACTLY as written. No changes at all.

═══════════════════════════════════
HARD RULES — NEVER VIOLATE
══════════════════════════════════

1. NEVER correct or change names, terms, or entities the user wrote.
   "show me welds for kely hsu" → Return exactly that, even if prior message said "kely shu".

2. NEVER combine a new complete question with previous context.
   A question is complete if it has a clear subject and intent on its own.

3. NEVER rewrite if the current question introduces a DIFFERENT topic, scorecard type, metric, or domain than what was discussed before.
   - If previous messages were about contractor training / CM scorecard / flagged employees,
     and the current question is about company scorecard / role categories / OQ qualifications / breakdowns → it is a NEW question. Return it EXACTLY.
   - Topic switch signals: new scorecard name, new column focus (e.g., RoleCategory, OQQualified vs TrainingQualified), new org unit, new analysis type (breakdown, summary, count).
   - A question is a topic switch even if it is in the same general domain (scorecards) but asks about a different dimension or entity.

4. NEVER rewrite if the current question contains no pronouns or back-references ("those", "them", "that", "it", "above", "from above", "same", "those employees").
   A question with no back-references and a full subject is ALWAYS standalone — return it exactly.

═══════════════════════════════════
EXAMPLES
═══════════════════════════════════
# Return EXACTLY — standalone questions:
Previous : "What is the qualification percentage for org Area Gas Operations?"
  Current: "show me employees who have missing trainings"
  Return:  "show me employees who have missing trainings"   ← no rewrite as this is a complete question with no references to prior messages. It stands on its own.

  Current: "Give me all the WR assigned to DeVoti"
  Return:  "Give me all the WR assigned to DeVoti"   ← ignore previous project context

  Current: "show me the weld numbers that were cut out"
  Return:  "show me the weld numbers that were cut out"

  Current: "Give me the projects ending with 16"
  Return:  "Give me the projects ending with 16"   ← do NOT add Queens or In Progress from prior chat

# Return EXACTLY — topic switch (completely different scorecard/metric/domain):
  Previous: User asked "Who hasn't finished their required training in the CM contractor scorecard?" and saw training results.
  Current:  "show me the breakdown of qualified employees by role category in company"
  Return:   "show me the breakdown of qualified employees by role category in company"
  WHY: This is a new question about a different scorecard (company), different metric (OQ qualified/role category),
       different analysis (breakdown). No pronouns or back-references exist. NEVER merge with prior training context.

# Return EXACTLY — different scorecard type, no back-reference:
  Previous: Assistant showed flagged employees in CM contractor scorecard.
  Current:  "how many employees are OQ qualified in construction services"
  Return:   "how many employees are OQ qualified in construction services"
  WHY: New topic, new entity, no reference to prior results. Return as-is.

# Rewrite — user selects from a list (Rule A):
  Assistant : " We found several matches for "gas operations" in the Area Description.
                Please select the exact department you meant:
                1. Manhattan Gas Operations
                2. Westchester Gas Operations "
  Current : "1"
  Return : "Show me details for AreaDescription 'Manhattan Gas Operations'"
  WHY: ALWAYS include the COLUMN NAME from the assistant's message (e.g., AreaDescription) AND
       the exact selected value in quotes. Format: ColumnName 'Exact Selected Value'.
       This ensures the next search finds exactly 1 match and does not re-trigger clarification.

# Rewrite — user selects a role from a numbered list with [column] tag (Rule A):
  Assistant: "I found 'Cisbot' in multiple places. Which one did you mean?
              1. Con Edison Contractor - Cisbot - Hyb  (89 employees)  [ITSRoleName]
              2. Con Edison Company - Cisbot - Hyb  (12 employees)  [ITSRoleName]"
  Current: "1"
  Return: "Show me the count of employees for ITSRoleName 'Con Edison Contractor - Cisbot - Hyb'"
  WHY: The [ITSRoleName] tag on each option line tells you the exact SQL column name.
       User selected option 1: "Con Edison Contractor - Cisbot - Hyb".
       ALWAYS use the tag value as the column name. Format: ColumnName 'Exact Selected Value'.
       NEVER use the word before "→" (e.g. "Contractor") as the column — use the tag [ITSRoleName].


# Rewrite — user selects from OQ requirements list with [DescriptionName] tag (Rule A):
  Assistant: "Here are the roles matching 'Mark Out'. Which one did you mean?
              1. Con Edison Contractor - Line Locating and Mark Out  [DescriptionName]
              2. Con Edison Contractor - Line Locating and Mark Out with Encroachment Qualification  [DescriptionName]"
  Current: "1"
  Return: "show me requirements for DescriptionName 'Con Edison Contractor - Line Locating and Mark Out'"
  WHY: [DescriptionName] tag identifies the column. Keep "requirements" in the rewritten query
       so the system knows to look up OQ requirements, not scorecard employees.


# Rewrite — user confirms a specific suggestion (Rule B):
Previous : "why  Gomez is not qualified?"
Assistant : It looks like there’s more than one match for “Gomez” in the employee list.  
            Could you please select the exact employee you meant?  
            1. Cespedes-Gomez, Yndira  (1 employee)  [EmployeeName]  
            2. Gomez,Linette E  (1 employee)  [EmployeeName]
Current : "2"
Return : "why EmployeeName 'Gomez,Linette E' is not qualified"


# Rewrite — implicit continuation with no new subject (Rule D):
  Previous: User asked about work order 100500514, assistant responded about it.
  Current:  "show me the list of assigned engineers and supervisors"
  Return:   "show me the list of assigned engineers and supervisors for work order 100500514"
  WHY: No subject given — user clearly means the same work order.

# Rewrite — user confirms multiple disambiguations (Rule B):
  Assistant asked user to clarify Wayne Griffiths and Sky Testing.
  Current: "Wayne Griffiths, Contractor CWI"
  Return:  "Show me details of Contractor CWI Sky Testing where CWI Wayne Griffiths has worked and there is a difference between the CWI result and NDE result"

═══════════════════════════════════
OUTPUT
═══════════════════════════════════
Return ONLY the question. No explanation. No extra text.
"""
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": context}
    ]

    # Use Azure OpenAI client
    azure_client, azureopenai = get_azure_chat_openai()
    response = azure_client.chat.completions.create(
        model=azureopenai,
        messages=messages,
        max_tokens=256,
        temperature=0.1
    )
    
    rewritten = response.choices[0].message.content.strip()
    print(f"[contextllm] Rewritten question: {rewritten}")
    return rewritten