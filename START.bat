@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    py -3.11 -m venv .venv || goto error
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto error
if not exist "wersje\v0.1.0" (
    ".venv\Scripts\python.exe" archiwizuj.py v0.1.0 || goto error
)
".venv\Scripts\python.exe" app.py || goto error
exit /b 0
:error
echo Blad uruchomienia. Sprawdz komunikaty powyzej.
pause
exit /b 1
