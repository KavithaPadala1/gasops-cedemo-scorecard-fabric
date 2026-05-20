from config.azure_client import get_azure_chat_openai
from tools.sql_executor import execute_sql_query
import json
import re


async def name_clarifier_llm(query: str, auth_token=None):
    """
    Identifies and clarifies ambiguous scorecard column values in user queries.

    3-step process:
    1. LLM extracts search_value, column_hint, category_hint from query
    2. LLM generates a targeted UNION ALL search SQL based on those hints
    3. Routes: direct rewrite (unambiguous) OR clarification request (ambiguous)

    Returns:
        dict with 'success' + 'rewritten_query', OR 'needs_clarification' + 'clarification_message'
    """

    azure_client, azureopenai = get_azure_chat_openai()

    print(f"[Name Clarifier] Received query: {query}")

    # ============================================================
    # STEP 1: LLM extracts search_value, column_hint, category_hint
    # ============================================================
    extraction_prompt = f"""
Extract the search term, column hint, and category hint from this scorecard query.
Return JSON with exactly these fields:
{{
  "search_value": "<the term the user is searching for>",
  "column_hint": "<exact column name if identifiable, else null>",
  "category_hint": "<'company' or 'contractor' if determinable from context, else null>"
}}

## Available columns per domain:

COMPANY scorecard columns (vm_cedemo_CompanyScorecard):
  - EmployeeName       → use for: employee name, person name, first/last name
  - AreaDescription    → use for: area description
  - SectionName        → use for: section, team section
  - DepartmentName     → use for: department, dept
  - OrgName            → use for: org, organization
  - ITSRoleName        → use for: role, ITS role (also exists in contractor)

CONTRACTOR scorecard columns (vm_cedemo_MasterContractorScorecard):
  - ContractorName        → use for: contractor name, contractor company
  - ContractorDisplayName → use for: contractor display, display name
  - EmployeeName          → use for: contractor employee name (also exists in company)
  - ITSRoleName           → use for: role, ITS role (also exists in company)

## Rules for category_hint inference:

1. Explicit keywords: "company"/"companies" → "company"; "contractor"/"contractors" → "contractor"
2. Column-exclusive inference:
   - If column_hint is SectionName, DepartmentName, OrgName, or AreaDescription → category_hint = "company" (these only exist in company)
   - If column_hint is ContractorName or ContractorDisplayName → category_hint = "contractor" (these only exist in contractor)
3. Semantic context (no explicit keyword needed):
   - Query mentions "section", "department", "dept", "org", "organization", "area description" → category_hint = "company"
   - Query mentions "contractor name", "contractor display", "display name" → category_hint = "contractor"
   - Query says "contractors named X" or "find contractor X" → category_hint = "contractor", column_hint = "EmployeeName"
4. Ambiguous columns (EmployeeName, ITSRoleName exist in both):
   - Use surrounding context to decide; if still unclear → category_hint = null

## Examples:

- "show me employees of section CUST OPS Manh Credit in company"
  → {{"search_value": "CUST OPS Manh Credit", "column_hint": "SectionName", "category_hint": "company"}}

- "who works in Gas Distribution section"
  → {{"search_value": "Gas Distribution", "column_hint": "SectionName", "category_hint": "company"}}

- "show employees in Customer Operations org"
  → {{"search_value": "Customer Operations", "column_hint": "OrgName", "category_hint": "company"}}

- "show employees in department Construction Services in contractor"
  → {{"search_value": "Construction Services", "column_hint": "DepartmentName", "category_hint": "contractor"}}

- "find contractors named John"
  → {{"search_value": "John", "column_hint": "EmployeeName", "category_hint": "contractor"}}

- "list contractor display names matching ABC"
  → {{"search_value": "ABC", "column_hint": "ContractorDisplayName", "category_hint": "contractor"}}

- "show ITS roles containing Gas Engineering"
  → {{"search_value": "Gas Engineering", "column_hint": "ITSRoleName", "category_hint": null}}
  (user explicitly said "ITS roles")

- "show me employees in Bgo Distribution Services"
  → {{"search_value": "Bgo Distribution Services", "column_hint": null, "category_hint": null}}

- "show employees named John"
  → {{"search_value": "John", "column_hint": "EmployeeName", "category_hint": null}}

## Critical column-hint rules:

### AreaDescription:
- ONLY set column_hint = 'AreaDescription' when user explicitly says "area description" as a column qualifier
  (e.g., "in area description X", "area description is X", "by area description").
- If "Area" appears as part of a proper name or org unit (e.g., "Area Gas Operations", "Metro Area"),
  keep the FULL name as search_value and set column_hint = null.
- "What is the qualification percentage for Area Gas Operations"
  → {{"search_value": "Area Gas Operations", "column_hint": null, "category_hint": null}}
  (NOTE: "Area" is part of the value name, NOT a column reference)

### ITSRoleName:
- ONLY set column_hint = 'ITSRoleName' when user explicitly mentions "role", "ITS role", "role name", "ITSRoleName".
- When a term appears after "in", "for", "of", "employees in" (e.g., "employees in Gas Engineering"),
  it refers to an organizational unit — set column_hint = null.
- "show employees in Gas Engineering"
  → {{"search_value": "Gas Engineering", "column_hint": null, "category_hint": null}}
  (could be DepartmentName, SectionName, or OrgName — search broadly)
- "show employees with ITS role Gas Engineering"
  → {{"search_value": "Gas Engineering", "column_hint": "ITSRoleName", "category_hint": null}}

### OQ Requirements queries:
- If the query is about requirements, task codes, OQ tasks, or qualifications for a role
  (e.g., "what are the requirements for Backhoe Operator", "show task codes for Gas Welder",
  "what tasks does a Pipe Fitter need"), extract the role name as search_value.
- Apply the same company/contractor inference rules:
  - User says "company" or "company role" → category_hint = "company"
  - User says "contractor" or "contractor role" → category_hint = "contractor"
  - Neither specified → category_hint = null
- Examples:
  - "what are the requirements for Backhoe Operator"
    → {{"search_value": "Backhoe Operator", "column_hint": "DescriptionName", "category_hint": null}}
  - "show contractor requirements for Gas Welder"
    → {{"search_value": "Gas Welder", "column_hint": "DescriptionName", "category_hint": "contractor"}}
  - "what task codes are needed for company Pipe Fitter role"
    → {{"search_value": "Pipe Fitter", "column_hint": "DescriptionName", "category_hint": "company"}}

User Query: {query}

Return ONLY the JSON object, no explanation.
"""

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You extract search terms, column hints, and category hints from scorecard queries. Use context and column domain knowledge to infer category even without explicit keywords. Return only JSON."},
                {"role": "user", "content": extraction_prompt}
            ],
            temperature=0,
            max_tokens=200
        )

        raw = response.choices[0].message.content
        if not raw or not raw.strip():
            raise ValueError("LLM returned empty response")

        # Strip markdown code blocks if LLM wrapped the JSON
        extracted_json = raw.strip().replace("```json", "").replace("```", "").strip()
        extracted_data = json.loads(extracted_json)
        search_value  = extracted_data.get("search_value", "").strip()
        column_hint   = extracted_data.get("column_hint")   # e.g. "SectionName" or None
        category_hint = extracted_data.get("category_hint") # "company", "contractor", or None

        print(f"[Name Clarifier] Extracted: value='{search_value}', column='{column_hint}', category='{category_hint}'")

        # Expand common abbreviations so DB LIKE searches match stored values
        ABBREV_MAP = {
            r'\bops\b':  'operations',
            r'\bdept\b': 'department',
            r'\bmgr\b':  'manager',
            r'\bsvc\b':  'service',
            r'\bsvcs\b': 'services',
        }
        normalized = search_value
        for pattern, replacement in ABBREV_MAP.items():
            normalized = re.sub(pattern, replacement, normalized, flags=re.IGNORECASE)
        if normalized != search_value:
            print(f"[Name Clarifier] Expanded abbreviation: '{search_value}' → '{normalized}'")
            search_value = normalized

        # Detect missing space from CamelCase ("GasOperations" → "Gas Operations")
        camel_expanded = re.sub(r'([a-z])([A-Z])', r'\1 \2', search_value)
        if camel_expanded != search_value:
            print(f"[Name Clarifier] CamelCase normalized: '{search_value}' → '{camel_expanded}'")
            search_value = camel_expanded

        if not search_value:
            return {
                "success": False,
                "error": "Sorry, I couldn't identify a search term in your question. Could you rephrase?"
            }

    except Exception as e:
        print(f"[Name Clarifier] Error extracting search value: {str(e)}, falling back to full query as search term")
        search_value  = query
        column_hint   = None
        category_hint = None

    # ============================================================
    # STEP 2: LLM generates the search SQL dynamically
    # ============================================================
    try:
        sql = await _generate_search_sql_llm(azure_client, azureopenai, search_value, column_hint, category_hint)
        print(f"[Name Clarifier] SQL:\n{sql}")
    except Exception as e:
        print(f"[Name Clarifier] SQL generation error: {str(e)}")
        return {
            "success": False,
            "error": "Sorry, I encountered an error building the search query. Please try again."
        }

    try:
        results = execute_sql_query(sql)
    except Exception as e:
        print(f"[Name Clarifier] SQL error: {str(e)}")
        return {
            "success": False,
            "error": "Sorry, I encountered a database error while searching. Please try again."
        }

    if not results:
        # Attempt spell correction and retry once
        corrected_value = await _correct_spelling_llm(search_value)
        if corrected_value.lower() != search_value.lower():
            try:
                corrected_sql = await _generate_search_sql_llm(azure_client, azureopenai, corrected_value, column_hint, category_hint)
                results = execute_sql_query(corrected_sql)
                if results:
                    search_value = corrected_value
                    print(f"[Name Clarifier] Found results after spell correction: '{corrected_value}'")
            except Exception as e:
                print(f"[Name Clarifier] Retry after spell correction failed: {str(e)}")

    if not results:
        return {
            "success": False,
            "error": (
                f"Sorry, I couldn't find '{search_value}' in our scorecard system.\n\n"
                f"Please check:\n  ✓ Spelling\n  ✓ Try a partial name\n  ✓ Verify it exists"
            )
        }

    # Build matches from SQL results
    matches = []
    for row in results:
        col_name    = row.get("column_name")
        category    = row.get("category")
        matched_val = row.get("matched_value")
        emp_count   = row.get("employee_count", 0)
        if matched_val and col_name:
            matches.append({
                "column":         col_name,
                "category":       category,
                "matched_value":  matched_val,
                "employee_count": emp_count,
            })

    if not matches:
        return {
            "success": False,
            "error": f"Sorry, I couldn't find '{search_value}' in our scorecard system."
        }

    # Deduplicate by (column, matched_value) — keep entry with highest employee_count
    # This removes duplicates when alias table and scorecard table return the same value
    seen = {}
    for m in matches:
        key = (m["column"], m["matched_value"].strip().lower())
        if key not in seen or m["employee_count"] > seen[key]["employee_count"]:
            seen[key] = m
    matches = list(seen.values())

    # ============================================================
    # STEP 3: Route to appropriate handler
    # ============================================================
    return await _route_results(query, search_value, column_hint, category_hint, matches)


