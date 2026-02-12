import streamlit as st
import pandas as pd
import os
import zipfile
import tempfile
import shutil
import base64
import logging
import json
import re
import toml
import requests
import time
import datetime
import uuid
from concurrent.futures import ThreadPoolExecutor
import concurrent.futures
from random import uniform
import gspread
from google.oauth2.service_account import Credentials
from pypdf import PdfReader # Added for curriculum reading

# --- GLOBAL CONFIGURATION ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

def app():

    GSHEET_ID = "1HgOg9AS2fJ5UIyvkg3eJlaIm38MSunoW-bcOcagYc1c"
    SUBSHEET_NAME = "Assess_Q&A"

    # ==============================================================================
    #  CURRICULUM LOADER
    # ==============================================================================
    def get_curriculum_text():
        """Reads curriculum.pdf from the project root."""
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
    #  AI PROMPTS
    # ==============================================================================

    # Prompt for initial question extraction (MistralClientAssessment.extract_initial_questions)
    INITIAL_QUESTION_EXTRACTION_PROMPT = """
    You are an Expert Technical Interview Data Extractor.
    **YOUR TASK:** Extract questions strictly following these rules:

    1.  **CLEAN TEXT:** Remove image placeholders like `![image_id]` and phrases like "Refer to image below".
    2.  **MCQ Formatting:** Combine Question Text + ALL Options (A, B, C, D) into `question_text`.
    3.  **Coding Formatting:** Extract ENTIRE problem description VERBATIM.
    4.  **Handling Images:** If a diagram is crucial, set `has_image` to "Yes".

    RAW TEXT:
    {raw_text_safe}

    **OUTPUT JSON:**
    {{
        "questions": [
            {{
                "category": "General Tech Stack (e.g. Java, Aptitude, SQL, WebDev)",
                "question_text": "Cleaned question text...",
                "difficulty": "Easy/Medium/Hard",
                "has_image": "Yes/No"
            }}
        ]
    }}
    """

    # User's provided prompt for detailed classification (MistralClientAssessment.classify_extracted_questions)
    ASSESSMENT_CLASSIFICATION_PROMPT_TEMPLATE = """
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
Required fields: `question_text`, `question_type`, `question_concept`, `difficulty`, `topic`, `sub_topic`,`curriculum_coverage`.

**2. ENUMERATION RULES (Use UPPERCASE_SNAKE_CASE)**

*   **question_type:**
    *   `CODING`: STRICTLY for questions requiring code writing, algorithms, queries, or syntax blocks.
    *   `THEORY`: Explaining concepts, definitions, "How would you...", comparisons.
    *   `BEHAVIORAL`: Soft skills, past experiences, situational.
    *   `SELF_INTRODUCTION`: Intro, resume walkthrough.
    *   `PROJECT`: Discussing specific past projects.
    *   `GENERAL`: Any other type.

*   **difficulty:**
    *   `EASY`: Basic definitions, recall, standard behavioral questions.
    *   `MEDIUM`: Implementation details, comparisons, explaining 'how' or 'why'.
    *   `HARD`: System design, optimization, edge cases, complex scenarios.

*   **curriculum_coverage:**
    *   `COVERED`: The specific concept appears in the provided Curriculum Context.
    *   `NOT_COVERED`: The concept is technical but NOT found in the context.
    *   `N/A`: For General/Behavioral questions or if context is missing.


**3. TECH STACK STANDARDIZATION (`question_concept`)**
Map the question to the *single best fit* from this list.
*   **Web Frontend:** HTML, CSS, BOOTSTRAP, JAVASCRIPT, TYPESCRIPT, REACT_JS, NEXT_JS.
*   **Web Backend:** NODE_JS, EXPRESS_JS, SPRING_BOOT, REST_API, PYTHON, JAVA.
*   **Data:** SQL, DATABASES, AI_ML, DATA_SCIENCE.
*   **CS Basics:** DSA, OOP, SYSTEM_DESIGN, OPERATING_SYSTEM, COMPUTER_NETWORKING.
*   **Tools/Other:** GIT, DOCKER, CLOUD_COMPUTING, AGILE, APTITUDE, ENGLISH, BEHAVIORAL.

**4. TOPIC & SUB_TOPIC (HIERARCHY RULES)**
*   **`topic`**: This must be a **CHAPTER** or **MODULE** inside the Tech Stack.
    *   *CRITICAL RULE:* `topic` MUST NOT be the same as `question_concept`.
    *   *Example (Wrong):* Tech: `HTML`, Topic: `HTML`.
    *   *Example (Right):* Tech: `HTML`, Topic: `SEMANTIC_ELEMENTS`.
    *   *Example (Right):* Tech: `CSS`, Topic: `FLEXBOX`.
*   **`sub_topic`**: The specific concept (e.g., "Justify Content", "Tags").

### OUTPUT FORMAT
Provide ONLY the raw JSON array. No markdown.

[
  {
    "question_text": "Original text...",
    "question_type": "THEORY",
    "question_concept": "JAVA",
    "difficulty": "MEDIUM",
    "topic": "EXCEPTION_HANDLING",
    "sub_topic": "TRY_CATCH_BLOCK",
    "curriculum_coverage": "COVERED"
  }
]
"""
    
    # ==============================================================================
    #  HELPER: FORCE ENUM FORMAT
    # ==============================================================================
    def force_enum_format(val):
        """Converts any string to UPPERCASE_SNAKE_CASE."""
        if pd.isna(val) or str(val).strip() == "" or str(val).upper() in ["N/A", "NAN", "NONE", "NULL"]:
            return "N/A"
        
        # 1. To Uppercase
        res = str(val).upper().strip()
        # 2. Replace any non-alphanumeric char (spaces, dashes, brackets) with underscore
        res = re.sub(r'[^A-Z0-9]+', '_', res)
        # 3. Remove trailing/leading underscores
        return res.strip('_')

    def trigger_rerun():
        """Compatibility helper for Streamlit rerun across versions."""
        if hasattr(st, "rerun"):
            st.rerun()
        elif hasattr(st, "experimental_rerun"):
            st.experimental_rerun()

    # ==============================================================================
    #  GOOGLE SHEETS LOGIC
    # ==============================================================================
    def get_secret(key):
        val = None
        try: val = st.secrets.get(key)
        except: pass
        return val

    def get_mistral_api_keys():
        keys = [key for key in [
            get_secret("MISTRAL_API_KEY_1"), get_secret("MISTRAL_API_KEY_2"),
            get_secret("MISTRAL_API_KEY_3"), get_secret("MISTRAL_API_KEY_4"),
            get_secret("MISTRAL_API_KEY")
        ] if key]
        return keys

    def get_gspread_client():
        try:
            creds_dict = dict(st.secrets["gcp_service_account"])
            scopes = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive.readonly']
            creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
            return gspread.authorize(creds)
        except: return None

    def write_to_sheet(df):
        client = get_gspread_client()
        if not client: 
            st.error("GCP Client Init Failed")
            return
        try:
            sh = client.open_by_key(GSHEET_ID)
            try: ws = sh.worksheet(SUBSHEET_NAME)
            except: ws = sh.add_worksheet(title=SUBSHEET_NAME, rows=1000, cols=30)
            
            # EXACT FIELDS AS REQUESTED
            headers = [
                "job_id", "company_name", "questions", "question_type", "tech_stacks", 
                "topic", "sub_topic", "difficulty_level", "curriculum_coverage",
                "question_uid", "assessment_date", "question_creation_datetime", "product"
            ]
            
            if not ws.row_values(1): ws.append_row(headers)
            
            # MAPPING DF Columns -> Sheet Columns (final_df already has correct names)
            df_to_save = df[headers].fillna("N/A").astype(str)
            ws.append_rows(df_to_save.values.tolist())
            st.toast("✅ Saved to Assess_Q&A")
        except Exception as e: st.error(f"Sheet Save Error: {e}")

    # ==============================================================================
    #  ASSESSMENT Q&A LOGIC (PDF/Image/ZIP Extraction & Classification)
    # ==============================================================================

    class MistralClientAssessment:
        def __init__(self):
            self.api_keys = get_mistral_api_keys()
            self.chat_endpoint = "https://api.mistral.ai/v1/chat/completions"
            self.ocr_endpoint = "https://api.mistral.ai/v1/ocr"
            self.chat_model = "mistral-large-latest"
            self.ocr_model = "mistral-ocr-latest"

        def get_api_key(self):
            if not self.api_keys: return ""
            return self.api_keys[int(time.time()) % len(self.api_keys)]

        def perform_ocr(self, file_path=None, file_bytes=None, mime_type=None):
            api_key = self.get_api_key()
            if not api_key: return "", []
            
            try:
                if file_path:
                    ext = os.path.splitext(file_path)[1].lower()
                    if ext == ".pdf": mime_type = "application/pdf"
                    elif ext == ".png": mime_type = "image/png"
                    elif ext in [".jpg", ".jpeg"]: mime_type = "image/jpeg"
                    elif ext == ".webp": mime_type = "image/webp"
                    elif ext == ".tiff": mime_type = "image/tiff"
                    else: mime_type = "image/jpeg"
                    with open(file_path, "rb") as file_data:
                        base64_content = base64.b64encode(file_data.read()).decode('utf-8')
                elif file_bytes and mime_type: # For directly uploaded files
                    base64_content = base64.b64encode(file_bytes).decode('utf-8')
                else:
                    logger.error("No file path or file bytes/mime type provided for OCR.")
                    return "", []

                payload = {
                    "model": self.ocr_model,
                    "document": {
                        "type": "image_url", 
                        "image_url": f"data:{mime_type};base64,{base64_content}"
                    },
                    "include_image_base64": False 
                }
                
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                response = requests.post(self.ocr_endpoint, headers=headers, json=payload, timeout=120)
                
                if response.status_code == 200:
                    result = response.json()
                    full_text = ""
                    image_ids_found = []
                    
                    if 'pages' in result:
                        for page in result['pages']:
                            full_text += page.get('markdown', '') + "\n\n"
                            if 'images' in page:
                                for img_obj in page['images']:
                                    image_ids_found.append(img_obj.get('id', 'unknown'))
                    return full_text, image_ids_found
                else:
                    logger.error(f"OCR Error {response.status_code}: {response.text}")
                    return "", []
            except Exception as e:
                logger.error(f"OCR Exception: {e}")
                return "", []

        def extract_initial_questions(self, raw_text, company_context="Unknown", filename="Unknown"):
            if not raw_text or len(raw_text.strip()) < 5: return []
            api_key = self.get_api_key()
            
            safe_text = raw_text[:100000] # Limit context for AI

            prompt = INITIAL_QUESTION_EXTRACTION_PROMPT.format(raw_text_safe=safe_text)

            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            payload = {"model": self.chat_model, "messages": [{"role": "user", "content": prompt}], "response_format": {"type": "json_object"}, "temperature": 0.1}

            for attempt in range(3):
                try:
                    response = requests.post(self.chat_endpoint, headers=headers, json=payload, timeout=90)
                    if response.status_code == 200:
                        try:
                            # Add dummy answer_text for classification prompt
                            extracted = json.loads(response.json()['choices'][0]['message']['content']).get("questions", [])
                            for q in extracted:
                                q["answer_text"] = "N/A" # Assessments typically don't have answers in the source
                            return extracted
                        except: return []
                    elif response.status_code == 429: time.sleep(3); continue
                    else: return []
                except: time.sleep(1)
            return []

        def classify_extracted_questions(self, qna_list):
            if not qna_list: return []
            api_key = self.get_api_key()
            if not api_key: return []

            classified_results = []
            
            # The prompt expects an array of Q&A objects. Max 12-15 objects per batch usually works well.
            batch_size = 10 
            
            # Inject curriculum context into the classification prompt
            classification_prompt = ASSESSMENT_CLASSIFICATION_PROMPT_TEMPLATE.replace("{{CURRICULUM_CONTEXT}}", CURRICULUM_CONTEXT[:15000])

            for i in range(0, len(qna_list), batch_size):
                batch = qna_list[i:i + batch_size]
                
                # The user's prompt expects INPUT DATA: A list of objects containing `question_text` and `answer_text`.
                # We already added "answer_text": "N/A" in extract_initial_questions output.
                user_content = json.dumps(batch, ensure_ascii=False)

                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                payload = {
                    "model": self.chat_model,
                    "messages": [
                        {"role": "system", "content": classification_prompt}, # Use the template here
                        {"role": "user", "content": user_content}
                    ],
                    "response_format": {"type": "json_object"}, 
                    "temperature": 0.1
                }

                for attempt in range(3):
                    try:
                        response = requests.post(self.chat_endpoint, headers=headers, json=payload, timeout=90)
                        if response.status_code == 200:
                            try:
                                # The prompt output format specifically EXCLUDES answer_text
                                classified_batch = json.loads(response.json()['choices'][0]['message']['content'])
                                # Ensure it's a list, even if AI returns a single dict
                                if isinstance(classified_batch, dict): classified_batch = [classified_batch]
                                
                                # Merge with original question_text to preserve exact original phrasing
                                # and initial has_image/category if not overwritten.
                                for original_q in batch:
                                    for classified_q in classified_batch:
                                        if original_q["question_text"] == classified_q.get("question_text"):
                                            merged = {**original_q, **classified_q}
                                            # Remove the dummy answer_text before adding to final
                                            merged.pop("answer_text", None)
                                            classified_results.append(merged)
                                            break
                                break # Exit attempt loop if successful
                            except Exception as parse_e:
                                logger.error(f"Classification JSON parse error: {parse_e} - Response: {response.text}")
                                continue # Try again
                        elif response.status_code == 429: time.sleep(3); continue
                        else: 
                            logger.error(f"Classification API Error {response.status_code}: {response.text}")
                            break # Break attempt loop if non-retriable error
                    except Exception as e:
                        logger.error(f"Classification Exception: {e}")
                        time.sleep(1)
                
            return classified_results

    def parse_folder_name(folder_name):
        clean_name = folder_name.strip()
        if " - " in clean_name:
            parts = clean_name.split(" - ", 1)
            return parts[0].strip(), parts[1].strip()
        elif "_" in clean_name:
            parts = clean_name.split("_", 1)
            return parts[0].strip(), parts[1].strip()
        else:
            return clean_name, "N/A"

    def get_all_files_recursively(root_folder):
        target_files = []
        valid_extensions = ('.png', '.jpg', '.jpeg', '.webp', '.pdf', '.tiff', '.bmp')
        
        for dirpath, dirnames, filenames in os.walk(root_folder):
            for f in filenames:
                if not f.startswith('.'): 
                    if f.lower().endswith(valid_extensions):
                        target_files.append(os.path.join(dirpath, f))
        return target_files

    if not get_mistral_api_keys():
        st.error("⚠️ No Mistral API Keys found in secrets. Please check your configuration.")
        return

    # ==============================================================================
    #  UI LAYOUT (Tabs for different input methods)
    # ==============================================================================

    tab_zip_upload, tab_individual_files = st.tabs(["ZIP File Processor", "Individual File Processor"])

    # --- TAB 1: ZIP FILE PROCESSOR ---
    with tab_zip_upload:
        st.subheader("Process Assessments from a ZIP File")
        st.caption("Upload ZIP and provide Company Name, Job ID, and Assessment Date manually.")

        if "zip_input_rows" not in st.session_state:
            st.session_state.zip_input_rows = [{
                "company_name": "",
                "job_id": "",
                "assessment_date": datetime.date.today(),
                "uploaded_zip": None
            }]

        def add_zip_row():
            st.session_state.zip_input_rows.append({
                "company_name": "",
                "job_id": "",
                "assessment_date": datetime.date.today(),
                "uploaded_zip": None
            })

        for i, row_data in enumerate(st.session_state.zip_input_rows):
            with st.expander(f"Company ZIP {i + 1}", expanded=(i == 0)):
                uploaded_zip = st.file_uploader(
                    f"Upload ZIP File {i + 1}",
                    type="zip",
                    key=f"zip_file_uploader_{i}"
                )
                row_data["uploaded_zip"] = uploaded_zip

                meta_cols = st.columns(3)
                with meta_cols[0]:
                    row_data["company_name"] = st.text_input(
                        f"Company Name {i + 1}",
                        value=row_data["company_name"],
                        key=f"zip_company_name_{i}"
                    )
                with meta_cols[1]:
                    row_data["job_id"] = st.text_input(
                        f"Job ID {i + 1}",
                        value=row_data["job_id"],
                        key=f"zip_job_id_{i}"
                    )
                with meta_cols[2]:
                    row_data["assessment_date"] = st.date_input(
                        f"Assessment Date {i + 1}",
                        value=row_data["assessment_date"],
                        key=f"zip_assessment_date_{i}"
                    )

                if i > 0 and st.button("Remove Company", key=f"remove_zip_row_{i}"):
                    st.session_state.zip_input_rows.pop(i)
                    trigger_rerun()

        zip_button_cols = st.columns([0.25, 0.75])
        with zip_button_cols[0]:
            st.button("Add Company", on_click=add_zip_row, key="add_zip_company")
        with zip_button_cols[1]:
            start_zip_extraction = st.button("Start ZIP Extraction", type="primary", key="start_zip_extraction")

        if start_zip_extraction:
            final_data_list = []
            client = MistralClientAssessment()

            zip_rows_to_process = [row for row in st.session_state.zip_input_rows if row.get("uploaded_zip") is not None]

            if not zip_rows_to_process:
                st.warning("Please upload at least one ZIP file.")
            else:
                total_zip_files = len(zip_rows_to_process)
                main_bar = st.progress(0, text="Starting ZIP analysis...")
                status_text = st.empty()

                for idx, row_data in enumerate(zip_rows_to_process):
                    company_name_val = (row_data.get("company_name") or "").strip() or "N/A"
                    job_id_val = (row_data.get("job_id") or "").strip() or "N/A"
                    assessment_date_val = row_data.get("assessment_date", datetime.date.today()).strftime("%Y-%m-%d")
                    uploaded_zip = row_data["uploaded_zip"]

                    status_text.write(
                        f"Processing ZIP {idx + 1}/{total_zip_files}: {uploaded_zip.name} for {company_name_val} (Job ID: {job_id_val})"
                    )

                    tmp_zip_path = None
                    temp_root = None
                    try:
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp_zip:
                            tmp_zip.write(uploaded_zip.getvalue())
                            tmp_zip_path = tmp_zip.name

                        temp_root = tempfile.mkdtemp()

                        with zipfile.ZipFile(tmp_zip_path, "r") as zf:
                            for member in zf.infolist():
                                original_path = member.filename
                                path_parts = [p.strip() for p in original_path.split("/")]
                                clean_path = os.path.join(temp_root, *path_parts)

                                if member.is_dir():
                                    os.makedirs(clean_path, exist_ok=True)
                                    continue

                                parent_dir = os.path.dirname(clean_path)
                                os.makedirs(parent_dir, exist_ok=True)

                                with open(clean_path, "wb") as f:
                                    f.write(zf.read(member))

                        found_files = get_all_files_recursively(temp_root)

                        if not found_files:
                            st.warning(f"No supported files found in ZIP: {uploaded_zip.name}")
                            main_bar.progress((idx + 1) / total_zip_files)
                            continue

                        folder_bar = st.progress(
                            0,
                            text=f"Analyzing {len(found_files)} files in {uploaded_zip.name}..."
                        )

                        for file_idx, file_path in enumerate(found_files):
                            filename = os.path.basename(file_path)
                            ocr_text, img_ids = client.perform_ocr(file_path)

                            if ocr_text:
                                questions_initial_extracted = client.extract_initial_questions(
                                    ocr_text, company_name_val, filename
                                )
                                if questions_initial_extracted:
                                    classified_questions = client.classify_extracted_questions(questions_initial_extracted)

                                    for q_data in classified_questions:
                                        tech_stacks_val = q_data.get("question_concept", q_data.get("category", "Uncategorized"))
                                        final_data_list.append({
                                            "job_id": job_id_val,
                                            "company_name": company_name_val,
                                            "questions": q_data.get("question_text", ""),
                                            "question_type": q_data.get("question_type", "ASSESSMENT"),
                                            "tech_stacks": tech_stacks_val,
                                            "topic": q_data.get("topic", "N/A"),
                                            "sub_topic": q_data.get("sub_topic", "N/A"),
                                            "difficulty_level": q_data.get("difficulty", "MEDIUM"),
                                            "curriculum_coverage": q_data.get("curriculum_coverage", "N/A"),
                                            "question_uid": uuid.uuid4().hex,
                                            "assessment_date": assessment_date_val,
                                            "question_creation_datetime": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                            "product": st.session_state.get("product", "N/A")
                                        })
                            folder_bar.progress((file_idx + 1) / len(found_files))

                        folder_bar.empty()
                        main_bar.progress((idx + 1) / total_zip_files)

                    except Exception as e:
                        st.error(f"ZIP processing error ({uploaded_zip.name}): {e}")
                    finally:
                        if tmp_zip_path and os.path.exists(tmp_zip_path):
                            os.remove(tmp_zip_path)
                        if temp_root and os.path.exists(temp_root):
                            shutil.rmtree(temp_root)

                status_text.write("Processing complete!")

                if final_data_list:
                    final_df = pd.DataFrame(final_data_list)

                    enum_target_cols = [
                        "question_type", "tech_stacks", "topic", "sub_topic",
                        "difficulty_level", "curriculum_coverage"
                    ]
                    for col in enum_target_cols:
                        if col in final_df.columns:
                            final_df[col] = final_df[col].apply(force_enum_format)

                    st.success(f"Extracted {len(final_df)} questions!")

                    sheet_headers = [
                        "job_id", "company_name", "questions", "question_type",
                        "tech_stacks", "topic", "sub_topic", "difficulty_level", "curriculum_coverage",
                        "question_uid", "assessment_date", "question_creation_datetime", "product"
                    ]
                    final_df = final_df[sheet_headers]

                    st.dataframe(final_df, use_container_width=True)
                    csv = final_df.to_csv(index=False).encode("utf-8")
                    st.download_button(
                        "Download CSV",
                        data=csv,
                        file_name="Assessment_Questions_DeepExtract.csv",
                        mime="text/csv"
                    )
                    write_to_sheet(final_df)
                else:
                    st.warning("No questions found in the ZIP files provided.")

    # --- TAB 2: INDIVIDUAL FILE PROCESSOR ---
    with tab_individual_files:
        st.subheader("Process Individual Assessment Files with Metadata")
        st.caption("Add rows to specify metadata for each file you want to upload and analyze.")

        # Initialize input rows in session state
        if 'assessment_input_rows' not in st.session_state:
            st.session_state.assessment_input_rows = [{"job_id": "", "company_name": "", "assessment_date": datetime.date.today(), "uploaded_file": None}]

        def add_row():
            st.session_state.assessment_input_rows.append({"job_id": "", "company_name": "", "assessment_date": datetime.date.today(), "uploaded_file": None})

        # Display dynamic input rows in show/hide cards
        for i, row_data in enumerate(st.session_state.assessment_input_rows):
            with st.expander(f"Assessment File {i + 1}", expanded=(i == 0)):
                cols = st.columns([1, 1, 1, 2, 0.5]) # Add a column for remove button
                with cols[0]:
                    row_data["job_id"] = st.text_input(f"Job ID {i+1}", value=row_data["job_id"], key=f"job_id_{i}")
                with cols[1]:
                    row_data["company_name"] = st.text_input(f"Company Name {i+1}", value=row_data["company_name"], key=f"company_name_{i}")
                with cols[2]:
                    row_data["assessment_date"] = st.date_input(f"Assessment Date {i+1}", value=row_data["assessment_date"], key=f"assessment_date_{i}")
                with cols[3]:
                    # File uploader returns UploadedFile object or None
                    uploaded_file = st.file_uploader(f"Upload File {i+1}", type=["pdf", "png", "jpg", "jpeg", "webp"], key=f"file_uploader_{i}")
                    row_data["uploaded_file"] = uploaded_file # Store the uploaded file object directly
                with cols[4]:
                    st.write("") # Spacer
                    st.write("") # Spacer for alignment
                    if i > 0: # Don't allow removing the first row
                        if st.button("Remove", key=f"remove_row_{i}"):
                            st.session_state.assessment_input_rows.pop(i)
                            trigger_rerun() # Rerun to update the list

        col_buttons = st.columns([0.2, 0.8])
        with col_buttons[0]:
            st.button("Add Row", on_click=add_row)
        with col_buttons[1]:
            submit_button = st.button("Submit and Analyze", type="primary")

        if submit_button:
            all_extracted_questions = []
            client = MistralClientAssessment()
            total_files_to_process = len([row for row in st.session_state.assessment_input_rows if row["uploaded_file"] is not None])
            
            if total_files_to_process == 0:
                st.warning("Please upload at least one file.")
            else:
                progress_bar = st.progress(0, text="Starting analysis...")
                file_count = 0

                for i, row_data in enumerate(st.session_state.assessment_input_rows):
                    job_id_val = row_data["job_id"]
                    company_name_val = row_data["company_name"]
                    assessment_date_val = row_data["assessment_date"].strftime("%Y-%m-%d")
                    uploaded_file = row_data["uploaded_file"]

                    if uploaded_file is None:
                        continue # Skip rows without a file

                    file_count += 1
                    status_message = f"Processing file {file_count}/{total_files_to_process}: {uploaded_file.name} for {company_name_val} (Job ID: {job_id_val})"
                    progress_bar.progress(file_count / total_files_to_process, text=status_message)
                    st.write(status_message)

                    file_bytes = uploaded_file.getvalue()
                    mime_type = uploaded_file.type
                    filename = uploaded_file.name

                    try:
                        with st.spinner(f"Performing OCR on {filename}..."):
                            ocr_text, img_ids = client.perform_ocr(file_bytes=file_bytes, mime_type=mime_type)
                        
                        if ocr_text:
                            with st.spinner(f"Extracting initial questions from {filename}..."):
                                questions_initial_extracted = client.extract_initial_questions(ocr_text, company_name_val, filename)
                            
                            if questions_initial_extracted:
                                with st.spinner(f"Classifying questions from {filename}..."):
                                    classified_questions = client.classify_extracted_questions(questions_initial_extracted)
                                    
                                    for q_data in classified_questions:
                                        tech_stacks_val = q_data.get("question_concept", q_data.get("category", "Uncategorized")) # Map from prompt
                                        
                                        all_extracted_questions.append({
                                            "job_id": job_id_val,
                                            "company_name": company_name_val,
                                            "questions": q_data.get("question_text", ""),
                                            "question_type": q_data.get("question_type", "ASSESSMENT"),
                                            "tech_stacks": tech_stacks_val,
                                            "topic": q_data.get("topic", "N/A"),
                                            "sub_topic": q_data.get("sub_topic", "N/A"),
                                            "difficulty_level": q_data.get("difficulty", "MEDIUM"),
                                            "curriculum_coverage": q_data.get("curriculum_coverage", "N/A"),
                                            "question_uid": uuid.uuid4().hex,
                                            "assessment_date": assessment_date_val,
                                            "question_creation_datetime": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                            "product": st.session_state.get("product", "N/A")
                                        })
                            else:
                                st.warning(f"No initial questions extracted from {filename}.")
                        else:
                            st.warning(f"No text could be OCR'd from {filename}. It might be unreadable or empty.")
                    except Exception as e:
                        st.error(f"Error processing {filename}: {e}")
                
                progress_bar.empty()
                st.success("✅ All files processed!")

                if all_extracted_questions:
                    final_df = pd.DataFrame(all_extracted_questions)
                    
                    # Apply Enum formatting
                    enum_target_cols = [
                        "question_type", "tech_stacks", "topic", "sub_topic", 
                        "difficulty_level", "curriculum_coverage"
                    ]
                    for col in enum_target_cols:
                        if col in final_df.columns:
                            final_df[col] = final_df[col].apply(force_enum_format)
                    
                    st.success(f"Extracted {len(final_df)} questions across all files!")
                    
                    # Select Exact Sheet Columns for display and save
                    sheet_headers = [
                        "job_id", "company_name", "questions", "question_type", 
                        "tech_stacks", "topic", "sub_topic", "difficulty_level", "curriculum_coverage",
                        "question_uid", "assessment_date", "question_creation_datetime", "product"
                    ]
                    final_df = final_df[sheet_headers]

                    st.dataframe(final_df, use_container_width=True)
                    csv = final_df.to_csv(index=False).encode('utf-8')
                    st.download_button("⬇️ Download CSV", data=csv, file_name="Assessment_Questions_Individual_Extract.csv", mime="text/csv")
                    
                    write_to_sheet(final_df)
                else:
                    st.warning("No questions found in any of the provided files.")
