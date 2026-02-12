import streamlit as st

# 1. GLOBAL CONFIGURATION (Must be first)
st.set_page_config(
    page_title="Integrated Analyst Tool",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Import Apps
# Note: interview_analyzer is now a package (folder)
from apps import interview_analyzer, drilldown, assessments, assignments

PRODUCT_OPTIONS = [
    "Intensive",
    "Academy",
    "External",
    "Academy Edge",
    "Nxtwave Edge",
    "NIAT",
    "Intensive Offline",
    "Experienced Hiring",
]

# 2. SIDEBAR NAVIGATION
with st.sidebar:
    st.title("Navigation")

    # Product selector (top)
    st.selectbox("Product", PRODUCT_OPTIONS, key="product")
    st.write("---")

    # Button-style navigation
    if "page" not in st.session_state:
        st.session_state.page = "Interview analyser"

    if st.button("Interview analyser", use_container_width=True):
        st.session_state.page = "Interview analyser"
    if st.button("Drilldown", use_container_width=True):
        st.session_state.page = "Drilldown"
    if st.button("Assessments", use_container_width=True):
        st.session_state.page = "Assessments"
    if st.button("Assignments", use_container_width=True):
        st.session_state.page = "Assignments"

    st.caption("Integrated Pipeline v2.0")

# 3. PAGE LOGIC
selected_page = st.session_state.page

if selected_page == "Interview analyser":
    # This runs the __init__.py inside the apps/interview_analyzer folder
    interview_analyzer.app()

elif selected_page == "Drilldown":
    drilldown.app()

elif selected_page == "Assessments":
    assessments.app()

elif selected_page == "Assignments":
    assignments.app()