async def _generate_search_sql_llm(azure_client, azureopenai, search_value, column_hint, category_hint, include_alias: bool = True) -> str:
    """
    Dynamically generate a UNION ALL search SQL using the LLM.

    The LLM decides which columns/tables to search based on column_hint and category_hint,
    and returns a SQL that produces: column_name, category, matched_value, employee_count.

    include_alias=True  → when column_hint="ITSRoleName", search alias tables ONLY
    include_alias=False → when column_hint="ITSRoleName", search ITSRoleName in scorecards directly
    """
    hint_ctx = f"column_hint: {column_hint or 'null'}  |  category_hint: {category_hint or 'null'}  |  alias_search: {'YES' if include_alias else 'NO'}"

    # Build the role search rule based on mode
    if column_hint == "ITSRoleName" and include_alias:
        role_search_rule = """
ROLE ALIAS SEARCH — alias_search = YES, column_hint = "ITSRoleName":
  Search ONLY the alias tables. Do NOT include ITSRoleName from scorecard tables in this query.
  Alias tables have no Included column — do NOT add Included = 'YES' to alias table SELECTs.

  Generate alias table SELECTs based on category_hint:
  - category_hint = "company" or null → include CEDEMO_CompanyITSRoleMasterAlias:
      SELECT 'ITSRoleName' AS column_name, 'company' AS category,
             CompanyITSRoleName AS matched_value, 0 AS employee_count
      FROM CEDEMO_CompanyITSRoleMasterAlias
      WHERE IsActive = 1
        AND AliasCompanyITSRoleName IS NOT NULL
        AND UPPER(AliasCompanyITSRoleName) LIKE UPPER('%<search_value>%')
      GROUP BY CompanyITSRoleName

  - category_hint = "contractor" or null → include CEDEMO_ContractorITSRoleMasterAlias:
      SELECT 'ITSRoleName' AS column_name, 'contractor' AS category,
             ContractorITSRoleName AS matched_value, 0 AS employee_count
      FROM CEDEMO_ContractorITSRoleMasterAlias
      WHERE IsActive = 1
        AND AliasContractorITSRoleName IS NOT NULL
        AND UPPER(AliasContractorITSRoleName) LIKE UPPER('%<search_value>%')
      GROUP BY ContractorITSRoleName
"""
    elif column_hint == "ITSRoleName" and not include_alias:
        role_search_rule = """
DIRECT ROLE SEARCH — alias_search = NO, column_hint = "ITSRoleName":
  Search ITSRoleName directly in scorecard tables. Do NOT include alias tables.
  Apply Included = 'YES' and standard routing by category_hint:
  - category_hint = "company" → vm_cedemo_CompanyScorecard, ITSRoleName column only
  - category_hint = "contractor" → vm_cedemo_MasterContractorScorecard, ITSRoleName column only
  - category_hint = null → both scorecard tables, ITSRoleName column only
"""
    else:
        role_search_rule = ""

    sql_prompt = f"""
Generate a UNION ALL SQL query to search for a value across scorecard columns.

Search value: "{search_value}"
{hint_ctx}

## Schema

COMPANY table (vm_cedemo_CompanyScorecard):
  Searchable text columns: EmployeeName, AreaDescription, SectionName, DepartmentName, OrgName, ITSRoleName

CONTRACTOR table (vm_cedemo_MasterContractorScorecard):
  Searchable text columns: ContractorName, ContractorDisplayName, EmployeeName, ITSRoleName

ROLE ALIAS tables (used only when alias_search = YES):
  CEDEMO_CompanyITSRoleMasterAlias:
    - AliasCompanyITSRoleName  → search column, CompanyITSRoleName → matched_value
    - IsActive = 1 filter always; NO Included filter (column does not exist here)

  CEDEMO_ContractorITSRoleMasterAlias:
    - AliasContractorITSRoleName → search column, ContractorITSRoleName → matched_value
    - IsActive = 1 filter always; NO Included filter (column does not exist here)

OQ REQUIREMENTS table (vm_cedemo_oqrequirements):
  Used ONLY when column_hint = "DescriptionName" (OQ requirements queries).
  - Search column: DescriptionName
  - Always filter: TypeName IN ('Contractor ITS Role', 'Company ITS Role')
  - Map TypeName to category: 'Company ITS Role' → 'company', 'Contractor ITS Role' → 'contractor'
  - No Included column — do NOT add Included = 'YES'
  - employee_count = 0 (no employee data in this table)
  - Example SELECT for column_hint="DescriptionName", category_hint=null:
      SELECT 'DescriptionName' AS column_name,
             CASE TypeName WHEN 'Company ITS Role' THEN 'company' ELSE 'contractor' END AS category,
             DescriptionName AS matched_value, 0 AS employee_count
      FROM vm_cedemo_oqrequirements
      WHERE TypeName IN ('Contractor ITS Role', 'Company ITS Role')
        AND DescriptionName IS NOT NULL AND LTRIM(RTRIM(DescriptionName)) != ''
        AND UPPER(DescriptionName) LIKE UPPER('%<search_value>%')
      GROUP BY TypeName, DescriptionName
      ORDER BY DescriptionName;

## Routing rules (which columns/tables to include):

- column_hint = "DescriptionName"       → search ONLY vm_cedemo_oqrequirements as shown above
- column_hint set + category_hint set   → search ONLY that column in that category's table
- column_hint set + category_hint null  → search that column in BOTH tables (if it exists in each)
- column_hint null + category_hint set  → search ALL columns of that category's table only
- column_hint null + category_hint null → search ALL columns in BOTH tables

{role_search_rule}

## Output SQL requirements:

Each SELECT in the UNION ALL must return EXACTLY these aliases:
  column_name    (string literal: the column being searched)
  category       (string literal: 'company' or 'contractor')
  matched_value  (the actual column value from the row)
  employee_count (COUNT(DISTINCT ITSID))

Additional rules:
- WHERE Included = 'YES' on every table
- Skip NULL and empty values: AND col IS NOT NULL AND LTRIM(RTRIM(col)) != ''
- Match condition: case-insensitive substring match only:
    UPPER(col) LIKE UPPER('%search_value%')
- GROUP BY the matched column value
- Single ORDER BY employee_count DESC at the very end (not inside each SELECT)
- End with semicolon
- No markdown, no explanation — return ONLY the SQL

## Example (category_hint="company", column_hint=null, search_value="Gas"):

SELECT 'EmployeeName' AS column_name, 'company' AS category,
       EmployeeName AS matched_value, COUNT(DISTINCT ITSID) AS employee_count
FROM vm_cedemo_CompanyScorecard
WHERE Included = 'YES'
  AND EmployeeName IS NOT NULL AND LTRIM(RTRIM(EmployeeName)) != ''
  AND UPPER(EmployeeName) LIKE UPPER('%Gas%')
GROUP BY EmployeeName
UNION ALL
SELECT 'SectionName' AS column_name, 'company' AS category,
       SectionName AS matched_value, COUNT(DISTINCT ITSID) AS employee_count
FROM vm_cedemo_CompanyScorecard
WHERE Included = 'YES'
  AND SectionName IS NOT NULL AND LTRIM(RTRIM(SectionName)) != ''
  AND UPPER(SectionName) LIKE UPPER('%Gas%')
GROUP BY SectionName
UNION ALL
... (remaining company columns)
ORDER BY employee_count DESC;

Now generate the SQL for: search_value="{search_value}", {hint_ctx}
"""

    response = azure_client.chat.completions.create(
        model=azureopenai,
        messages=[
            {"role": "system", "content": "You generate UNION ALL SQL search queries for scorecard data. Return only the SQL, no markdown or explanation."},
            {"role": "user", "content": sql_prompt}
        ],
        temperature=0,
        max_tokens=1500
    )

    sql = response.choices[0].message.content.strip()
    # Strip markdown code blocks if present
    sql = sql.replace("```sql", "").replace("```", "").strip()
    return sql


