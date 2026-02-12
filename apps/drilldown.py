import streamlit as st
import pandas as pd
import requests
import json
import time
import os
import toml
import re
import datetime
import uuid
from concurrent.futures import ThreadPoolExecutor
import concurrent.futures
from random import uniform
import gspread
from google.oauth2.service_account import Credentials
from pypdf import PdfReader

def app():
    # ==============================================================================
    #  CONFIG & SECRETS
    # ==============================================================================

    MISTRAL_API_KEYS = [k for k in [
        st.secrets.get("MISTRAL_API_KEY_1"), 
        st.secrets.get("MISTRAL_API_KEY_2"), 
        st.secrets.get("MISTRAL_API_KEY_3"),
        st.secrets.get("MISTRAL_API_KEY")
    ] if k]

    product_name = st.session_state.get("product", "N/A")

    GSHEET_ID = "1HgOg9AS2fJ5UIyvkg3eJlaIm38MSunoW-bcOcagYc1c"
    SUBSHEET_NAME = "Drill_Q&A"

    # ==============================================================================
    #  CURRICULUM LOADER
    # ==============================================================================
    def get_curriculum_text():
        pdf_path = "curriculum.pdf"
        text = ""
        if os.path.exists(pdf_path):
            try:
                reader = PdfReader(pdf_path)
                for page in reader.pages:
                    text += (page.extract_text() or "") + "\n"
                return text.strip()
            except Exception:
                return ""
        return ""

    CURRICULUM_CONTEXT = get_curriculum_text()

    # ==============================================================================
    #  THE PROMPT
    # ==============================================================================
    DRILLDOWN_PROMPT_TEMPLATE = """
### SYSTEM ROLE
You are a Senior Technical Curriculum Architect and Data Standardizer.
You will receive a JSON array of Q&A pairs. Your task is to classify, tag, and enrich each pair with standardized metadata.

### INPUT DATA
A list of objects containing `question_text` and `answer_text`.

### CURRICULUM CONTEXT
Use the following curriculum text to determine if a topic is covered in the syllabus:
{{CURRICULUM_CONTEXT}}

### CLASSIFICATION RULES

**1. OUTPUT STRUCTURE**
Return a JSON array where EACH item includes the original data plus new fields.
Required fields: `question_text`, `answer_text`, `question_type`, `question_concept`, `difficulty`, `topic`, `sub_topic`, `relevancy_score`, `curriculum_coverage`.

**2. ENUMERATION RULES (Use UPPERCASE_SNAKE_CASE)**

*   **question_type:**
    *   `CODING` (Writing code, algorithms, syntax)
    *   `THEORY` (Conceptual understanding, definitions)
    *   `BEHAVIORAL` (Soft skills, past experiences, situational)
    *   `SELF_INTRODUCTION` (Intro, resume walkthrough)
    *   `PROJECT` (Discussing specific past projects)
    *   `GENERAL` (Any other type)

*   **difficulty:**
    *   `EASY` (Basic definitions, recall, standard behavioral questions)
    *   `MEDIUM` (Implementation details, comparisons, explaining 'how' or 'why')
    *   `HARD` (System design, optimization, edge cases, complex scenarios)

*   **curriculum_coverage:**
    *   `COVERED` (The specific concept appears in the provided Curriculum Context)
    *   `NOT_COVERED` (The concept is technical but NOT found in the context)
    *   `N/A` (For General/Behavioral questions or if context is missing)

*   **relevancy_score:**
    *   A string number from "0" to "10".
    *   `0-3`: Irrelevant / Chit-chat.
    *   `4-7`: Standard/Generic questions.
    *   `8-10`: Deeply technical or highly specific to the job role.

**3. TECH STACK STANDARDIZATION (`question_concept`)**
Map the question to the *single best fit* from this list. If it fits multiple, pick the most specific one.
*   **Languages:** JAVA, PYTHON, JAVASCRIPT, C++, C_SHARP, RUST, TYPESCRIPT, HTML, CSS, SQL.
*   **Frameworks/Libs:** REACT_JS, NODE_JS, EXPRESS_JS, NEXT_JS, ANGULAR_JS, SPRING_BOOT, BOOTSTRAP, DJANGO, FLASK.
*   **Core Concepts:** DSA (Data Structures & Algos), OOP (Object Oriented Programming), SYSTEM_DESIGN, DBMS (Databases), OS (Operating Systems), CN (Networks).
*   **Domains:** AI_ML, DATA_SCIENCE, WEB_DEVELOPMENT, CLOUD_COMPUTING, DEVOPS, CYBERSECURITY, BLOCKCHAIN, MOBILE_DEV.
*   **Tools/Process:** GIT, DOCKER, KUBERNETES, AWS, AZURE, SDLC, AGILE, TESTING.
*   **Non-Technical:** APTITUDE, LOGICAL_REASONING, ENGLISH, COMMUNICATION, BEHAVIORAL.
*   *Fallback:* Use `ANY_LANGUAGE` if technical but generic; use `GENERAL` if non-technical.

**4. TOPIC & SUB_TOPIC**
*   **topic:** High-level category (e.g., "Java", "Behavioral", "Project").
*   **sub_topic:** Specific concept (e.g., "Collections", "Team Conflict", "Architecture").

### OUTPUT FORMAT
Provide ONLY the raw JSON array. No markdown.

[
  {
    "question_text": "Original text...",
    "answer_text": "Original text...",
    "question_type": "THEORY",
    "question_concept": "JAVA",
    "difficulty": "MEDIUM",
    "topic": "JAVA",
    "sub_topic": "EXCEPTION_HANDLING",
    "curriculum_coverage": "COVERED"
  }
]
"""

    # ==============================================================================
    #  HELPER: FORCE ENUM FORMAT
    # ==============================================================================
    def force_enum_format(val):
        if pd.isna(val) or str(val).strip() == "" or str(val).upper() in ["N/A", "NAN", "NONE", "NULL"]:
            return "N/A"
        res = str(val).upper().strip()
        res = re.sub(r'[^A-Z0-9]+', '_', res)
        return res.strip('_')

    # ==============================================================================
    #  GOOGLE SHEETS LOGIC
    # ==============================================================================
    def get_gspread_client():
        try:
            creds_dict = dict(st.secrets["gcp_service_account"])
            scopes = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive.readonly']
            creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
            return gspread.authorize(creds)
        except:
            return None

    def write_to_sheet(df):
        client = get_gspread_client()
        if not client: 
            st.error("GCP Client Init Failed")
            return
        try:
            sh = client.open_by_key(GSHEET_ID)
            try:
                ws = sh.worksheet(SUBSHEET_NAME)
            except:
                ws = sh.add_worksheet(title=SUBSHEET_NAME, rows=1000, cols=20)
            
            headers = [
                "job_id", "company_name", "user_id", "full_name", "mobile_number", 
                "interview_round", "questions", "question_type", "tech_stacks", 
                "topic", "sub_topic", "difficulty_level", "curriculum_coverage",
                "question_uid", "interview_date",
                "question_creation_datetime", "product"
            ]
            
            if not ws.row_values(1):
                ws.append_row(headers)
            
            df_map = {
                "User ID": "user_id", 
                "User Name": "full_name", 
                "Mobile Number": "mobile_number",
                "Job ID": "job_id", 
                "Company Name": "company_name", 
                "Interview Round": "interview_round",
                "Question Text": "questions", 
                "Question Type": "question_type",
                "Tech Stack": "tech_stacks", 
                "Difficulty Level": "difficulty_level",
                "Curriculum Coverage": "curriculum_coverage"
            }
            df = df.rename(columns=df_map)
            
            for h in headers:
                if h not in df.columns:
                    df[h] = "N/A"
            
            df_to_save = df[headers].fillna("N/A").astype(str)
            ws.append_rows(df_to_save.values.tolist())
            st.toast("✅ Saved to Drill_Q&A")
        except Exception as e:
            st.error(f"Sheet Save Error: {e}")

    # ==============================================================================
    #  AI LOGIC
    # ==============================================================================
    def analyze_with_mistral(system_prompt: str, user_content: str, api_key: str) -> str:
        if not api_key:
            return "[]"
        
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        payload = {
            "model": "mistral-large-latest",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"}
        }
        
        for attempt in range(3):
            try:
                resp = requests.post("https://api.mistral.ai/v1/chat/completions", headers=headers, json=payload, timeout=90)
                if resp.status_code == 200:
                    content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "[]")
                    try:
                        parsed = json.loads(content)
                        if isinstance(parsed, dict):
                            for v in parsed.values():
                                if isinstance(v, list):
                                    return json.dumps(v)
                            return json.dumps([parsed])
                        return content
                    except:
                        return "[]"
                elif resp.status_code == 429:
                    time.sleep(3 + uniform(0, 2))
                else:
                    time.sleep(1)
            except Exception:
                time.sleep(1)
        return "[]"

    def process_drilldown_row(row_data, api_key):
        # 1. Extract Metadata
        date_val = row_data.get('Interview Date', datetime.datetime.now().strftime("%Y-%m-%d"))
        user_id = row_data.get('User ID', 'N/A')
        user_name = row_data.get('User Name', 'N/A')
        mobile_number = row_data.get('Mobile Number', 'N/A')
        job_id = row_data.get('Job ID', 'N/A')
        company_name = row_data.get('Company Name', 'N/A')
        question_creation_datetime = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 2. Map CSV Columns to Round Names
        col_map = {
            'Screening Questions': 'Screening Round',
            'Assessment questions': 'Assessment',
            'Technical round Questions': 'Technical Round 1',
            'Technical2 round Questions': 'Technical Round 2',
            'H.R Questions': 'HR Round',
            'Cultural fit Round Questions': 'Cultural Fit Round',
            'Managerial Round questions': 'Managerial Round',
            'CEO/Founder/Director Round Questions': 'CEO/Director Round'
        }
        
        all_processed_rows = []
        system_prompt = DRILLDOWN_PROMPT_TEMPLATE.replace("{{CURRICULUM_CONTEXT}}", CURRICULUM_CONTEXT[:15000])

        # 3. Process each round column separately
        for col_name, round_name in col_map.items():
            round_text = row_data.get(col_name, "")
            is_valid_text = pd.notna(round_text) and len(str(round_text)) > 3 and str(round_text).lower() not in ['nan', 'no', 'yes', 'na', 'none', 'null', '']
            
            if is_valid_text:
                try:
                    user_content = f"RAW INTERVIEW NOTES for {round_name}:\n\n{round_text}"
                    response_json = analyze_with_mistral(system_prompt, user_content, api_key)
                    items = json.loads(response_json)
                    
                    for item in items:
                        all_processed_rows.append({
                            "Date Of Question Gathering": date_val,
                            "User ID": user_id,
                            "User Name": user_name,
                            "Mobile Number": mobile_number,
                            "Job ID": job_id,
                            "Company Name": company_name,
                            "Interview Round": round_name, # THIS IS THE FIX
                            "Question Text": item.get("question_text", ""),
                            "Question Type": item.get("question_type", "GENERAL"),
                            "Tech Stack": item.get("question_concept", "GENERAL"),
                            "Difficulty Level": item.get("difficulty", "MEDIUM"),
                            "Curriculum Coverage": item.get("curriculum_coverage", "N/A"),
                            "topic": item.get("topic", "N/A"),
                            "sub_topic": item.get("sub_topic", "N/A"),
                            "question_uid": uuid.uuid4().hex,
                            "interview_date": date_val,
                            "question_creation_datetime": question_creation_datetime,
                            "product": product_name
                        })
                except Exception as e:
                    # Log or handle error for a specific round if needed
                    pass
        
        return all_processed_rows

    # ==============================================================================
    #  UI LAYOUT
    # ==============================================================================
    if not MISTRAL_API_KEYS:
        st.error("⚠️ No API Keys found in secrets.")
        st.stop()

    uploaded_file = st.file_uploader("Upload CSV File (Drilldown)", type="csv")
    
    example_csv = "Interview Date,User ID,User Name,Mobile Number,Job ID,Company Name,Screening Questions,Assessment questions,Technical round Questions,Technical2 round Questions,H.R Questions,Cultural fit Round Questions,Managerial Round questions,CEO/Founder/Director Round Questions\n2023-01-01,U123,John,9999,J1,Google,Intro?,Test Link,Java Basics,System Design,Why us?,Values?,Manage Team?,Future goals?"
    st.download_button("📥 Download Sample Template", example_csv, "drilldown_template.csv", "text/csv")

    if uploaded_file:
        df = pd.read_csv(uploaded_file, dtype=str, keep_default_na=False, engine='python')
        df.columns = df.columns.str.strip() 
        
        st.info(f"Loaded **{len(df)}** candidate rows.")
        st.write("Preview of loaded data:")
        st.dataframe(df.head(), use_container_width=True)
        
        if st.button("🚀 Start Live Analysis", type="primary"):
            progress_bar = st.progress(0)
            stats_place = st.empty()
            table_place = st.empty()
            
            rows_to_process = df.to_dict('records')
            total = len(rows_to_process)
            all_results = []
            
            workers = min(len(MISTRAL_API_KEYS) + 2, 8)
            
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = []
                for i, row in enumerate(rows_to_process):
                    key = MISTRAL_API_KEYS[i % len(MISTRAL_API_KEYS)]
                    futures.append(executor.submit(process_drilldown_row, row, key))
                
                completed_count = 0
                for future in concurrent.futures.as_completed(futures):
                    data = future.result()
                    if data:
                        all_results.extend(data)
                    completed_count += 1
                    
                    progress_bar.progress(completed_count / total)
                    stats_place.markdown(f"**Processed: {completed_count}/{total}** | **Questions Extracted: {len(all_results)}**")
                    
                    if all_results:
                        live_df = pd.DataFrame(all_results)
                        for col in ["Question Type", "Tech Stack", "Difficulty Level", "Curriculum Coverage", "topic", "sub_topic", "Interview Round"]:
                            if col in live_df.columns:
                                live_df[col] = live_df[col].apply(force_enum_format)
                        table_place.dataframe(live_df, use_container_width=True, height=400)

            st.success("✅ Extraction Complete!")
            
            if all_results:
                raw_df = pd.DataFrame(all_results)
                
                df_map = {
                    "User ID": "user_id", "User Name": "full_name", "Mobile Number": "mobile_number",
                    "Job ID": "job_id", "Company Name": "company_name", "Interview Round": "interview_round",
                    "Question Text": "questions", "Question Type": "question_type",
                    "Tech Stack": "tech_stacks", "Difficulty Level": "difficulty_level",
                    "Curriculum Coverage": "curriculum_coverage"
                }
                final_df = raw_df.rename(columns=df_map)
                
                for req_col in ["topic", "sub_topic"]:
                    if req_col not in final_df.columns:
                        final_df[req_col] = "N/A"

                enum_target_cols = [
                    "question_type", "tech_stacks", "topic", "sub_topic", 
                    "difficulty_level", "curriculum_coverage", "interview_round"
                ]
                
                for col in enum_target_cols:
                    if col in final_df.columns:
                        final_df[col] = final_df[col].apply(force_enum_format)

                sheet_headers = [
                    "job_id", "company_name", "user_id", "full_name", "mobile_number", 
                    "interview_round", "questions", "question_type", "tech_stacks", 
                    "topic", "sub_topic", "difficulty_level", "curriculum_coverage",
                    "question_uid", "interview_date",
                    "question_creation_datetime", "product"
                ]
                
                for h in sheet_headers:
                    if h not in final_df.columns:
                        final_df[h] = "N/A"
                
                final_df = final_df[sheet_headers]

                st.dataframe(final_df, use_container_width=True)
                
                csv_data = final_df.to_csv(index=False).encode('utf-8')
                st.download_button("📥 Download Final CSV", data=csv_data, file_name="Drilldown_Questions_Processed.csv", mime="text/csv")

                write_to_sheet(final_df)