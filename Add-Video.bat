@echo off
set /p URL=Paste the video link:
set CAMP=
set /p CAMP=Campaign name (optional, press Enter to skip):
if not defined CAMP goto plain
"%~dp0.venv\Scripts\python.exe" "%~dp0autopost.py" add "%URL%" --campaign "%CAMP%"
goto done
:plain
"%~dp0.venv\Scripts\python.exe" "%~dp0autopost.py" add "%URL%"
:done
pause