async def _correct_spelling_llm(name: str) -> str:
    """
    Uses LLM to correct a misspelled name.
    Returns the corrected name, or the original if no correction is needed.
    """
    azure_client, azureopenai = get_azure_chat_openai()

    prompt = f"""The user has entered a name with a spelling error or wrong value.
Please correct it and return only the corrected name.

Name: "{name}"
"""

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You are a spelling correction assistant. Correct the given name and return only the corrected name, nothing else."},
                {"role": "user", "content": prompt}
            ],
            temperature=0,
            max_tokens=50
        )
        corrected = response.choices[0].message.content.strip()
        print(f"[Name Clarifier] Spell correction: '{name}' → '{corrected}'")
        return corrected if corrected else name
    except Exception as e:
        print(f"[Name Clarifier] Spell correction error: {str(e)}")
        return name


async def _route_results(original_query, search_value, column_hint, category_hint, matches):
    """
    Route to the correct handler based on match results:

    - column_hint known, single match   → direct rewrite
    - column_hint known, multi-match    → ask user to select
    - no column_hint, all EmployeeName  → Case D: ask company or contractor
    - no column_hint, mixed columns     → Case C: ask which column/category
    """

    # ── OQ Requirements: DescriptionName found in company and/or contractor ──
    if column_hint == "DescriptionName":
        # Step 1: Check distinct role names (DescriptionName values)
        distinct_names = {}
        for m in matches:
            key = m["matched_value"].strip().lower()
            if key not in distinct_names:
                distinct_names[key] = m

        if len(distinct_names) > 1:
            # Multiple different role names → ask user to pick role first
            return await _ask_user_to_select(original_query, search_value, column_hint, matches)

        # Step 2: Single role name — check if it exists under both company and contractor
        company_oq    = [m for m in matches if m["category"] == "company"]
        contractor_oq = [m for m in matches if m["category"] == "contractor"]

        if company_oq and contractor_oq and not category_hint:
            # Same role found under both TypeName values → ask company or contractor
            return await _ask_oq_company_or_contractor(original_query, search_value, company_oq, contractor_oq)

        # Single role, single category — direct rewrite
        return await _rewrite_query_direct(original_query, search_value, matches[0])

    # ── Column is known ───────────────────────────────────────────────────────
    if column_hint:
        if len(matches) == 1:
            return await _rewrite_query_direct(original_query, search_value, matches[0])
        else:
            return await _ask_user_to_select(original_query, search_value, column_hint, matches)

    # ── No column hint: split by category ─────────────────────────────────────
    company_matches    = [m for m in matches if m["category"] == "company"]
    contractor_matches = [m for m in matches if m["category"] == "contractor"]

    # Case D: all matches are EmployeeName (user searched a person name)
    all_in_employee_col = all(m["column"] == "EmployeeName" for m in matches)

    if all_in_employee_col:
        if company_matches and not contractor_matches:
            if len(company_matches) == 1:
                return await _rewrite_query_direct(original_query, search_value, company_matches[0])
            else:
                return await _ask_user_to_select(original_query, search_value, "EmployeeName", company_matches)
        elif contractor_matches and not company_matches:
            if len(contractor_matches) == 1:
                return await _rewrite_query_direct(original_query, search_value, contractor_matches[0])
            else:
                return await _ask_user_to_select(original_query, search_value, "EmployeeName", contractor_matches)
        else:
            return await _ask_company_or_contractor(original_query, search_value, company_matches, contractor_matches)

    # Case C: value found in different columns → ask which column/category
    # If only 1 total match across all columns, skip clarification and do a direct rewrite
    all_no_hint = company_matches + contractor_matches
    if len(all_no_hint) == 1:
        return await _rewrite_query_direct(original_query, search_value, all_no_hint[0])
    return await _ask_which_column(original_query, search_value, company_matches, contractor_matches)


