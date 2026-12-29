@echo off
rem Drag image folders from the USB onto this file (or its shortcut). See usb_import.py.
rem Keep this file ASCII only: cmd misreads Japanese lines in a UTF-8 .bat.
chcp 65001 >nul
setlocal
set "PYTHONIOENCODING=utf-8"
"%~dp0..\..\.venv\Scripts\python.exe" "%~dp0usb_import.py" %*
echo.
pause
