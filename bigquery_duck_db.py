# =========================
# 1. Imports
# =========================
import duckdb
import subprocess
import requests
import os


# =========================
# 2. GCS Authentication (SAFE)
# =========================
# def get_gcp_token():
#     token = os.getenv("GCS_BEARER_TOKEN")
#     if not token:
#         raise RuntimeError("GCS_BEARER_TOKEN not set")
#     return token

import subprocess
import shutil

GCLOUD = shutil.which("gcloud")  # resolves to gcloud.CMD on Windows

if not GCLOUD:
    raise RuntimeError("gcloud not found")

ACCESS_TOKEN = subprocess.check_output(
    [GCLOUD, "auth", "application-default", "print-access-token"],
    text=True
).strip()


# =========================
# 3. DuckDB Connection + GCS Setup
# =========================
con = duckdb.connect()

con.execute("INSTALL httpfs")
con.execute("LOAD httpfs")

con.execute(f"""
CREATE OR REPLACE SECRET gcs_oauth (
    TYPE GCS,
    BEARER_TOKEN '{ACCESS_TOKEN}'
);
""")


# =========================
# 4. Register MMM Stack (Parquet on GCS)
# =========================
PARQUET_PATH = "gs://mmm_stack/mmm_abc_stack/mmm_abc_stack-000000000000.parquet"

con.execute(f"""
CREATE OR REPLACE VIEW mmm_stack AS
SELECT *
FROM read_parquet('{PARQUET_PATH}')
""")


# =========================
# 5. Dynamic Schema Extraction
# =========================
def get_stack_schema(con):
    rows = con.execute("""
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_name = 'mmm_stack'
    """).fetchall()

    date_cols, dim_cols, metric_cols = [], [], []

    for col, _ in rows:
        if col.startswith("date_"):
            date_cols.append(col)
        elif col.startswith("dim_"):
            dim_cols.append(col)
        elif col.startswith("metric_"):
            metric_cols.append(col)

    return date_cols, dim_cols, metric_cols


# =========================
# 6. Prompt Builder (Schema-Driven)
# =========================
def build_prompt(date_cols, dim_cols, metric_cols, user_question):
    return f"""
You are a senior analytics engineer.
Generate ONLY valid DuckDB SQL.
No explanation. No markdown. No comments.

Table name: mmm_stack

Time columns (IMPORTANT):
- date_year is INT (e.g. 2024)
- date_quarter is INT (1, 2, 3, 4)
- date_month is INT (1-12)
- date_week_start is DATE

Dimensions:
{', '.join(dim_cols)}

Metrics:
{', '.join(metric_cols)}

Rules:
- Use ONLY the listed columns
- Never invent columns
- Use correct data types in filters
- GROUP BY all selected date_ and dim_ columns
- SUM all metric_ columns
- Use WHERE for filters


Example:
Question: revenue in Q1 2024
SQL:
SELECT
  date_quarter,
  date_year,
  SUM(metric_revenue) AS metric_revenue
FROM mmm_stack
WHERE date_quarter = 1 AND date_year = 2024
GROUP BY date_quarter, date_year



User question:
{user_question}
"""


# =========================
# 7. LLM Call (Pure OSS via Ollama)
# =========================
OLLAMA_URL = "http://localhost:11434/v1/chat/completions"
MODEL = "llama3:8b"

def ask_llm(prompt, temperature=0.2):
    resp = requests.post(
        OLLAMA_URL,
        json={
            "model": MODEL,
            "messages": [
                {"role": "user", "content": prompt}
            ],
            "temperature": temperature
        },
        timeout=120
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"].strip()


# =========================
# 8. SQL Safety Validation
# =========================
def validate_sql(sql):
    sql_up = sql.upper()

    forbidden = ["INSERT", "DELETE", "DROP", "UPDATE", "ALTER", "CREATE"]
    if not sql_up.startswith("SELECT"):
        raise ValueError("Only SELECT statements are allowed")

    if any(k in sql_up for k in forbidden):
        raise ValueError("Unsafe SQL detected")

    if "MMM_STACK" not in sql_up:
        raise ValueError("Query must read from mmm_stack")


# =========================
# 9. Execute SQL Safely
# =========================
def run_query(con, sql):
    print("\n--- Executing SQL ---\n")
    print(sql)
    return con.execute(sql).fetch_df()

def run_agentic_query(con, prompt, max_retries=3):
    last_error = None

    for attempt in range(1, max_retries + 1):
        try:
            sql = ask_llm(prompt)
            validate_sql(sql)
            df = run_query(con, sql)
            return {
                "status": "success",
                "sql": sql,
                "data": df
            }

        except Exception as e:
            last_error = str(e)

            prompt += f"""
The previous SQL failed with this error:
{last_error}

Fix the SQL while following ALL previous rules.
Generate ONLY corrected SQL.
"""

    return {
        "status": "failed",
        "error": last_error
        
    }

#Explianation: The function `run_agentic_query` attempts to generate and execute SQL queries using an LLM, retrying up to a specified number of times if errors occur. It appends error information to the prompt for the LLM to correct the SQL in subsequent attempts.
def explain_results(df, user_question):
    summary = df.describe(include="all").to_string()

    explanation_prompt = f"""
You are a senior analytics leader.
Explain the result in plain business language.
No SQL. No technical jargon.
Be concise and decision-focused.

User question:
{user_question}

Result summary:
{summary}
"""

    return ask_llm(explanation_prompt, temperature=0.3)




# =========================
# 10. End-to-End Example
# =========================
if __name__ == "__main__":
    date_cols, dim_cols, metric_cols = get_stack_schema(con)

    #user_question = "weekly revenue and paid media spend by geo"
    #user_question = "monthly revenue and ad spend by channel and geo for 2023"
    user_question = "Which segment impacted revenue the most in Q1 2024?"

    prompt = build_prompt(
        date_cols=date_cols,
        dim_cols=dim_cols,
        metric_cols=metric_cols,
        user_question=user_question
    )

    sql = ask_llm(prompt)
    validate_sql(sql)

    df = run_agentic_query(con, sql)
    print("\n--- Result Preview ---\n")
    print(df.head())
    explanation = explain_results(df["data"], user_question)
    print("\n--- Explanation ---\n")