async def _rewrite_query_direct(original_query, search_value, match):
    """
    Single unambiguous match → rewrite query with exact column+value, no user interaction needed.
    """
    azure_client, azureopenai = get_azure_chat_openai()

    col      = match["column"]
    category = match["category"]
    matched  = match["matched_value"]
    table    = 'vm_cedemo_CompanyScorecard' if category == "company" else 'vm_cedemo_MasterContractorScorecard'

    rewrite_prompt = f"""Rewrite this scorecard query by replacing the ambiguous term with the exact column and value.

Original query: {original_query}
Search term used: {search_value}
Resolved to: column={col}, value='{matched}', table={table} ({category} scorecard)

Replace the vague reference to '{search_value}' with a precise reference like:
  "{col} '{matched}'" or naturally e.g. "the {col.replace('Name','').strip()} '{matched}'"

Return ONLY the rewritten query, nothing else."""

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You rewrite scorecard queries with precise column references. Return only the rewritten query."},
                {"role": "user", "content": rewrite_prompt}
            ],
            temperature=0,
            max_tokens=200
        )
        rewritten = response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[Name Clarifier] Rewrite error: {e}")
        rewritten = original_query.replace(search_value, f"{col} '{matched}'")

    print(f"[Name Clarifier] Direct rewrite: {rewritten}")
    return {
        "success": True,
        "original_query": original_query,
        "rewritten_query": rewritten,
        "clarifications": [{
            "search_value":  search_value,
            "column":        col,
            "category":      category,
            "matched_value": matched,
        }]
    }


