from config.azure_client import get_azure_chat_openai
from tools.sql_executor import execute_sql_query
import json
import re


async def number_clarifier_llm(query: str, auth_token=None):
    """
    Identifies the category of an ambiguous number in the user query.
    Can either rewrite the query for routing OR answer verification questions directly.
    
    Args:
        query: User's original query containing an ambiguous number
        auth_token: Authentication token for database access
    
    Returns:
        dict: Contains either rewritten query OR direct answer for verification questions
    """
    
    # Get Azure OpenAI client
    azure_client, azureopenai = get_azure_chat_openai()
    
    # Schema for number categories
    schema = """
    
    TABLE: vm_cedemo_CompanyScorecard
    - ITSID (varchar): Employee IT system ID used for login and tracking (e.g., 424077).
    - EmployeeNumber (varchar): Unique employee identification number (may look similar to ITSID).
    """
    
    # Prompt for LLM to generate SQL query
    prompt = f"""
    You are a number classifier that identifies ambiguous numbers in user queries related to company scorecard .
    
    User Query: {query}
    
    {schema}
    
    Your task:
    1. Extract the ambiguous number from the query
       CRITICAL: Extract the COMPLETE identifier including ALL parts:
       - If the identifier has multiple words or alphanumeric parts, extract ALL of them together
       - Examples:
         * "why is employee 424077 not qualified" → extract as "424077"
         * "show me scorecard for 372111" → extract as "372111"
         * "is 424077 an ITSID?" → extract as "424077"
         * "show me details for employee number 1000234" → extract as "1000234"
       - Keep spaces and hyphens in the extracted identifier exactly as they appear
       
    2. Generate a SQL query to check two categories with FUZZY MATCHING to execute in SQL Server (Microsoft Fabric Data Warehouse)
    
    Generate a combined SQL query with UNION that handles fuzzy matching:
    
    IMPORTANT: Use SQL Server syntax with '+' for string concatenation (NOT '||').

    SELECT COUNT(*) as count, 'ITSID' as category, MAX(ITSID) as matched_value
    FROM vm_cedemo_CompanyScorecard
    WHERE REPLACE(REPLACE(ITSID, '-', ''), ' ', '') = REPLACE(REPLACE('<number>', '-', ''), ' ', '')
    UNION ALL
    SELECT COUNT(*) as count, 'EmployeeNumber' as category, MAX(EmployeeNumber) as matched_value
    FROM vm_cedemo_CompanyScorecard
    WHERE REPLACE(REPLACE(EmployeeNumber, '-', ''), ' ', '') = REPLACE(REPLACE('<number>', '-', ''), ' ', '')
    
    Return your response as JSON only, without markdown formatting:
    {{
        "number": "<extracted number>",
        "sql_query": "<the complete SQL query>"
    }}
    """
    
    # Get SQL query from LLM
    response = azure_client.chat.completions.create(
        model=azureopenai,
        messages=[
            {"role": "system", "content": "You are a SQL query generator that identifies number categories with fuzzy matching. Return only valid JSON without markdown formatting."},
            {"role": "user", "content": prompt}
        ],
        temperature=0
    )
    
    result = response.choices[0].message.content.strip()
    print("Number Clarifier LLM response:", result)
    
    try:
        # Clean the response - remove markdown code blocks if present
        cleaned_result = result
        if result.startswith("```"):
            cleaned_result = re.sub(r'^```(?:json)?\s*\n', '', result)
            cleaned_result = re.sub(r'\n```\s*$', '', cleaned_result)
            cleaned_result = cleaned_result.strip()
            print("Cleaned response:", cleaned_result)
        
        parsed = json.loads(cleaned_result)
        number = parsed.get("number")
        sql_query = parsed.get("sql_query")
        
        if not sql_query:
            return {
                "success": False,
                "error": "Oops! 🤔 I had trouble understanding that number. Could you try again with a clearer format?"
            }
        
        print(f"Executing combined query with fuzzy matching: {sql_query}")
        
        try:
            # Execute SQL query
            results = execute_sql_query(sql_query)
            
            # Collect ALL categories with count > 0 (do not break on first match)
            found_matches = []
            for row in results:
                count = row.get("count", 0)
                category = row.get("category")
                print(f"Category '{category}': count = {count}")
                if count > 0:
                    matched_value = row.get("matched_value", number)
                    print(f"Found match: {category} (count: {count}), matched value: {matched_value}")
                    found_matches.append({"category": category, "matched_value": matched_value})

            if len(found_matches) == 1:
                # Single match — route or answer as before
                return await handle_clarification_result(
                    query, number,
                    found_matches[0]["matched_value"],
                    found_matches[0]["category"]
                )
            elif len(found_matches) > 1:
                # Multiple matches — ask user to disambiguate
                return await handle_multiple_number_matches(query, number, found_matches)
            else:
                # Number not found in any category
                return {
                    "success": False,
                    "error": f"Sorry, I couldn't find '{number}' in our system. 😔\n\n"
                           f"I checked:\n"
                           f"  • Employee ITSID\n"
                           f"  • Employee Numbers\n\n"
                           f"Could you please:\n"
                           f"  ✓ Double-check the number for typos\n"
                           f"  ✓ Make sure it's a valid number\n\n"
                           f"I'm here to help! 💪"
                }
                
        except Exception as sql_error:
            print(f"SQL execution error: {sql_error}")
            # Full UNION query failed (weld/project tables missing from this DB).
            # Fall back to scorecard-only ITSID/EmployeeNumber lookup.
            if number:
                try:
                    safe_number = number.replace("'", "''")
                    fallback_sql = f"""
SELECT COUNT(*) as count, 'ITSID' as category, MAX(ITSID) as matched_value
FROM vm_cedemo_CompanyScorecard
WHERE REPLACE(REPLACE(ITSID, '-', ''), ' ', '') = REPLACE(REPLACE('{safe_number}', '-', ''), ' ', '')
UNION ALL
SELECT COUNT(*) as count, 'EmployeeNumber' as category, MAX(EmployeeNumber) as matched_value
FROM vm_cedemo_CompanyScorecard
WHERE REPLACE(REPLACE(EmployeeNumber, '-', ''), ' ', '') = REPLACE(REPLACE('{safe_number}', '-', ''), ' ', '')"""
                    print(f"Trying scorecard-only fallback for: {number}")
                    fallback_results = execute_sql_query(fallback_sql)

                    found_matches = []
                    for row in fallback_results:
                        if row.get("count", 0) > 0:
                            found_matches.append({
                                "category": row.get("category"),
                                "matched_value": row.get("matched_value", number)
                            })

                    if len(found_matches) == 1:
                        return await handle_clarification_result(
                            query, number,
                            found_matches[0]["matched_value"],
                            found_matches[0]["category"]
                        )
                    elif len(found_matches) > 1:
                        return await handle_multiple_number_matches(query, number, found_matches)
                    else:
                        return {
                            "success": False,
                            "error": f"Sorry, I couldn't find **{number}** in our system. 😔\n\n"
                                   f"Could you please double-check the number for typos?\n\n"
                                   f"I'm here to help! 💪"
                        }
                except Exception as fallback_error:
                    print(f"Scorecard fallback also failed: {fallback_error}")

            return {
                "success": False,
                "error": f"Oops! 😅 I ran into a technical hiccup while searching for that number.\n\n"
                       f"Don't worry though - let's try again! If this keeps happening, please reach out to support."
            }
            
    except json.JSONDecodeError as e:
        print(f"JSON parsing error: {str(e)}")
        return {
            "success": False,
            "error": "Sorry! 🤖 I'm having trouble processing that request. Could you rephrase your question?"
        }
    except Exception as e:
        print(f"Error in number clarifier: {str(e)}")
        return {
            "success": False,
            "error": "Oops! Something unexpected happened. 😓 Let's try that again, shall we?"
        }


