@echo off
rem =====================================================================
rem  DataAdmin-AutoPipeline launcher  (ASCII only)
rem
rem  Started by the scheduled task through tools\run_hidden.py, which runs
rem  under pythonw.exe (no console) and launches this batch with
rem  CREATE_NO_WINDOW. Result: nothing flashes on the desktop.
rem
rem  Before 2026-11-17 the task ran the venv python.exe directly under an
rem  Interactive logon, so a console window sat on screen for the whole
rem  ETL run (twice a day, 09:00 and 14:10).
rem
rem  stdout+stderr were previously discarded entirely (no redirection in
rem  the task action). This wrapper appends them to logs\auto_pipeline.log
rem  so a failed ETL can be diagnosed afterwards.
rem =====================================================================

setlocal
cd /d "%~dp0.."

set "PY=C:\Users\dell\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
set "LOGDIR=%~dp0..\logs"
set "LOG=%LOGDIR%\auto_pipeline.log"

if not exist "%LOGDIR%" mkdir "%LOGDIR%"

echo ===== %DATE% %TIME% ===== >> "%LOG%"
"%PY%" "backend\etl\auto_pipeline.py" --skip-mail >> "%LOG%" 2>&1
exit /b %errorlevel%
