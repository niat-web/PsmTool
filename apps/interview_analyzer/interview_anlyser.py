import streamlit as st
from . import nxtwave_analyzer

def app():
    # Direct everything to the main NxtWave analyzer logic
    # regardless of the product selected (NIAT, Intensive, etc.)
    nxtwave_analyzer.app()