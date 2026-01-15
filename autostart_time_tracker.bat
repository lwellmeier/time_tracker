@echo off 

REM ================================================================
REM ** Autostart Streamlit App " Zeiterfassung " **
REM ================================================================

cd time_tracker/
pip install -r requirements.txt
streamlit run app.py