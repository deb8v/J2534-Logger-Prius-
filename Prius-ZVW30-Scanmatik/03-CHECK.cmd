@echo off
cd /d "%~dp0"
py can_live_t16.py --csv "Prius-ZVW30-Scanmatik-T14.csv" --schedule "schedule.csv" --check
pause