async def _ask_user_to_select(original_query, search_value, column_hint, matches):
    """
    Multiple matches for a known column — ask the user to pick one.
    """
    azure_client, azureopenai = get_azure_chat_openai()

    col_name = column_hint or (matches[0]["column"] if matches else "column")
    is_oq = col_name == "DescriptionName"

    options_text = "\n".join(
        f"  {i+1}. {m['matched_value']}"
        if is_oq
        else f"  {i+1}. {m['matched_value']}  ({m['employee_count']} employee{'s' if m['employee_count'] != 1 else ''})  [{col_name}]"
        for i, m in enumerate(matches)
    )

    col_display = "role" if is_oq else (format_category_name(column_hint) if column_hint else "column")

    clarification_prompt = f"""
The user searched for "{search_value}" in {col_display}.
Multiple matching values were found in the database:

{options_text}

Generate a friendly message asking the user to select the exact value they meant.
- Mention the column naturally (e.g. "section", "department", "role")
- List ALL the options with numbers exactly as provided above — do not omit any
{"- List role names only. Do NOT include any tags or brackets in the output." if is_oq else "- IMPORTANT: Each option line ends with a SQL column tag in square brackets (e.g. [ITSRoleName]). Copy each option line EXACTLY as shown above, including the [column] tag at the end. Do NOT remove or rephrase the tag — it is required for the system to process the user's selection."}
Return ONLY the message text.
"""

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You ask users to select the exact matching value from a list. Always include every option provided."},
                {"role": "user", "content": clarification_prompt}
            ],
            temperature=0.5,
            max_tokens=800
        )
        message = response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[Name Clarifier] Clarification generation error: {e}")
        message = (
            f"I found multiple {col_display} values matching \"{search_value}\". "
            f"Which one did you mean?\n\n{options_text}"
        )

    return {
        "success": False,
        "needs_clarification": True,
        "clarification_message": message,
        "matches": matches,
        "original_query": original_query,
    }


