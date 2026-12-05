@echo off
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    echo Python environment is missing. Run in this folder:
    echo   python -m venv .venv
    echo   .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0mic_server.py"
