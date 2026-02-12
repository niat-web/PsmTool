import streamlit as st
import uuid
import os
import sys
import pandas as pd
import subprocess
import gc
import toml
import re
import time
import math
import glob
import json
import requests
import gspread
from datetime import datetime
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv
from io import StringIO

def app():
    # --- AUTO-CONFIGURE UPLOAD LIMITS ---
    def configure_streamlit_upload_limit():
        config_dir = ".streamlit"
        config_path = os.path.join(config_dir, "config.toml")
        target_limit = 4096  # 4GB
        
        if not os.path.exists(config_dir):
            os.makedirs(config_dir)
        
        current_config = {}
        if os.path.exists(config_path):
            try:
                current_config = toml.load(config_path)
            except:
                current_config = {}
                
        server_conf = current_config.get("server", {})
        current_limit = server_conf.get("maxUploadSize", 200)
        
        if current_limit < target_limit:
            if "server" not in current_config:
                current_config["server"] = {}
            current_config["server"]["maxUploadSize"] = target_limit
            with open(config_path, "w") as f:
                toml.dump(current_config, f)

    configure_streamlit_upload_limit()

    # --- CONFIG ---
    load_dotenv()
    MISTRAL_API_KEY = st.secrets.get("MISTRAL_API_KEY_1") or st.secrets.get("MISTRAL_API_KEY")
    MISTRAL_TRANSCRIBE_API_KEY = st.secrets.get("MISTRAL_TRANSCRIBE_API_KEY") or MISTRAL_API_KEY
    GITHUB_GIST_TOKEN = st.secrets.get("GITHUB_GIST_TOKEN")

    MISTRAL_TRANSCRIBE_URL = "https://api.mistral.ai/v1/audio/transcriptions"
    MISTRAL_CHAT_URL = "https://api.mistral.ai/v1/chat/completions"
    GIST_API_URL = "https://api.github.com/gists"
    MODEL_NAME = "mistral-large-latest"

    GSHEET_ID = "1HgOg9AS2fJ5UIyvkg3eJlaIm38MSunoW-bcOcagYc1c"
    SUBSHEET_NAME = "interview_Q&A"

    DOWNLOAD_DIR = "DownloadedVideos"
    TRANSCRIPT_DIR = "GeneratedTranscripts"
    if not os.path.exists(DOWNLOAD_DIR): os.makedirs(DOWNLOAD_DIR)
    if not os.path.exists(TRANSCRIPT_DIR): os.makedirs(TRANSCRIPT_DIR)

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
    CLASSIFY_PROMPT = CLASSIFY_PROMPT_TEMPLATE.replace("{{CURRICULUM_CONTEXT}}", "")

    # ==============================================================================
    #  HELPERS
    # ==============================================================================
    def get_gcp_creds_object():
        try:
            creds_dict = dict(st.secrets["gcp_service_account"])
            if not creds_dict.get("private_key"):
                st.error("Google service account private_key is missing in Streamlit secrets.")
                return None
            scopes = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive.readonly']
            return Credentials.from_service_account_info(creds_dict, scopes=scopes)
        except Exception as e:
            st.error(f"Google credentials error: {e}")
            return None

    def get_gspread_client():
        try:
            creds = get_gcp_creds_object()
            return gspread.authorize(creds) if creds else None
        except Exception as e:
            st.error(f"Google Sheets client init error: {e}")
            return None

    gs_client = get_gspread_client()

    def write_to_sheet(data_df):
        if gs_client is None:
            st.error("Google Sheets Client not initialized.")
            return False
        try:
            sh = gs_client.open_by_key(GSHEET_ID)
            try: worksheet = sh.worksheet(SUBSHEET_NAME)
            except: worksheet = sh.add_worksheet(title=SUBSHEET_NAME, rows=1000, cols=30)
            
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
            for h in headers:
                if h not in data_df.columns: data_df[h] = "N/A"
            
            df_to_write = data_df[headers].astype(str)
            rows = df_to_write.fillna("").values.tolist()
            if rows: worksheet.append_rows(rows)
            st.toast(f"Saved to {SUBSHEET_NAME}!", icon="✅")
            return True
        except Exception as e:
            st.error(f"Sheet Error: {e}")
            return False

    def create_gist(filename, content):
        if not GITHUB_GIST_TOKEN: return "Gist Token Missing"
        headers = {'Authorization': f'token {GITHUB_GIST_TOKEN}', 'Accept': 'application/vnd.github.v3+json'}
        payload = {'description': f'Transcript for {filename}', 'public': True, 'files': { filename: { 'content': content } }}
        try:
            response = requests.post(GIST_API_URL, headers=headers, json=payload, timeout=20)
            if response.status_code == 201: return response.json().get('html_url', 'Error retrieving URL')
        except: pass
        return "Upload Failed"

    def get_media_duration(media_path):
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", media_path]
        try: 
            return float(subprocess.check_output(cmd).decode().strip())
        except: 
            return 0.0

    def check_ffmpeg_installed():
        try:
            subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except:
            return False

    def extract_audio(video_path, audio_path):
        subprocess.run(["ffmpeg", "-i", video_path, "-vn", "-acodec", "libmp3lame", "-q:a", "2", audio_path, "-y"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # --- ROBUST TRANSCRIPTION LOGIC (Chunking) ---
    def split_audio_into_chunks(audio_path, chunk_duration_seconds=600):
        # Safety Check: File must exist
        if not os.path.exists(audio_path):
            return []

        total_duration = get_media_duration(audio_path)
        if total_duration is None or total_duration <= chunk_duration_seconds: return [audio_path]
        
        audio_dir = os.path.dirname(audio_path)
        audio_base = os.path.splitext(os.path.basename(audio_path))[0]
        chunk_paths = []
        start = 0; i = 0
        while start < total_duration:
            chunk_name = os.path.join(audio_dir, f"{audio_base}_part_{i}.mp3")
            command = ["ffmpeg", "-i", audio_path, "-ss", str(start), "-t", str(chunk_duration_seconds), "-c", "copy", chunk_name, "-y"]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            
            # Verify chunk was created
            if os.path.exists(chunk_name):
                chunk_paths.append(chunk_name)
            
            start += chunk_duration_seconds; i += 1
        return chunk_paths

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

    def generate_transcript(audio_path, output_path):
        # 1. Check if Audio File Exists before splitting
        if not os.path.exists(audio_path):
            st.error(f"Audio file not found: {audio_path}. Extraction may have failed.")
            return

        chunks = split_audio_into_chunks(audio_path)
        
        if not chunks:
            st.error("No audio chunks could be created.")
            return

        headers = {"Authorization": f"Bearer {MISTRAL_TRANSCRIBE_API_KEY}"}
        data = {"model": "voxtral-mini-latest", "timestamp_granularities": ["segment"], "response_format": "verbose_json"}
        full_text = ""
        
        total_chunks = len(chunks)
        progress_bar = st.progress(0, text=f"Transcribing... (0/{total_chunks})")
        
        offset = 0
        for i, chunk in enumerate(chunks):
            # Double check existence
            if not os.path.exists(chunk): continue

            with open(chunk, "rb") as f:
                files = {"file": (os.path.basename(chunk), f, "audio/mpeg")}
                try:
                    resp = requests.post(MISTRAL_TRANSCRIBE_URL, headers=headers, files=files, data=data, timeout=300)
                    if resp.status_code == 200:
                        segments = resp.json().get("segments", [])
                        full_text += mistral_json_to_clean_text(segments, offset)
                        offset += get_media_duration(chunk)
                except Exception as e:
                    st.error(f"Transcript Error on chunk {i}: {e}")
            
            progress_bar.progress((i + 1) / total_chunks, text=f"Transcribing... ({i+1}/{total_chunks})")
            if chunk != audio_path: 
                try: os.remove(chunk)
                except: pass
            
        progress_bar.empty()
        with open(output_path, "w", encoding="utf-8") as out: out.write(full_text)

    def process_large_transcript_with_overlap(transcript, prompt):
        chunk_size = 12000; overlap = 1000; start = 0; extracted = []
        while start < len(transcript):
            end = min(start + chunk_size, len(transcript))
            segment = transcript[start:end]
            try:
                headers = {"Authorization": f"Bearer {MISTRAL_API_KEY}", "Content-Type": "application/json"}
                payload = {"model": MODEL_NAME, "messages": [{"role": "user", "content": prompt + "\n\n" + segment}], "response_format": {"type": "json_object"}}
                resp = requests.post(MISTRAL_CHAT_URL, headers=headers, json=payload, timeout=120)
                data = json.loads(resp.json()['choices'][0]['message']['content'])
                if isinstance(data, list): extracted.extend(data)
                elif isinstance(data, dict): extracted.append(data)
            except: pass
            start += (chunk_size - overlap)
        return extracted

    def deduplicate_qna(qna_list):
        if not qna_list: return []
        df = pd.DataFrame(qna_list)
        if 'question_text' in df.columns: df.drop_duplicates(subset=['question_text'], keep='first', inplace=True)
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
            try:
                headers = {"Authorization": f"Bearer {MISTRAL_API_KEY}", "Content-Type": "application/json"}
                payload = {
                    "model": MODEL_NAME,
                    "messages": [{"role": "user", "content": prompt + "\n\n" + content}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1
                }
                resp = requests.post(MISTRAL_CHAT_URL, headers=headers, json=payload, timeout=120)
                data = json.loads(resp.json()['choices'][0]['message']['content'])
                if isinstance(data, list): classified.extend(data)
                elif isinstance(data, dict): classified.append(data)
            except Exception:
                pass
        return merge_classification(qna_list, classified)

    # ==============================================================================
    #  MAIN UI
    # ==============================================================================
    tab1 = st.container()

    # --- TAB 1: LOCAL UPLOAD (SINGLE FILE + METADATA TABLE) ---
    with tab1:
        st.write("### Local File Processor")
        
        ALL_COLS = ['user_id', 'fullName', 'MobileNumber', 'interview_round', 'drive_file_id', 'job_id', 'company_name', 'clip_start_time', 'clip_end_time']
        
        # 1. Metadata Paste
        meta_paste = st.text_area("Paste Metadata Row (Tab-Separated):", height=100, 
            placeholder="user_id | Name | Mobile | Round | Link | Job | Company | Start | End")
        
        # 2. Parse & Preview
        local_df = pd.DataFrame()
        if meta_paste:
            try:
                local_df = pd.read_csv(StringIO(meta_paste), sep='\t', header=None)
                num_cols = len(local_df.columns)
                
                # NxtWave Flexible Columns (7, 8, 9)
                if num_cols == 9: local_df.columns = ALL_COLS
                elif num_cols == 8: 
                    local_df.columns = ALL_COLS[:8]
                    local_df['clip_end_time'] = None
                elif num_cols == 7: 
                    local_df.columns = ALL_COLS[:7]
                    local_df['clip_start_time'] = 0
                    local_df['clip_end_time'] = None
                else: st.warning(f"Metadata has {num_cols} columns. Expected 7-9.")
                
                if not local_df.empty:
                    st.write("### Metadata Preview")
                    st.dataframe(local_df, use_container_width=True)
            except Exception as e: st.error(f"Error: {e}")

        # 3. File Upload
        uploaded_file = st.file_uploader("Upload Video (Single)", type=["mp4", "mov", "avi", "mkv", "webm"])

        # 4. Process
        if st.button("Start Local Processing"):
            if not check_ffmpeg_installed():
                st.error("FFmpeg is not installed.")
            elif uploaded_file and not local_df.empty:
                row = local_df.iloc[0]
                user_id = str(row.get('user_id', 'N/A'))
                full_name = str(row.get('fullName', 'N/A'))
                mobile = str(row.get('MobileNumber', 'N/A'))
                round_no = str(row.get('interview_round', 'N/A'))
                job_id = str(row.get('job_id', 'N/A'))
                company = str(row.get('company_name', 'N/A'))
                
                path = os.path.join(DOWNLOAD_DIR, uploaded_file.name)
                
                with st.spinner("💾 Saving uploaded file..."):
                    with open(path, "wb") as out:
                        out.write(uploaded_file.getbuffer())
                
                base_name = f"{user_id}_{int(time.time())}"
                audio_path = f"DownloadedVideos/{base_name}.mp3"
                trans_path = f"GeneratedTranscripts/{base_name}.txt"

                if not os.path.exists(audio_path):
                    with st.spinner("🎧 Extracting Audio (FFmpeg)..."):
                        extract_audio(path, audio_path)
                
                if not os.path.exists(trans_path):
                    with st.spinner("🗣️ Generating Transcript..."):
                        generate_transcript(audio_path, trans_path)
                
                if os.path.exists(trans_path):
                    with open(trans_path, 'r', encoding='utf-8') as f: text = f.read()
                    
                    gist = "N/A"
                    with st.spinner("🔗 Creating Gist Link..."):
                        gist = create_gist(f"trans_{base_name}.txt", text)
                        st.write(f"**Transcript Gist:** [Link]({gist})")
                    
                    with st.spinner("🤖 Analyzing Q&A with Mistral..."):
                        raw_qna = process_large_transcript_with_overlap(text, QNA_PROMPT)
                        data = deduplicate_qna(raw_qna)
                        data = classify_qna_list(data, CLASSIFY_PROMPT)
                    
                    if data:
                        df = pd.DataFrame(data)
                        rename_map = {
                            "question_text": "question_text", "answer_text": "answer_text",
                            "question_type": "question_type", "question_concept": "tech_stacks",
                            "difficulty": "difficulty"
                        }
                        df.rename(columns=rename_map, inplace=True)
                        
                        df['user_id'] = user_id
                        df['full_name'] = full_name
                        df['mobile_number'] = mobile
                        df['job_id'] = job_id
                        df['company_name'] = company
                        df['interview_round'] = round_no
                        df['clip_start_time'] = "0"
                        df['clip_end_time'] = str(get_media_duration(path))
                        df['video_link'] = "Local Upload"
                        df['transcript_link'] = gist
                        df['drive_file_id'] = "Local"
                        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        current_date = datetime.now().strftime("%Y-%m-%d")
                        df['question_creation_datetime'] = current_time
                        df['interview_date'] = current_date
                        df['source_type'] = "Video uploader"
                        df['product'] = st.session_state.get("product", "N/A")
                        df['question_uid'] = [uuid.uuid4().hex for _ in range(len(df))]
                        
                        for col, default in {
                            "relevancy_score": "N/A",
                            "topic": "N/A",
                            "sub_topic": "N/A",
                            "curriculum_coverage": "N/A"
                        }.items():
                            if col not in df.columns:
                                df[col] = default

                        st.subheader("📝 Extracted Q&A")
                        st.dataframe(df, use_container_width=True)
                        
                        with st.spinner("☁️ Saving to Google Sheet..."):
                            saved = write_to_sheet(df)
                            if not saved:
                                st.warning("Save failed. Please verify Sheets permissions/secrets and retry.")
                        
                        st.success("✅ Processing Complete!")
                    else:
                        st.warning("No Q&A extracted from transcript.")
                else:
                    st.error("Transcript generation failed.")
            else:
                st.error("Please paste metadata row AND upload a file.")

