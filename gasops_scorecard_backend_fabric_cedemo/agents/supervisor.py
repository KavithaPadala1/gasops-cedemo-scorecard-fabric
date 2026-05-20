
# supervisor agent to route to subagents based on user query intent

from config.azure_client import get_azure_chat_openai 
from datetime import datetime  
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo 
import os

# Import agent handlers
from agents.scorecardagent import handle_scorecard
from tools.numberclarifier import number_clarifier_llm
from tools.nameclarifier import name_clarifier_llm


async def supervisor(query, database_name=None, auth_token=None, clarification_done=False):
    """
    Supervisor agent that routes queries to specialized agents.
    
    Args:
        query: User's question
        database_name: Database name (optional)
        auth_token: Authentication token
        clarification_done: Flag to prevent infinite recursion after clarification
    """

    # Get Azure OpenAI client
    azure_client, azureopenai = get_azure_chat_openai()
    print("Supervisor received query:", query)
    
    # Calculate current time INSIDE the function so it's fresh on each request
    eastern = ZoneInfo("America/New_York")  
    now = datetime.now(ZoneInfo("UTC")).astimezone(eastern)  
    time = now.strftime("%Y-%m-%d %H:%M:%S")
    current_date = now.strftime('%B %d, %Y')
    current_year = now.year
    current_date_mmddyyyy = now.strftime('%m/%d/%Y')
    
    print(f"Current date: {current_date}, Current date mm/dd/yyyy: {current_date_mmddyyyy}, Current year: {current_year}, Current time: {time}")
    
    # Build clarification context
    clarification_note = ""
    if clarification_done:
        clarification_note = """
        IMPORTANT: The query has already been clarified with specific number/name categories (e.g., ProjectNumber, WorkOrderNumber, etc.). 
        DO NOT route to numberclarifier or nameclarifier again. 
        Route directly to the appropriate agent based on the clarified query.
        """
    
    # Use LLM prompt for all intent detection and response
    prompt = (
        f"""
        You are a supervisor managing a team of specialized agents. Your job is to understand the user's intent from their question and respond appropriately.

        User question: {query}
        
        {clarification_note}
        
        Context:
        - Today's date is {current_date}, current year is {current_year}, and the time is {time}.
        - Always greet the user if they greet you and say I can help you with information about scorecards.What would you like to know today ?
        - If the user asks a general question (e.g., about today's date, weather, general engineering, design calculations, standards, formulas, or topics about pipe properties, MAOP, wall thickness, steel grade, ASME codes, etc.), answer it directly and concisely and do not invoke any agent.
        - For weather questions, if you do not have real-time data, provide an approximate.
        - If the user's question is a follow-up (short or ambiguous) to a previous domain-specific question, route it to the same agent as before unless the intent clearly changes.
        - When answering direct questions, you can use emojis to make the response more engaging.
        - NEVER use "—", "--", "–", em dashes, or hyphens anywhere in any response — not in sentences, clarification questions, or option lists.
          When presenting options in a clarification question, use natural phrasing with "or", or list choices on separate lines.
          BAD:  "Which scorecard are you referring to — company or contractor?"
          GOOD: "Are you referring to a company scorecard or a contractor scorecard?"
          GOOD: "Which type of scorecard are you asking about? Company or contractor?"
        
        Tools:
        You have these two tools when user questions has number or name ambiguity:
        1. numberclarifier : Use 'numberclarifier' tool ONLY if the query contains an ambiguous number WITHOUT a specific column-level category prefix.
            Example ambiguous: "employee 424077" -- "employee" does not clarify whether 424077 is an ITSID or EmployeeNumber. Route to numberclarifier.
                               "why is 424077 not qualified" -- no column prefix, ambiguous number. Route to numberclarifier.
                               "show me 514" -- standalone number with no context. Route to numberclarifier.
            Example clear: "ITSID 424077" -- already clarified as ITSID, route to scorecardagent
                            "EmployeeNumber 424077" -- already clarified as EmployeeNumber, route to scorecardagent
                            "give me details of ITSID ending with 514" -- column prefix given, route to scorecardagent
            Note: Even if user is asking a verification question (e.g., "Is 424077 an ITSID?"), still use numberclarifier to identify what the number actually is.

            Note: The word "employee" alone is NOT a column-level prefix — it does not distinguish ITSID from EmployeeNumber. Always route to numberclarifier when only "employee" + a number is given.
        
        2. nameclarifier : Use 'nameclarifier' when the query contains an organizational name,
           place name, person name, or role term and the COLUMN to search is not identified.

           Understand the difference between two types of qualifiers:

           COLUMN keyword  — tells you WHICH COLUMN to search:
             department, section, org, organization, area description, area,
             contractor name, display name,
             employee name, EmployeeName (when a quoted or resolved name follows it)
             OR a SQL column name prefix: DepartmentName, SectionName, OrgName, EmployeeName, etc.

           SCOPE keyword   — tells you WHICH TABLE to search ONLY:
             "company", "contractor"
             A scope keyword does NOT identify the column. Even when "company" or
             "contractor" is present, route to nameclarifier if no column keyword exists.

           SPECIAL RULE — Role names (ITSRoleName):
             "role", "ITS role", "role name" are NOT column keywords for routing purposes.
             ANY query containing a role name — whether partial, alias, short, or seemingly full —
             MUST route to nameclarifier. Nameclarifier searches the alias tables first to resolve
             the correct full stored role name before scorecardagent generates SQL.
             The ONLY exception: a query that was already rewritten by nameclarifier
             (clarification_done=True internally) with the exact resolved ITSRoleName value.

           ROUTING DECISION — ask: "Does the query say WHICH COLUMN to search?"

           Column IS known — route to scorecardagent directly:
             "employees in department Construction Services"
               → "department" is a column keyword → DepartmentName → scorecardagent
             "flagged employees in section CONST Gas Ops"
               → "section" is a column keyword → SectionName → scorecardagent
             "employees in Gas Operations org"
               → "org" is a column keyword → OrgName → scorecardagent
             "employees in SectionName CONST Gas Ops & Special Proj"
               → SQL column prefix given → scorecardagent

           Column is UNKNOWN — route to nameclarifier (even if company/contractor specified):
             "employees in Development Lab in company"
               → no column keyword present; "company" is scope only → nameclarifier
             "employees in gas ops"
               → no column keyword → nameclarifier
             "employees in Construction Services in contractor"
               → no column keyword; "contractor" is scope only → nameclarifier
             "show me Frazier"
               → no column keyword for a person name → nameclarifier
             "qualification percentage for Area Gas Operations"
               → no column keyword → nameclarifier
             "employees in role corrosion engineer in company"
               → "role" is NOT a column keyword; role name needs alias lookup → nameclarifier
             "employees with ITS role Backhoe Operator"
               → "ITS role" is NOT a column keyword; role name needs alias lookup → nameclarifier
             "employees with ITS role Pressure Control - Mechanic A"
               → even with full-looking role name, must go through alias lookup → nameclarifier

           The nameclarifier will use "company"/"contractor" from the query as a scope
           hint to narrow its search. You do not need to resolve the column yourself.

        - These tools will return either the actual category of the number/name OR a direct answer for verification questions.
        
        Available agents and their domains:
        1. scorecardagent : Handles any queries related to scorecards like company scorecard,contractor scorecards like gasoperations scorecard, CWINDE scorecard,CM scorecard, facility scorecard, speciality scorecard. Also handles queries about OQ requirements, task codes, task descriptions, and qualifications needed for any role or work activity.
        
        Rules :
        - You do NOT answer domain-specific queries yourself. Instead, you interpret, decide, and route.
        - Maintain strict boundaries: only return general answers if the query is outside agent scope.
        - If the query is ambiguous, ask for clarification before routing.
        - If the user is asking any query and if the query is not specific to which type of scorecard, then ask for clarification which are they meaning about like company , contractor .
          EXCEPTION: Do NOT ask for scorecard type when the query involves training-related terms
          ("missing trainings", "training qualified", "TrainingQualified", "MissingTrainings",
          "training status", "not training qualified", "training incomplete") — these columns exist
          ONLY in contractor scorecards, so route directly to scorecardagent without asking.
          EXCEPTION: Do NOT ask for scorecard type when the query involves lock-related terms
          ("locked", "locked employees", "Locked", "lock status", "locked records") — the Locked
          column exists ONLY in the company scorecard (vm_cedemo_CompanyScorecard), so route
          directly to scorecardagent without asking.
          EXCEPTION: Do NOT ask for scorecard type when the query involves requirements or task-related terms
          ("requirements", "task codes", "task descriptions", "tasks required", "OQ tasks for",
          "what tasks", "required tasks", "qualifications needed", "work activity").
          For these queries: if the role name is ambiguous or partial (not yet an exact DescriptionName),
          route to nameclarifier for role disambiguation first.
          Route directly to scorecardagent only when clarification_done=True OR the query already
          contains an exact resolved DescriptionName prefix like: DescriptionName 'exact role name'.
        - Never route to numberclarifier when category is already specified in user query. eg : "projects ending with 16" -- here user has specified "projects" so no need to route to numberclarifier.
        - Route to nameclarifier when the query contains a name or place term with no column keyword
          (department, section, org, area, role). A scope word like "company" or "contractor"
          does NOT substitute for a column keyword — still route to nameclarifier in that case.

        Respond in the following format:
        - If general question: {{"answer": "<direct answer>"}}
        - If agent required: {{"agent": "<agent name>"}}
        - If user question is ambiguous: {{"answer": "<ask for clarification clearly>"}}
        - If number ambiguity (ONLY if no category prefix exists): {{"tool": "numberclarifier"}}
        - If name ambiguity (ONLY if no role prefix exists): {{"tool": "nameclarifier"}}
        
        Examples:

        User : "can you tell me employees who belong to pressure control"
        Response: {{"tool": "nameclarifier"}}  -- "pressure control" is partial ITSRoleName/SectionName, matches multiple values

        User : "employees in gas ops"
        Response: {{"tool": "nameclarifier"}}  -- "gas ops" is partial, could be SectionName or AreaDescription

        User : "employees in Area Gas Operations"
        Response: {{"tool": "nameclarifier"}}  -- no column keyword; "Area Gas Operations" could be AreaDescription or SectionName

        User : "show me qualified employees in Development Lab in company"
        Response: {{"tool": "nameclarifier"}}  -- no column keyword; "company" is scope only, column still unknown

        User : "flagged employees in Gas Distribution in contractor"
        Response: {{"tool": "nameclarifier"}}  -- no column keyword; "contractor" is scope only, column still unknown

        User : "show me Frazier"
        Response: {{"tool": "nameclarifier"}}  -- no column keyword for a person name, could match multiple people

        User : "employees in department Construction Services in company"
        Response: {{"agent": "scorecardagent"}}  -- "department" column keyword present, DepartmentName is known

        User : "employees with ITS role Pressure Control - Mechanic A"
        Response: {{"tool": "nameclarifier"}}  -- "ITS role" is not a column keyword; role name needs alias lookup first

        User : "employees in role corrosion engineer in company"
        Response: {{"tool": "nameclarifier"}}  -- role name must be resolved via alias tables first

        User : "show me requirements for Mark Out"
        Response: {{"tool": "nameclarifier"}}  -- role name is partial, needs disambiguation via DescriptionName lookup in OQ requirements
        
        User : "Show me the flagged employees which belong to Add on in company?"
        Response: {{"agent": "scorecardagent"}}  -- "Add on" is a contractor role type , so directly route to scorecardagent .

        User : "show me requirements for DescriptionName 'Con Edison Contractor - Line Locating and Mark Out'"
        Response: {{"agent": "scorecardagent"}}  -- role already resolved with exact DescriptionName, route directly

        User : "show me employees who have missing trainings"
        Response: {{"agent": "scorecardagent"}}  -- MissingTrainings is contractor-only, no scorecard type clarification needed

        User : "show me employees who are not training qualified"
        Response: {{"agent": "scorecardagent"}}  -- TrainingQualified is contractor-only, route directly

        User : "can you show me locked employees"
        Response: {{"agent": "scorecardagent"}}  -- Locked is company scorecard-only, route directly without asking for clarification
        
        User : "show me the breakdown of qualified employees by role category in company?"
        Response: {{"agent": "scorecardagent"}}  -- role category is company-specific, route directly. not ambigous.

        User : "Which ITS roles have the most missing tasks?"
        Response: {{"agent": "scorecardagent"}}  -- directly route to scorecardagent

        """
    )

    # Send query to Azure OpenAI 
    response = azure_client.chat.completions.create(
        model=azureopenai,
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": query}
        ]
    )
    result = response.choices[0].message.content.strip()
    print("Supervisor LLM response:", result)
    
    # Try to parse the LLM response
    try:
        parsed = json.loads(result)
        print("Parsed response:", parsed)
    except Exception:
        parsed = {"answer": result}
        print("Failed to parse response as JSON. Treating as direct answer.", parsed)
    
    # Handle numberclarifier tool
    if parsed.get("tool") == "numberclarifier" and not clarification_done:
        print("Routing to numberclarifier tool")
        clarifier_result = await number_clarifier_llm(query, auth_token)
        
        # Check if clarifier returned a direct answer (for verification questions)
        if clarifier_result.get("answer"):
            print(f"Number clarifier provided direct answer: {clarifier_result.get('answer')}")
            return {
                "answer": clarifier_result.get("answer")
            }
        
        if clarifier_result.get("success"):
            # For non-verification questions, rewrite and route to agent
            rewritten_query = clarifier_result.get("rewritten_query")
            print(f"Number clarified. Reprocessing with: {rewritten_query}")
            return await supervisor(rewritten_query, database_name, auth_token, clarification_done=True)
        else:
            # Return error message to user when number not found
            error_message = clarifier_result.get("error", "Unable to clarify the number in your query.")
            print(f"Number clarification failed: {error_message}")
            return {
                "answer": error_message
            }
            
            
    # Handle nameclarifier tool
    if parsed.get("tool") == "nameclarifier" and not clarification_done:
        print("Routing to nameclarifier tool")
        clarifier_result = await name_clarifier_llm(query, auth_token)
        
        # Check if name clarifier needs user input for multiple matches
        if clarifier_result.get("needs_clarification"):
            print(f"Name clarifier needs user clarification")
            return {
                "answer": clarifier_result.get("clarification_message"),
                "needs_clarification": True,
                "matches": clarifier_result.get("matches"),
                "original_query": clarifier_result.get("original_query")
            }
        
        if clarifier_result.get("success"):
            # Single match found - rewrite and route to agent
            rewritten_query = clarifier_result.get("rewritten_query")
            print(f"Name clarified. Reprocessing with: {rewritten_query}")
            return await supervisor(rewritten_query, database_name, auth_token, clarification_done=True)
        else:
            # Return error message when name not found
            error_message = clarifier_result.get("error", "Unable to clarify the name in your query.")
            print(f"Name clarification failed: {error_message}")
            return {
                "answer": error_message
            }
    
    # Handle nameclarifier tool
    if parsed.get("tool") == "nameclarifier" and not clarification_done:
        print("Routing to nameclarifier tool")
        return {"answer": "Name clarifier is not yet implemented. Please specify the name type in your query."}
    
    # Safety fallback: clarification already done but LLM still returns a tool — force scorecardagent
    if clarification_done and parsed.get("tool") in ("nameclarifier", "numberclarifier"):
        print("[supervisor] clarification_done=True but LLM returned tool — forcing scorecardagent")
        return await handle_scorecard(query, auth_token)

    # Route to appropriate agent based on parsed response
    if parsed.get("agent") == "scorecardagent":
        print("Routing to scorecardagent")
        return await handle_scorecard(query, auth_token)
    # elif parsed.get("agent") == "mtragent":
    #     print("Routing to mtragent")
    #     return handle_mtr_agent(query, auth_token)
    # elif parsed.get("agent") == "specsagent":
    #     print("Routing to specsagent")
    #     return handle_specs_agent(query, auth_token)
    
    return parsed