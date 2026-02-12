import streamlit as st
from . import interview_anlyser
from . import video_uploader

def app():
    st.markdown("### Analyzer Modules")
    module = st.selectbox(
        "Select Module:",
        ["Interview_analyser", "Video_uploader"]
    )

    if module == "Interview_analyser":
        interview_anlyser.app()
    elif module == "Video_uploader":
        video_uploader.app()
