import streamlit as st
import pandas as pd
import requests
import os
import re
import json
import io
import time
import datetime
import uuid
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from pypdf import PdfReader
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
import gspread
from google.oauth2.service_account import Credentials

# --- OCR IMPORTS ---
try:
    from PIL import Image
    import pytesseract
    from pdf2image import convert_from_bytes
except ImportError:
    pass

def app():
    # --- CONFIGURATION ---
    load_dotenv()

    # API Keys
    MISTRAL_API_KEY = st.secrets.get("MISTRAL_API_KEY") or st.secrets.get("MISTRAL_TRANSCRIBE_API_KEY")
    MISTRAL_CHAT_URL = "https://api.mistral.ai/v1/chat/completions"
    MODEL_NAME = "mistral-large-latest"

    HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    
    GSHEET_ID = "1HgOg9AS2fJ5UIyvkg3eJlaIm38MSunoW-bcOcagYc1c"
    SUBSHEET_NAME = "Assign_Q&A"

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
    #  HELPER: FORCE ENUM FORMAT (FIXED)
    # ==============================================================================
    def force_enum_format(val):
        """Converts items to UPPERCASE_SNAKE_CASE and joins lists with a comma."""

        # Helper function to format a single item
        def format_single_item(item):
            s_item = str(item).strip()
            if not s_item or s_item.upper() in ["N/A", "NAN", "NONE", "NULL", ""]:
                return None  # This will be filtered out later
            # Convert to UPPERCASE and replace non-alphanumeric with underscore
            res = s_item.upper()
            res = re.sub(r'[^A-Z0-9]+', '_', res)
            return res.strip('_')

        # 1. Handle Lists (e.g., AI returns ["React JS", "Node JS"])
        if isinstance(val, (list, tuple)):
            # Format each item in the list individually
            formatted_items = [format_single_item(item) for item in val]
            # Filter out any empty/NA items
            valid_items = [item for item in formatted_items if item]
            if not valid_items:
                return "N/A"
            # Join the valid, formatted items with a comma and space
            return ", ".join(valid_items)

        # 2. Handle single string values as before
        s_val = str(val).strip()
        if not s_val or s_val.upper() in ["N/A", "NAN", "NONE", "NULL", ""]:
            return "N/A"
        
        res = s_val.upper()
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
                "job_id", "company_name", "question_text", "question_type", 
                "tech_stacks", "difficulty_level", "curriculum_coverage",
                "question_uid", "assignment_date", "question_creation_datetime", 
                "assignment_link", "product"
            ]
            
            if not ws.row_values(1): ws.append_row(headers)
            
            # Ensure all headers exist in DF
            for h in headers:
                if h not in df.columns: df[h] = "N/A"
            
            df_to_save = df[headers].fillna("N/A").astype(str)
            ws.append_rows(df_to_save.values.tolist())
            st.toast("✅ Saved to Assign_Q&A")
        except Exception as e: st.error(f"Sheet Save Error: {e}")

    # ==============================================================================
    #  OCR & CONTENT FETCHING
    # ==============================================================================

    def extract_text_with_ocr_fallback(file_bytes, file_extension="pdf"):
        try:
            extracted_text = ""
            if file_extension.lower() == "pdf":
                with io.BytesIO(file_bytes) as f:
                    reader = PdfReader(f)
                    for page in reader.pages:
                        extracted_text += (page.extract_text() or "") + "\n"
                
                if len(extracted_text.strip()) < 50:
                    try:
                        images = convert_from_bytes(file_bytes)
                        ocr_text = ""
                        for img in images:
                            ocr_text += pytesseract.image_to_string(img) + "\n"
                        if len(ocr_text.strip()) > len(extracted_text.strip()):
                            extracted_text = ocr_text
                    except: pass
                        
            elif file_extension.lower() in ["jpg", "jpeg", "png", "webp"]:
                image = Image.open(io.BytesIO(file_bytes))
                extracted_text = pytesseract.image_to_string(image)

            return extracted_text
        except Exception as e:
            return f"Error: {str(e)}"

    def get_drive_service():
        try:
            creds_dict = dict(st.secrets["gcp_service_account"])
            if not creds_dict["private_key"]: return None
            creds = service_account.Credentials.from_service_account_info(
                creds_dict, scopes=['https://www.googleapis.com/auth/drive.readonly']
            )
            return build('drive', 'v3', credentials=creds)
        except: return None

    def get_google_file_id(url):
        match = re.search(r"(?:/d/|id=)([a-zA-Z0-9-_]+)", url)
        return match.group(1) if match else None

    def extract_from_drive_api(url, is_doc=True):
        file_id = get_google_file_id(url)
        if not file_id: return None

        service = get_drive_service()
        if not service: return extract_text_from_google_public_pdf(url)

        try:
            if is_doc:
                request = service.files().export_media(fileId=file_id, mimeType='application/pdf')
            else:
                request = service.files().get_media(fileId=file_id)

            fh = io.BytesIO()
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while done is False:
                status, done = downloader.next_chunk()
            
            return extract_text_with_ocr_fallback(fh.getvalue(), "pdf")
        except Exception:
             return extract_text_from_google_public_pdf(url)

    def extract_text_from_google_public_pdf(url):
        file_id = get_google_file_id(url)
        if not file_id: return "Error: Bad URL"
        
        if "document/d/" in url:
            download_url = f"https://docs.google.com/document/d/{file_id}/export?format=pdf"
        else:
            download_url = f"https://drive.google.com/uc?id={file_id}&export=download"
        
        try:
            response = requests.get(download_url, timeout=15)
            response.raise_for_status()
            return extract_text_with_ocr_fallback(response.content, "pdf")
        except Exception as e:
            return f"Public Access Error: {str(e)}"

    def extract_sharepoint_content(url):
        clean_url = url.split('?')[0]
        download_url = f"{clean_url}?download=1"
        try:
            response = requests.get(download_url, headers=HEADERS, timeout=15, allow_redirects=True)
            content_type = response.headers.get('Content-Type', '').lower()
            
            if 'text/html' in content_type:
                return extract_text_generic(url)
            elif 'pdf' in content_type:
                return extract_text_with_ocr_fallback(response.content, "pdf")
            elif 'image' in content_type:
                return extract_text_with_ocr_fallback(response.content, "png")
            else:
                return response.text
        except Exception as e:
            return f"SharePoint Error: {str(e)}"

    def extract_text_generic(url):
        try:
            session = requests.Session()
            retry = Retry(connect=3, backoff_factor=0.5)
            adapter = HTTPAdapter(max_retries=retry)
            session.mount('https://', adapter)
            response = session.get(url, headers=HEADERS, timeout=10)
            soup = BeautifulSoup(response.content, 'html.parser')
            for tag in soup(["script", "style", "nav", "footer", "noscript"]): tag.decompose()
            return ' '.join(soup.get_text(separator=' ').split())
        except Exception as e:
            return f"Web Error: {str(e)}"

    def smart_fetch_content(url):
        url_lower = url.lower()
        if "docs.google.com/document" in url_lower: return extract_from_drive_api(url, is_doc=True)
        elif "drive.google.com" in url_lower:
            if "/folders/" in url_lower: return "Error: Drive Folders not supported."
            return extract_from_drive_api(url, is_doc=False)
        elif "sharepoint.com" in url_lower or "1drv.ms" in url_lower: return extract_sharepoint_content(url)
        elif "notion.site" in url_lower: return extract_text_generic(url)
        else: return extract_text_generic(url)

    # ==============================================================================
    #  AI ANALYSIS
    # ==============================================================================

    def get_mistral_analysis(text_content):
        if not text_content or len(text_content) < 50 or text_content.strip().startswith("Error"): return None

        clean_content = text_content[:20000]

        system_prompt = f"""
        You are an expert Senior Technical Curriculum Architect. 
        Your task is to analyze assignment descriptions and extract structured metadata.
        
        CURRICULUM CONTEXT:
        {CURRICULUM_CONTEXT[:10000]}

        OUTPUT FORMAT: JSON Object ONLY.

        FIELDS TO EXTRACT:
        1. "question_text": 
           - A professional executive summary (2-4 sentences) of WHAT needs to be built.
        
        2. "tech_stacks": 
           - LIST the required technologies.
           - Map to: [JAVA, PYTHON, JAVASCRIPT, HTML, CSS, SQL, REACT_JS, NODE_JS, EXPRESS_JS, SPRING_BOOT, DSA, SYSTEM_DESIGN, WEB_DEVELOPMENT, CLOUD_COMPUTING, DATA_SCIENCE].
           - Fallback: GENERAL.
        
        3. "difficulty_level": 
           - EASY | MEDIUM | HARD based on complexity.

        4. "question_type":
           - CODING | PROJECT | ASSIGNMENT | CASE_STUDY.
           - Default: ASSIGNMENT.

        5. "curriculum_coverage":
           - COVERED | NOT_COVERED | N/A.
           - Check against CURRICULUM CONTEXT.
        """

        user_prompt = f"""
        Analyze this assignment text:
        ---
        {clean_content} 
        ---
        """

        headers = {"Authorization": f"Bearer {MISTRAL_API_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": MODEL_NAME, 
            "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            "temperature": 0.1, 
            "response_format": {"type": "json_object"}
        }

        try:
            response = requests.post(MISTRAL_CHAT_URL, headers=headers, json=payload, timeout=60)
            return json.loads(response.json()['choices'][0]['message']['content'])
        except: return None

    # ==============================================================================
    #  MAIN UI
    # ==============================================================================

    if "results_data" not in st.session_state:
        st.session_state.results_data = []

    input_method = st.radio("Choose Input Method", ["Paste Text", "Upload CSV"], horizontal=True)
    
    input_df = pd.DataFrame()

    if input_method == "Paste Text":
        input_text = st.text_area("Paste Data (Tab-Separated)", height=150, 
                                  placeholder="JOB_123\tGoogle\thttps://docs.google.com/...\t2023-10-27")
        if input_text:
            try:
                from io import StringIO
                input_df = pd.read_csv(StringIO(input_text), sep='\t', header=None, names=["job_id", "company_name", "assignment_link", "assignment_date"])
            except: st.error("Invalid format. Use Tab-Separated values.")
            
    elif input_method == "Upload CSV":
        uploaded_file = st.file_uploader("Upload CSV", type="csv")
        if uploaded_file:
            try:
                input_df = pd.read_csv(uploaded_file)
                # Normalize headers
                input_df.columns = [c.strip().lower() for c in input_df.columns]
                required = ["job_id", "company_name", "assignment_link", "assignment_date"]
                if not all(col in input_df.columns for col in required):
                    st.error(f"CSV must contain columns: {required}")
                    input_df = pd.DataFrame()
            except: st.error("Error reading CSV.")

    if not input_df.empty:
        st.dataframe(input_df.head(), use_container_width=True)

        if st.button("🚀 Analyze Assignments"):
            if not MISTRAL_API_KEY:
                st.error("API Key missing.")
            else:
                results = []
                bar = st.progress(0, "Initializing...")
                
                rows = input_df.to_dict('records')
                total = len(rows)

                for i, row in enumerate(rows):
                    link = str(row.get('assignment_link', '')).strip()
                    job_id = str(row.get('job_id', ''))
                    company = str(row.get('company_name', 'Unknown'))
                    date_val = str(row.get('assignment_date', datetime.datetime.now().strftime("%Y-%m-%d")))
                    
                    if not link: continue

                    # Fetch & OCR
                    extracted_text = smart_fetch_content(link)
                    
                    # Analyze
                    analysis = get_mistral_analysis(extracted_text)
                    
                    # Format Defaults
                    question_text = "FAILED: Content empty or unrecognizable"
                    q_type = "ASSIGNMENT"
                    tech = "GENERAL"
                    diff = "MEDIUM"
                    curr = "N/A"

                    if analysis:
                        question_text = analysis.get("question_text", question_text)
                        q_type = analysis.get("question_type", q_type)
                        tech = analysis.get("tech_stacks", tech)
                        diff = analysis.get("difficulty_level", diff)
                        curr = analysis.get("curriculum_coverage", curr)
                    elif extracted_text.startswith("Error"):
                        question_text = f"FAILED: {extracted_text}"

                    res = {
                        "job_id": job_id,
                        "company_name": company,
                        "question_text": question_text,
                        "question_type": q_type,
                        "tech_stacks": tech,
                        "difficulty_level": diff,
                        "curriculum_coverage": curr,
                        "question_uid": uuid.uuid4().hex,
                        "assignment_date": date_val,
                        "question_creation_datetime": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "assignment_link": link,
                        "product": st.session_state.get("product", "N/A")
                    }
                    results.append(res)
                    bar.progress((i+1)/total, f"Processing {i+1}/{total}")

                st.session_state.results_data = results
                bar.empty()
                st.success("Analysis Complete!")

    if st.session_state.results_data:
        final_df = pd.DataFrame(st.session_state.results_data)
        
        # Apply strict enum formatting
        enum_target_cols = ["question_type", "tech_stacks", "difficulty_level", "curriculum_coverage"]
        for col in enum_target_cols:
            if col in final_df.columns:
                final_df[col] = final_df[col].apply(force_enum_format)

        # Output Columns Order
        output_cols = [
            "job_id", "company_name", "question_text", "question_type", "tech_stacks", 
            "difficulty_level", "curriculum_coverage", "question_uid", 
            "assignment_date", "question_creation_datetime", "assignment_link", "product"
        ]
        
        # Ensure columns exist
        for c in output_cols:
            if c not in final_df.columns: final_df[c] = "N/A"
            
        final_df = final_df[output_cols]

        # Display & Save
        st.dataframe(final_df, use_container_width=True)
        
        csv = final_df.to_csv(index=False).encode('utf-8')
        st.download_button("📥 Download Analysis CSV", csv, "assignments_analysis.csv", "text/csv")
        
        write_to_sheet(final_df)