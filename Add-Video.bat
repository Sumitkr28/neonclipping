@echo off
set /p URL=Paste the video link: 
"%~dp0.venv\Scripts\python.exe" "%~dp0autopost.py" add "%URL%"
pause
