@echo off
REM vt launcher (ASCII only: cmd.exe decodes .bat with the OEM codepage,
REM so non-ASCII comments here break parsing).
REM   vt.cmd            -> open the GUI (no console window)
REM   vt.cmd doctor     -> run preflight checks
REM   vt.cmd run        -> run the live pipeline with the saved config
REM   vt.cmd file x.wav -> run file mode with the saved config
cd /d "%~dp0"
REM Do NOT force PYTHONIOENCODING here: Python 3.6+ already writes to the
REM Windows console via Unicode (PEP 528). Forcing utf-8 makes the bytes
REM unreadable when cmd pipes them (the console decodes them as cp936).
if "%~1"=="" goto gui
".venv\Scripts\python.exe" -m vt %*
goto end
:gui
REM "start" detaches it; >nul 2>&1 is required, otherwise pythonw keeps the
REM caller's stdout handle open and the caller waits forever for EOF.
start "" ".venv\Scripts\pythonw.exe" -m vt gui >nul 2>&1
exit /b
:end
