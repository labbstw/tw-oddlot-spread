@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
..\.venv\Scripts\python.exe dbtool.py pull
..\.venv\Scripts\python.exe dbtool.py status
pause
