@echo off
setlocal
chcp 65001 >nul
where py >nul 2>nul
if errorlevel 1 goto python
py -3 -X utf8 "%~dp0axis_pack.py" --open %*
goto done
:python
python -X utf8 "%~dp0axis_pack.py" --open %*
:done
set "rc=%errorlevel%"
pause
exit /b %rc%