async def _ask_which_column(original_query, search_value, company_matches, contractor_matches):
    """
    Case C: value found in multiple columns across company/contractor.
    Group results by category and ask which column/table the user meant.
    """
    azure_client, azureopenai = get_azure_chat_openai()

    lines = []
    if company_matches:
        lines.append("**Company:**")
        col_groups: dict = {}
        for m in company_matches:
            col_groups.setdefault(m["column"], []).append(m["matched_value"])
        for col, vals in col_groups.items():
            for v in vals[:3]:
                lines.append(f"  - {format_category_name(col)}: \"{v}\"")

    if contractor_matches:
        lines.append("**Contractor:**")
        col_groups = {}
        for m in contractor_matches:
            col_groups.setdefault(m["column"], []).append(m["matched_value"])
        for col, vals in col_groups.items():
            for v in vals[:3]:
                lines.append(f"  - {format_category_name(col)}: \"{v}\"")

    grouped_text = "\n".join(lines)

    clarification_prompt = f"""
The user searched for "{search_value}" without specifying a column or category.
It was found in multiple places:

{grouped_text}

Generate a friendly message asking which one they were referring to.
- Group Company and Contractor results naturally
- Show the column name and matching value
- Ask the user to clarify
- Keep it concise (under 6 lines)
Return ONLY the message text.
"""

    all_matches = company_matches + contractor_matches

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You ask users to clarify which column they meant when a value appears in multiple places."},
                {"role": "user", "content": clarification_prompt}
            ],
            temperature=0.5,
            max_tokens=250
        )
        message = response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[Name Clarifier] Clarification generation error: {e}")
        message = f"I found \"{search_value}\" in multiple places. Which one did you mean?\n\n{grouped_text}"

    return {
        "success": False,
        "needs_clarification": True,
        "clarification_message": message,
        "matches": all_matches,
        "original_query": original_query,
    }


