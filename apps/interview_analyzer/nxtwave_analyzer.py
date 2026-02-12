import datetime
import uuid
import streamlit as st
import pandas as pd
import sys
import os
import requests
import json
import gspread
import subprocess
import re
import time
import random
import math
import io
import gdown
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from dotenv import load_dotenv
from io import StringIO
from pypdf import PdfReader

def app():
    # ==============================================================================
    #  CONFIGURATION & SECRETS
    # ==============================================================================
    
    def get_secret_int(name, default):
        try:
            return int(st.secrets.get(name, default))
        except Exception:
            return default

    def get_secret_float(name, default):
        try:
            return float(st.secrets.get(name, default))
        except Exception:
            return default

    # Load environment variables from streamlit secrets
    MISTRAL_API_KEY = st.secrets.get("MISTRAL_API_KEY")
    MISTRAL_TRANSCRIBE_API_KEY = st.secrets.get("MISTRAL_TRANSCRIBE_API_KEY")
    GITHUB_GIST_TOKEN = st.secrets.get("GITHUB_GIST_TOKEN")

    # Endpoints
    MISTRAL_TRANSCRIBE_URL = "https://api.mistral.ai/v1/audio/transcriptions"
    MISTRAL_CHAT_URL = "https://api.mistral.ai/v1/chat/completions"
    GIST_API_URL = "https://api.github.com/gists"
    MODEL_NAME = "mistral-large-latest"
    MISTRAL_CHAT_MIN_INTERVAL_SECONDS = get_secret_float("MISTRAL_CHAT_MIN_INTERVAL_SECONDS", 1.2)
    MISTRAL_CHAT_MAX_RETRIES_PER_KEY = get_secret_int("MISTRAL_CHAT_MAX_RETRIES_PER_KEY", 4)
    QNA_CHUNK_SIZE = get_secret_int("QNA_CHUNK_SIZE", 18000)
    QNA_CHUNK_OVERLAP = get_secret_int("QNA_CHUNK_OVERLAP", 1200)

    # Sheets Configuration
    GSHEET_ID = "1HgOg9AS2fJ5UIyvkg3eJlaIm38MSunoW-bcOcagYc1c"
    NXTWAVE_QA_SUBSHEET_NAME = "interview_Q&A"

    # ==============================================================================
    #  CURRICULUM PDF LOADER
    # ==============================================================================
    def get_curriculum_text():
        """Reads curriculum.pdf from the project root and extracts text for AI context."""
        pdf_path = "curriculum.pdf"
        text = ""
        if os.path.exists(pdf_path):
            try:
                reader = PdfReader(pdf_path)
                for page in reader.pages:
                    text += (page.extract_text() or "") + "\n"
                return text.strip()
            except Exception as e:
                return f"Error reading PDF: {e}"
        return "No curriculum.pdf found in folder."

    # Load curriculum context for the AI
    curriculum_context = get_curriculum_text()

    # ==============================================================================
    #  PROMPTS (LOADED FROM FILES)
    # ==============================================================================
    PROMPT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "prompts"))

    def load_prompt_file(filename):
        prompt_path = os.path.join(PROMPT_DIR, filename)
        try:
            with open(prompt_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            st.error(f"Prompt file not found: {prompt_path}")
            return ""

    QNA_PROMPT = load_prompt_file("q&a.txt")
    CLASSIFY_PROMPT_TEMPLATE = load_prompt_file("classify.txt")
    CLASSIFY_PROMPT = CLASSIFY_PROMPT_TEMPLATE.replace("{{CURRICULUM_CONTEXT}}", curriculum_context[:15000])

    # ==============================================================================
    #  GCP AUTHENTICATION & DRIVE API
    # ==============================================================================

    def get_gcp_creds_object():
        """Returns the credentials object for API usage."""
        try:
            creds_dict = dict(st.secrets["gcp_service_account"])
            if not creds_dict.get("private_key"):
                st.error("Google service account private_key is missing in Streamlit secrets.")
                return None
            # Scopes for Drive (Read Only) and Sheets
            scopes = [
                'https://www.googleapis.com/auth/spreadsheets', 
                'https://www.googleapis.com/auth/drive.readonly' 
            ]
            return Credentials.from_service_account_info(creds_dict, scopes=scopes)
        except Exception as e: 
            st.error(f"Credentials Error: {e}")
            return None

    def get_gspread_client():
        try:
            creds = get_gcp_creds_object()
            if not creds: return None
            return gspread.authorize(creds)
        except: return None

    gs_client = get_gspread_client()

    # ==============================================================================
    #  ROBUST GOOGLE DRIVE API DOWNLOADER
    # ==============================================================================

    def download_from_drive_api(file_id, output_path):
        """
        Downloads file using Google Drive API (Service Account) to bypass quota issues.
        """
        try:
            creds = get_gcp_creds_object()
            if not creds:
                return "Credentials Error"

            service = build('drive', 'v3', credentials=creds)
            request = service.files().get_media(fileId=file_id)
            
            with io.FileIO(output_path, 'wb') as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False
                
                # Progress Bar for Download
                progress_bar = st.progress(0, text="Downloading via Drive API...")
                
                while done is False:
                    status, done = downloader.next_chunk()
                    if status:
                        progress_bar.progress(min(status.progress(), 1.0), text=f"Downloading... {int(status.progress() * 100)}%")
                
                progress_bar.empty()
            
            return "Success"
        except Exception as e:
            if "File not found" in str(e):
                return "File Not Found (Check Sharing)"
            return str(e)

    # ==============================================================================
    #  GIST UPLOAD FUNCTION
    # ==============================================================================

    def create_gist(filename, content):
        """Creates a public Gist and returns the URL."""
        if not GITHUB_GIST_TOKEN:
            return "Gist Token Missing"
        
        headers = {
            'Authorization': f'token {GITHUB_GIST_TOKEN}',
            'Accept': 'application/vnd.github.v3+json',
        }
        payload = {
            'description': f'Transcript for {filename}',
            'public': True,
            'files': { filename: { 'content': content } }
        }
        try:
            response = requests.post(GIST_API_URL, headers=headers, json=payload, timeout=20)
            if response.status_code == 201:
                return response.json().get('html_url', 'Error retrieving URL')
            else:
                return f"Error: {response.status_code}"
        except Exception as e:
            return f"Upload Failed: {e}"

    # ==============================================================================
    #  FFMPEG MEDIA PROCESSING
    # ==============================================================================

    def check_ffmpeg_installed():
        try:
            subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except FileNotFoundError:
            return False

    def get_media_duration(media_path):
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", media_path]
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=True)
            return float(result.stdout)
        except: return None

    def validate_video_file(video_path, min_size_bytes=100 * 1024):
        if not os.path.exists(video_path):
            return False, "File not found"
        file_size = os.path.getsize(video_path)
        if file_size < min_size_bytes:
            return False, f"File too small ({file_size / 1024:.2f} KB)"
        duration = get_media_duration(video_path)
        if duration is None or duration <= 0:
            return False, "Unreadable video (ffprobe failed)"
        return True, ""

    def extract_audio_segment(video_path, audio_output_path, start_time, end_time):
        start_time = float(start_time)
        end_time = float(end_time)
        if end_time <= start_time:
            raise ValueError(f"Invalid segment window: start={start_time}, end={end_time}")

        duration = end_time - start_time
        last_error = "Unknown ffmpeg error"
        commands = [
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(start_time), "-i", video_path, "-t", str(duration),
                "-vn", "-acodec", "libmp3lame", "-q:a", "2", audio_output_path
            ],
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", video_path, "-ss", str(start_time), "-to", str(end_time),
                "-vn", "-acodec", "libmp3lame", "-q:a", "2", audio_output_path
            ]
        ]

        for command in commands:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if result.returncode == 0 and os.path.exists(audio_output_path) and os.path.getsize(audio_output_path) > 0:
                return
            last_error = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()

        raise RuntimeError(f"FFmpeg extraction failed: {last_error}")

    def split_audio_into_chunks(audio_path, chunk_duration_seconds=600):
        total_duration = get_media_duration(audio_path)
        if total_duration is None or total_duration <= chunk_duration_seconds:
            return [audio_path]
        
        audio_dir = os.path.dirname(audio_path)
        audio_base = os.path.splitext(os.path.basename(audio_path))[0]
        chunk_paths = []
        start = 0
        i = 0
        while start < total_duration:
            chunk_name = os.path.join(audio_dir, f"{audio_base}_part_{i}.mp3")
            command = [
                "ffmpeg", "-i", audio_path, "-ss", str(start), "-t", str(chunk_duration_seconds),
                "-c", "copy", chunk_name, "-y"
            ]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            chunk_paths.append(chunk_name)
            start += chunk_duration_seconds
            i += 1
        return chunk_paths

    # ==============================================================================
    #  TRANSCRIPT FORMATTING & CLEANING
    # ==============================================================================

    def format_timestamp_clean(seconds):
        seconds = int(seconds)
        hours, remainder = divmod(seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours:02}:{minutes:02}:{secs:02}"

    def mistral_json_to_clean_text(segments, offset_seconds=0):
        text_output = ""
        for segment in segments:
            start = segment.get('start', 0) + offset_seconds
            text = segment.get('text', '').strip()
            text_output += f"[{format_timestamp_clean(start)}]  {text}\n"
        return text_output

    def clean_transcript_hallucinations(transcript_text):
        lines = transcript_text.split('\n')
        cleaned_lines = []
        last_text_norm = ""
        consecutive_repeat_count = 0
        
        for line in lines:
            line = line.strip()
            if not line: continue
            match = re.search(r'(\[.*?\]|\d{2}:\d{2}:\d{2}.*?)\s*(.*)', line)
            if match:
                current_text_raw = match.group(2).strip()
                current_text_norm = re.sub(r'[^\w]', '', current_text_raw.lower())
                if not current_text_norm: continue
                if current_text_norm == last_text_norm:
                    consecutive_repeat_count += 1
                else:
                    consecutive_repeat_count = 0
                    last_text_norm = current_text_norm
                if consecutive_repeat_count < 2:
                    cleaned_lines.append(line)
            else:
                cleaned_lines.append(line)
        return "\n".join(cleaned_lines)

    # ==============================================================================
    #  MISTRAL API & LARGE FILE PROCESSING
    # ==============================================================================

    def get_rotated_mistral_chat_keys():
        return [MISTRAL_API_KEY] if MISTRAL_API_KEY else [None]

    def throttle_mistral_chat(min_interval_seconds):
        last_call_ts = st.session_state.get("mistral_last_chat_call_ts", 0.0)
        now = time.time()
        wait_for = min_interval_seconds - (now - last_call_ts)
        if wait_for > 0:
            time.sleep(wait_for)
        st.session_state["mistral_last_chat_call_ts"] = time.time()

    def compute_retry_wait_seconds(attempt, retry_after_header=None):
        if retry_after_header:
            try:
                retry_after = float(retry_after_header)
                if retry_after > 0:
                    return min(retry_after, 30.0)
            except Exception:
                pass
        return min((2 ** attempt) + random.uniform(0.2, 0.9), 30.0)

    def get_mistral_completion(prompt, content, max_retries=None):
        if max_retries is None:
            max_retries = MISTRAL_CHAT_MAX_RETRIES_PER_KEY
        payload = {
            "model": MODEL_NAME,
            "messages": [
                {"role": "system", "content": prompt + " Return ONLY valid JSON. No markdown."},
                {"role": "user", "content": content}
            ],
            "temperature": 0.1
        }
        last_error = None
        for key in get_rotated_mistral_chat_keys():
            headers = {
                "Authorization": f"Bearer {key}" if key else "",
                "Content-Type": "application/json",
                "Accept": "application/json"
            }
            for attempt in range(max_retries):
                try:
                    throttle_mistral_chat(MISTRAL_CHAT_MIN_INTERVAL_SECONDS)
                    response = requests.post(MISTRAL_CHAT_URL, headers=headers, json=payload, timeout=120)
                    if response.status_code in (429, 500, 502, 503, 504):
                        wait = compute_retry_wait_seconds(attempt, response.headers.get("Retry-After"))
                        time.sleep(wait)
                        last_error = f"{response.status_code} {response.reason}"
                        continue
                    response.raise_for_status()
                    res_json = response.json()
                    clean_text = res_json.get('choices', [{}])[0].get('message', {}).get('content', "")
                    clean_text = clean_text.replace("```json", "").replace("```", "").strip()
                    return clean_text or "[]"
                except Exception as e:
                    last_error = e
                    if attempt < max_retries - 1:
                        time.sleep(compute_retry_wait_seconds(attempt))
                        continue
        st.error(f"Q&A extraction failed after retrying all chat keys: {last_error}")
        return "[]"

    def generate_transcript(audio_path, output_txt_path):
        chunks = split_audio_into_chunks(audio_path)
        headers = {"Authorization": f"Bearer {MISTRAL_TRANSCRIBE_API_KEY}"}
        data = {"model": "voxtral-mini-latest", "timestamp_granularities": ["segment"], "response_format": "verbose_json"}
        total_offset = 0
        full_transcript_buffer = ""
        
        for chunk in chunks:
            with open(chunk, "rb") as audio_file:
                files = {"file": (os.path.basename(chunk), audio_file, "audio/mpeg")}
                try:
                    resp = requests.post(MISTRAL_TRANSCRIBE_URL, headers=headers, files=files, data=data, timeout=300)
                    if resp.status_code == 200:
                        segments = resp.json().get("segments", [])
                        full_transcript_buffer += mistral_json_to_clean_text(segments, total_offset)
                        total_offset += get_media_duration(chunk)
                except Exception as e:
                    print(f"Transcribe Error: {e}")
            if chunk != audio_path:
                os.remove(chunk)
        
        final_clean_text = clean_transcript_hallucinations(full_transcript_buffer)
        with open(output_txt_path, "w", encoding="utf-8") as f:
            f.write(final_clean_text)

    def process_large_transcript_with_overlap(transcript, prompt, chunk_size=12000, overlap=1000):
        total_length = len(transcript)
        start = 0
        all_extracted_data = []
        progress_bar = st.progress(0, text="Analyzing huge transcript in chunks...")
        while start < total_length:
            end = min(start + chunk_size, total_length)
            if end < total_length:
                next_newline = transcript.find('\n', end)
                if next_newline != -1 and next_newline - end < 200: end = next_newline
            chunk_text = transcript[start:end]
            combined_input = f"Analyze this interview segment:\n\n{chunk_text}"
            result = get_mistral_completion(prompt, combined_input)
            try:
                data = json.loads(result)
                if isinstance(data, list): all_extracted_data.extend(data)
                elif isinstance(data, dict): all_extracted_data.append(data)
            except: pass 
            progress_bar.progress(min(end / total_length, 1.0))
            start += (chunk_size - overlap)
            if start >= total_length: break
        progress_bar.empty()
        return all_extracted_data

    def deduplicate_qna(qna_list):
        if not qna_list: return []
        df = pd.DataFrame(qna_list)
        if 'question_text' in df.columns:
            df.drop_duplicates(subset=['question_text'], keep='first', inplace=True)
        return df.to_dict('records')

    CLASSIFY_FIELDS = [
        "question_type", "question_concept", "difficulty",
        "topic", "sub_topic", "relevancy_score", "curriculum_coverage"
    ]

    def merge_classification(original_list, classified_list):
        index = {}
        for item in classified_list:
            key = str(item.get("question_text", "")).strip()
            if key:
                index[key] = item

        merged = []
        for item in original_list:
            merged_item = dict(item)
            key = str(item.get("question_text", "")).strip()
            classified = index.get(key, {})
            for field in CLASSIFY_FIELDS:
                if field in classified:
                    merged_item[field] = classified[field]
            for field in CLASSIFY_FIELDS:
                if field not in merged_item:
                    merged_item[field] = "N/A"
            merged.append(merged_item)
        return merged

    def classify_qna_list(qna_list, prompt, batch_size=12):
        if not qna_list:
            return []
        classified = []
        for i in range(0, len(qna_list), batch_size):
            batch = qna_list[i:i + batch_size]
            content = json.dumps(batch, ensure_ascii=False)
            result = get_mistral_completion(prompt, content)
            try:
                data = json.loads(result)
                if isinstance(data, list):
                    classified.extend(data)
                elif isinstance(data, dict):
                    classified.append(data)
            except Exception:
                pass
        return merge_classification(qna_list, classified)

    # ==============================================================================
    #  DATA PROCESSING & NORMALIZATION (STRICT ENFORCEMENT)
    # ==============================================================================

    def load_file_content(filename):
        if os.path.exists(filename):
            with open(filename, 'r', encoding='utf-8') as f:
                return f.read()
        return ""

    def force_enum_format(val):
        """Converts any string to UPPERCASE_SNAKE_CASE."""
        if pd.isna(val) or str(val).strip() == "" or str(val).upper() == "N/A":
            return "N/A"
        # 1. To Uppercase
        res = str(val).upper().strip()
        # 2. Replace any non-alphanumeric char (spaces, dashes, brackets) with underscore
        res = re.sub(r'[^A-Z0-9]+', '_', res)
        # 3. Remove trailing/leading underscores
        return res.strip('_')

    def write_to_nxtwave_sheet_final(data_df):
        if gs_client is None: 
            st.error("Google Sheets Client not initialized.")
            return False
        try:
            sh = gs_client.open_by_key(GSHEET_ID)
            try:
                worksheet = sh.worksheet(NXTWAVE_QA_SUBSHEET_NAME)
            except gspread.WorksheetNotFound:
                worksheet = sh.add_worksheet(title=NXTWAVE_QA_SUBSHEET_NAME, rows=1000, cols=30)
            
            headers = [
                "user_id", "full_name", "mobile_number", "job_id", "company_name",
                "question_text", "answer_text", "relevancy_score", "question_type",
                "tech_stacks", "topic", "sub_topic", "difficulty",
                "interview_round", "clip_start_time", "clip_end_time",
                "video_link", "transcript_link", "drive_file_id",
                "curriculum_coverage",
                "question_uid", "interview_date",
                "question_creation_datetime", "source_type", "product"
            ]
            
            current_headers = worksheet.row_values(1)
            if not current_headers:
                worksheet.append_row(headers)
            elif current_headers != headers:
                worksheet.update([headers], "A1")
            
            column_mapping = {
                "Questions": "question_text",
                "Answers": "answer_text",
                "Question type": "question_type",
                "Techstack name": "tech_stacks",
                "Difficulty": "difficulty",
                "Video Link": "video_link",
                "Transcript Link": "transcript_link",
                "fullName": "full_name",
                "MobileNumber": "mobile_number",
                "Analysis Date Time": "analysis_date_time",
                "questions": "question_text",
                "answers": "answer_text"
            }
            
            data_df_renamed = data_df.rename(columns=column_mapping)
            
            # Ensure all headers exist
            for h in headers:
                if h not in data_df_renamed.columns: data_df_renamed[h] = "N/A"
            
            df_to_write = data_df_renamed[headers]
            
            # Force all columns to string to avoid PyArrow errors
            df_to_write = df_to_write.astype(str)
            
            rows = df_to_write.fillna("").values.tolist()
            if rows: worksheet.append_rows(rows)
            st.toast("Saved to interview_Q&A!", icon="✅")
            return True
            
        except Exception as e:
            st.error(f"Sheet Error: {e}")
            return False

    # ==============================================================================
    #  MAIN APP UI
    # ==============================================================================

    DIRS = ['DownloadedVideos', 'GeneratedTranscripts', 'Q&A']
    for d in DIRS:
        if not os.path.exists(d): os.makedirs(d)

    input_df = pd.DataFrame()
    is_input_valid = False
    MANDATORY_COLS = ['drive_file_id']
    ALL_COLS = ['user_id', 'fullName', 'MobileNumber', 'interview_round', 'drive_file_id', 'job_id', 'company_name', 'clip_start_time', 'clip_end_time']

    input_method = st.radio("Choose input method:", ["Upload CSV", "Paste Text"], horizontal=True, index=1)

    if input_method == "Upload CSV":
        uploaded_file = st.file_uploader("Choose a CSV file", type=["csv", "txt"])
        if uploaded_file:
            try:
                input_df = pd.read_csv(uploaded_file)
                if all(col in input_df.columns for col in MANDATORY_COLS):
                    is_input_valid = True
                else:
                    st.error(f"Missing mandatory columns: {MANDATORY_COLS}")
            except: st.error("Invalid CSV")

    elif input_method == "Paste Text":
        paste_text = st.text_area("Paste Data (Tab-Separated)", height=150, placeholder="user123\tJohn Doe\t...\t1gfZvlSq...\tJOB01\tMyCompany\t0\t300")
        if paste_text.strip():
            try:
                input_df = pd.read_csv(StringIO(paste_text), sep='\t', header=None)
                num_cols = len(input_df.columns)
                if num_cols == 9:
                    input_df.columns = ALL_COLS
                    is_input_valid = True
                elif num_cols == 8:
                    input_df.columns = ALL_COLS[:8]
                    input_df['clip_end_time'] = None
                    is_input_valid = True
                elif num_cols == 7:
                    input_df.columns = ALL_COLS[:7]
                    input_df['clip_start_time'] = 0
                    input_df['clip_end_time'] = None
                    is_input_valid = True
                else:
                    st.warning(f"Expected 7, 8, or 9 columns. Got {num_cols}.")
            except: st.error("Invalid Text Format")

    if is_input_valid and not input_df.empty:
        for col in ALL_COLS:
            if col not in input_df.columns:
                input_df[col] = None
        input_df.fillna('N/A', inplace=True)

        if 'clip_start_time' in input_df.columns:
            input_df['clip_start_time'] = pd.to_numeric(input_df['clip_start_time'], errors='coerce')
        if 'clip_end_time' in input_df.columns:
            input_df['clip_end_time'] = pd.to_numeric(input_df['clip_end_time'], errors='coerce')
        
        def clean_drive_id(val):
            match = re.search(r"(?:id=|/d/)([a-zA-Z0-9_-]{10,})", str(val))
            return match.group(1) if match else str(val).strip()
        
        input_df['drive_file_id'] = input_df['drive_file_id'].apply(clean_drive_id)
        
        if 'MobileNumber' in input_df.columns:
            input_df['MobileNumber'] = input_df['MobileNumber'].astype(str)
            
        st.write("### Preview Input Data")
        st.dataframe(input_df, width="stretch")

    # ==============================================================================
    #  PROCESSING PIPELINE
    # ==============================================================================

    def process_single_row(row):
        user_id = str(row['user_id']).strip()
        file_id = str(row['drive_file_id']).strip()
        full_name = str(row['fullName'])
        mobile = str(row['MobileNumber'])
        job_id = str(row['job_id'])
        company_name = str(row['company_name'])
        round_no = str(row['interview_round'])
        
        raw_start, raw_end = row['clip_start_time'], row['clip_end_time']
        def is_invalid_time(val): return pd.isna(val) or str(val).strip() == "" or val == 'N/A'
        
        process_full_video = is_invalid_time(raw_end)
        start_time = 0.0 if is_invalid_time(raw_start) else float(raw_start)
        end_time = 0.0 if is_invalid_time(raw_end) else float(raw_end)

        url = f"https://drive.google.com/file/d/{file_id}/view"
        video_path = os.path.join("DownloadedVideos", f"{file_id}.mp4")
        
        display_name = full_name if full_name != 'nan' and full_name != 'N/A' else "Candidate"
        display_uid = user_id if user_id != 'nan' and user_id != 'N/A' else "No UID"
        
        st.markdown("---")
        with st.expander(f"🚀 Processing: {display_uid} | Name: {display_name} | Co: {company_name}", expanded=True):
            
            # 1. Download + validate (re-download if cached file is corrupted/incomplete)
            def safe_remove(path):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except Exception:
                    pass

            video_ok, video_reason = validate_video_file(video_path)
            if not video_ok and os.path.exists(video_path):
                st.warning(f"Cached video is invalid ({video_reason}). Re-downloading...")
                safe_remove(video_path)

            if not os.path.exists(video_path):
                with st.spinner("📥 Downloading Video (Gdown first)..."):
                    try:
                        gdown.download(url, video_path, quiet=False, fuzzy=True)
                    except Exception as e:
                        st.warning(f"Gdown download failed ({e}). Trying Drive API fallback...")
                        safe_remove(video_path)

                video_ok, video_reason = validate_video_file(video_path)
                if not video_ok:
                    if os.path.exists(video_path):
                        st.warning(f"Gdown file invalid ({video_reason}). Trying Drive API fallback...")
                        safe_remove(video_path)

                    with st.spinner("📥 Downloading Video (Drive API fallback)..."):
                        result = download_from_drive_api(file_id, video_path)

                    video_ok, video_reason = validate_video_file(video_path)
                    if result != "Success" or not video_ok:
                        if result != "Success":
                            st.error(f"Drive API Download failed ({result}).")
                        else:
                            st.error(f"Drive API file invalid ({video_reason}).")
                        safe_remove(video_path)

            final_ok, final_reason = validate_video_file(video_path)
            if not final_ok:
                st.error(f"❌ Failed to get a valid video file ({final_reason}).")
                safe_remove(video_path)
                return

            # 2. Duration Check
            if process_full_video or end_time == 0:
                total_duration = get_media_duration(video_path)
                if total_duration:
                    end_time = total_duration
                    st.info(f"ℹ️ Full video duration: {end_time:.2f} sec.")
                else:
                    st.error("❌ Could not determine duration (File might be corrupted).")
                    return
            
            st.write(f"**Drive ID:** `{file_id}` | **Segment:** `{start_time} - {end_time}` sec")
            st.video(video_path, start_time=int(start_time))

            base_name = f"{file_id}_{int(start_time)}_{int(end_time)}"
            audio_path = os.path.join("DownloadedVideos", f"{base_name}.mp3")
            transcript_path = os.path.join("GeneratedTranscripts", f"{base_name}.txt")
            qna_path = os.path.join("Q&A", f"{base_name}_consolidated.csv")

            # 3. Extract Audio
            if not os.path.exists(audio_path):
                with st.spinner("🎧 Extracting Audio..."):
                    extract_audio_segment(video_path, audio_path, start_time, end_time)
            
            # 4. Transcribe
            if not os.path.exists(transcript_path):
                with st.spinner("🗣️ Generating Transcript..."):
                    generate_transcript(audio_path, transcript_path)
            
            transcript_text = load_file_content(transcript_path)
            
            # --- GIST UPLOAD ---
            gist_link = "N/A"
            if transcript_text:
                with st.spinner("🔗 Creating Gist Link..."):
                    gist_link = create_gist(f"transcript_{base_name}.txt", transcript_text)
                    st.write(f"**Transcript Gist:** [Link]({gist_link})")
            
            # 5. Q&A Extraction
            if not os.path.exists(qna_path):
                with st.spinner("Extracting Q&A..."):
                    raw_qna_list = process_large_transcript_with_overlap(
                        transcript_text,
                        QNA_PROMPT,
                        chunk_size=QNA_CHUNK_SIZE,
                        overlap=QNA_CHUNK_OVERLAP
                    )
                    unique_qna_list = deduplicate_qna(raw_qna_list)
                    classified_qna_list = classify_qna_list(unique_qna_list, CLASSIFY_PROMPT)
                    
                    qna_df = pd.DataFrame(classified_qna_list)
                    
                    if not qna_df.empty:
                        # Map Internal AI result to DataFrame Columns
                        qna_df.rename(columns={
                            'question_text': 'Questions', 
                            'answer_text': 'Answers',
                            'question_type': 'Question type', 
                            'question_concept': 'Techstack name',
                            'difficulty': 'Difficulty',
                            'topic': 'topic',
                            'sub_topic': 'sub_topic',
                            'relevancy_score': 'relevancy_score',
                            'curriculum_coverage': 'curriculum_coverage'
                        }, inplace=True)

                        qna_df['user_id'] = user_id
                        qna_df['fullName'] = full_name
                        qna_df['MobileNumber'] = mobile
                        qna_df['job_id'] = job_id
                        qna_df['company_name'] = company_name
                        qna_df['interview_round'] = round_no
                        qna_df['clip_start_time'] = start_time
                        qna_df['clip_end_time'] = end_time
                        qna_df['drive_file_id'] = file_id
                        qna_df['Video Link'] = url 
                        qna_df['Transcript Link'] = gist_link 
                        
                        # --- STRICT ENUM FORMATTING LOGIC ---
                        enum_cols = ['Question type', 'Techstack name', 'Difficulty', 'topic', 'sub_topic', 'curriculum_coverage']
                        for col in enum_cols:
                            if col in qna_df.columns:
                                        qna_df[col] = qna_df[col].apply(force_enum_format)


                        qna_df.to_csv(qna_path, index=False)
                    else:
                        st.warning("No Q&A pairs found.")
            
            # 6. Display & Save
            if os.path.exists(qna_path):
                final_df = pd.read_csv(qna_path)
                
                # Add Analysis Time
                current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                # Rename to exact Sheet Headers
                rename_map = {
                    "Questions": "question_text", "Answers": "answer_text", "Question type": "question_type",
                    "Techstack name": "tech_stacks", "Difficulty": "difficulty",
                    "Video Link": "video_link", "Transcript Link": "transcript_link",
                    "fullName": "full_name", "MobileNumber": "mobile_number",
                    "clip_start_time": "clip_start_time", "clip_end_time": "clip_end_time",
                    "drive_file_id": "drive_file_id", "user_id": "user_id",
                    "job_id": "job_id", "company_name": "company_name", "interview_round": "interview_round"
                }
                final_df.rename(columns=rename_map, inplace=True)

                current_date = datetime.datetime.now().strftime("%Y-%m-%d")
                final_df["question_creation_datetime"] = current_time
                final_df["interview_date"] = current_date
                final_df["source_type"] = "Interview analyser"
                final_df["product"] = st.session_state.get("product", "N/A")
                final_df["question_uid"] = [uuid.uuid4().hex for _ in range(len(final_df))]

                # Strict Column Selection
                sheet_headers = [
                    "user_id", "full_name", "mobile_number", "job_id", "company_name",
                    "question_text", "answer_text", "relevancy_score", "question_type",
                    "tech_stacks", "topic", "sub_topic", "difficulty",
                    "interview_round", "clip_start_time", "clip_end_time",
                    "video_link", "transcript_link", "drive_file_id",
                    "curriculum_coverage",
                    "question_uid", "interview_date",
                    "question_creation_datetime", "source_type", "product"
                ]

                # Verify Existence and Re-apply Enum formatting just in case
                for h in sheet_headers:
                    if h not in final_df.columns: 
                        final_df[h] = "N/A"
                
                enum_fields_final = ["question_type", "tech_stacks", "topic", "sub_topic", "difficulty", "curriculum_coverage"]
                for f in enum_fields_final:
                    final_df[f] = final_df[f].apply(force_enum_format)

                final_df = final_df[sheet_headers].astype(str)
                
                st.subheader("📝 Final Extracted Data")
                # UI now shows exact sheet columns with the required Enum format
                edited_final_df = st.data_editor(final_df, key=f"final_{base_name}", width="stretch", num_rows="dynamic")

                autosave_key = f"autosaved_{base_name}"
                if autosave_key not in st.session_state:
                    with st.spinner(f"☁️ Autosaving to Google Sheets..."):
                        saved = write_to_nxtwave_sheet_final(edited_final_df)
                        if saved:
                            st.session_state[autosave_key] = True
                        else:
                            st.warning("Autosave failed. Please verify Sheets permissions/secrets and retry.")

    if st.button("🚀 Start Analysis Pipeline"):
        if not check_ffmpeg_installed():
            st.error("⚠️ FFmpeg is not installed.")
        elif is_input_valid:
            for idx, row in input_df.iterrows():
                try: process_single_row(row)
                except Exception as e: st.error(f"Error row {idx}: {e}")
            st.success("🎉 Process Complete!")
            st.balloons()
        else:
            st.error("Invalid Input Data")