async def handle_multiple_number_matches(original_query: str, user_number: str, found_matches: list):
    """
    Called when the same number is found in multiple categories (e.g., ITSID and EmployeeNumber both match).
    Asks the user which one they meant.
    """
    options = "\n".join([
        f"  {i+1}. **{m['category']}** → `{m['matched_value']}`"
        for i, m in enumerate(found_matches)
    ])
    category_names = " or ".join([f"**{m['category']}**" for m in found_matches])
    return {
        "answer": (
            f"I found **{user_number}** in multiple places. 🤔 Could you clarify which one you mean?\n\n"
            f"{options}\n\n"
            f"Please reply with {category_names} to continue."
        )
    }


async def handle_clarification_result(original_query: str, user_number: str, matched_value: str, found_category: str):
    """
    Uses LLM to determine if this is a verification question or a data query.
    Returns either a direct answer OR a rewritten query for routing.
    
    Args:
        original_query: User's original question
        user_number: Number user typed
        matched_value: Actual database value
        found_category: Category found (ITSID or EmployeeNumber)
    
    Returns:
        dict: Either {"answer": "..."} for verification OR {"success": True, "rewritten_query": "..."} for routing
    """
    
    azure_client, azureopenai = get_azure_chat_openai()
    
    prompt = f"""
    You are an intelligent query analyzer. Analyze the user's question and the clarification result.
    
    Original User Query: {original_query}
    User's Number: {user_number}
    Actual Database Value: {matched_value}
    Found Category: {found_category}
    
    Determine the user's intent:
    
    1. VERIFICATION QUESTION: User is ONLY asking to identify/verify what type of ID it is.
       Examples of VERIFICATION questions:
       - "Is 424077 an ITSID?"
       - "Is this an employee number?"
       - "What type of ID is 424077?"
       - "Is 424077 an EmployeeNumber or ITSID?"
       - "Which column does 372111 belong to?"
       - "Identify 424077"

       For verification questions, provide a direct answer in friendly chatbot style.
       Use emojis and be conversational.

       If user asked about the WRONG type:
       Answer: "No, **{matched_value}** is not a [asked type]. ❌\n\nIt's actually a **{found_category}**! ✅"

       If user asked about the CORRECT type:
       Answer: "Yes, **{matched_value}** is a {found_category}! ✅"

       If user asked what type it is:
       Answer: "**{matched_value}** is a **{found_category}**! ✅"

    2. DATA QUERY: User wants to retrieve scorecard information or qualification details ABOUT that employee.
       Examples of DATA queries:
       - "Why is employee 424077 not qualified?"
       - "Show me scorecard details for 424077"
       - "Is employee 372111 qualified in company scorecard?"
       - "What tasks is employee 424077 missing?"
       - "How many covered tasks does 372111 have?"
       - "Show me the qualification status for 424077"
       - "Tell me about employee 372111"

       Keywords indicating DATA query: why, show me, is employee, qualified, not qualified, details, tasks, missing, status, how many, tell me about

       For data queries, rewrite the query by inserting the category before the number.
       Format: Replace the number with "{found_category} {matched_value}"
       Example: "Why is employee 424077 not qualified?" → "Why is ITSID 424077 not qualified?"
    
    IMPORTANT: If the query contains words like "about", "details", "show", "get", "information", it is a DATA query, NOT verification!
    
    Respond in JSON format:
    - For verification: {{"answer": "<direct friendly answer with emojis>"}}
    - For data query: {{"rewritten_query": "<query with category specified>"}}
    
    Return ONLY valid JSON without markdown formatting.
    """
    
    response = azure_client.chat.completions.create(
        model=azureopenai,
        messages=[
            {"role": "system", "content": "You are a query analyzer that determines user intent and responds appropriately. Return only valid JSON."},
            {"role": "user", "content": prompt}
        ],
        temperature=0
    )
    
    result = response.choices[0].message.content.strip()
    print(f"Clarification handler LLM response: {result}")
    
    try:
        # Clean response
        cleaned = result
        if result.startswith("```"):
            cleaned = re.sub(r'^```(?:json)?\s*\n', '', result)
            cleaned = re.sub(r'\n```\s*$', '', cleaned)
            cleaned = cleaned.strip()
        
        parsed = json.loads(cleaned)
        
        # Return based on LLM's decision
        if parsed.get("answer"):
            # Verification question - return direct answer
            return {
                "answer": parsed.get("answer")
            }
        elif parsed.get("rewritten_query"):
            # Data query - return rewritten query for routing
            return {
                "success": True,
                "original_query": original_query,
                "rewritten_query": parsed.get("rewritten_query"),
                "number": matched_value,
                "original_number": user_number,
                "category": found_category
            }
        else:
            # Fallback - treat as data query
            rewritten = f"{original_query.replace(user_number, f'{found_category} {matched_value}')}"
            return {
                "success": True,
                "rewritten_query": rewritten,
                "number": matched_value,
                "category": found_category
            }
            
    except Exception as e:
        print(f"Error parsing clarification handler response: {e}")
        # Fallback - treat as data query
        rewritten = f"{original_query.replace(user_number, f'{found_category} {matched_value}')}"
        return {
            "success": True,
            "rewritten_query": rewritten,
            "number": matched_value,
            "category": found_category
        }