async def _ask_company_or_contractor(original_query, search_value, company_matches, contractor_matches):
    """
    Case D: EmployeeName found in both company and contractor scorecards.
    Ask user whether they meant a company employee or a contractor employee.
    """
    azure_client, azureopenai = get_azure_chat_openai()

    company_names    = [m["matched_value"] for m in company_matches[:5]]
    contractor_names = [m["matched_value"] for m in contractor_matches[:5]]

    grouped_text = ""
    if company_names:
        grouped_text += "**Company employees:**\n" + "\n".join(f"  - {n}" for n in company_names)
    if contractor_names:
        grouped_text += "\n\n**Contractor employees:**\n" + "\n".join(f"  - {n}" for n in contractor_names)

    clarification_prompt = f"""
The user searched for employee "{search_value}" without specifying company or contractor.
Matching employees were found in both:

{grouped_text}

Generate a friendly message asking whether they meant a company employee or a contractor employee.
- Show the matched names per category
- Ask for clarification
- Keep it concise
Return ONLY the message text.
"""

    all_matches = company_matches + contractor_matches

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You ask users to clarify between company and contractor employees."},
                {"role": "user", "content": clarification_prompt}
            ],
            temperature=0.5,
            max_tokens=250
        )
        message = response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[Name Clarifier] Clarification generation error: {e}")
        message = (
            f"I found employees matching \"{search_value}\" in both company and contractor scorecards. "
            f"Which did you mean?\n\n{grouped_text}"
        )

    return {
        "success": False,
        "needs_clarification": True,
        "clarification_message": message,
        "matches": all_matches,
        "original_query": original_query,
    }


