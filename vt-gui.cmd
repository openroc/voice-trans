@echo off
REM vt-gui.cmd: open the vt GUI (no console window).
REM ASCII only: cmd.exe decodes .bat with the OEM codepage,
REM so non-ASCII comments here break parsing.
REM   vt-gui.cmd            -> open the GUI
REM   vt-gui.cmd doctor     -> run preflight checks in this console
REM   vt-gui.cmd run        -> run the live pipeline with the saved config
REM   vt-gui.cmd file x.wav -> run file mode with the saved config
REM For plain command-line use, see vt-cli.ps1 (PowerShell).
cd /d "%~dp0"
REM Do NOT force PYTHONIOENCODING here: Python 3.6+ already writes to the
REM Windows console via Unicode (PEP 528). Forcing utf-8 makes the bytes
REM unreadable when cmd pipes them (the console decodes them as cp936).
if "%~1"=="" goto gui
".venv\Scripts\python.exe" -m vt %*
goto end
:gui
REM Do NOT use "start .venv\Scripts\pythonw.exe" here: that pythonw.exe is a
REM console-subsystem redirector (uv), so "start" gives it a console and a
REM black window stays on screen for as long as the GUI runs.
REM vt.launcher spawns the GUI with CREATE_NO_WINDOW instead.
".venv\Scripts\python.exe" -m vt.launcher
goto end
:end
REM Keep the exit code: without this, "vt-gui.cmd doctor" always reports
REM success even when the preflight failed (cmd returns 0 for a batch that
REM just falls off the end).
exit /b %ERRORLEVEL%
