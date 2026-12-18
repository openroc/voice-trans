@echo off
REM vt 小工具快捷入口: 双击开图形界面
REM   vt.cmd            = 打开图形界面(无黑窗口)
REM   vt.cmd doctor     = 跑预检
REM   vt.cmd run        = 按配置跑实时链路
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if "%~1"=="" goto gui
".venv\Scripts\python.exe" -m vt %*
goto end
:gui
REM 用 start 让 pythonw 脱离本窗口, 窗口关了命令行也一起没
start "" ".venv\Scripts\pythonw.exe" -m vt gui
exit /b
:end