async def _ask_oq_company_or_contractor(original_query, search_value, company_matches, contractor_matches):
    """
    OQ Requirements: same role found under both Company ITS Role and Contractor ITS Role.
    Ask user whether they want company or contractor requirements.
    """
    azure_client, azureopenai = get_azure_chat_openai()

    role_names = list({m["matched_value"] for m in company_matches + contractor_matches})
    roles_text = "\n".join(f"  - {r}" for r in role_names[:5])

    clarification_prompt = f"""
The user asked about OQ requirements for "{search_value}".
The following role(s) were found under both Company ITS Role and Contractor ITS Role:

{roles_text}

Generate a friendly message asking whether they want company or contractor requirements.
- Mention the role name(s) found
- Ask: company requirements or contractor requirements?
- Keep it concise (2-3 lines)
Return ONLY the message text.
"""

    all_matches = company_matches + contractor_matches

    try:
        response = azure_client.chat.completions.create(
            model=azureopenai,
            messages=[
                {"role": "system", "content": "You ask users to clarify between company and contractor OQ requirements."},
                {"role": "user", "content": clarification_prompt}
            ],
            temperature=0.5,
            max_tokens=200
        )
        message = response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[Name Clarifier] OQ clarification error: {e}")
        message = (
            f"I found \"{search_value}\" under both Company ITS Role and Contractor ITS Role. "
            f"Would you like the company or contractor requirements?"
        )

    return {
        "success": False,
        "needs_clarification": True,
        "clarification_message": message,
        "matches": all_matches,
        "original_query": original_query,
    }


def format_category_name(category: str) -> str:
    """
    Format a column name for human-readable display.
    Examples:
        SectionName           → Section
        DepartmentName        → Department
        ContractorDisplayName → Contractor Display
        ITSRoleName           → ITS Role
        OrgName               → Org
    """
    display = category.replace("Name", "")
    display = re.sub(r'[1-4]$', '', display)
    # Insert space before each capital that starts a new word (preserve acronyms)
    display = re.sub(r'([A-Z])(?=[a-z])', r' \1', display).strip()
    return display
