@echo off
cd /d "%~dp0"
if not exist .venv (python -m venv .venv)
call .venv\Scripts\activate
pip install -q -r requirements.txt
python -m playwright install chromium
echo فتح المتصفح على: http://localhost:8080   (كلمة المرور: admin123)
python app.py
pause
