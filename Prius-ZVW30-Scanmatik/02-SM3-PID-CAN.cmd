@echo off
cd /d "%~dp0"
py can_live_t16.py --j2534-channel "SM3 USB" --csv "Prius-ZVW30-Scanmatik-T14.csv" --schedule "schedule.csv" --dash --candump --out-prefix ride
pause
