@echo off
cd /d "%~dp0"
py can_live_t16.py --j2534-channel "SM3 USB" --listen --dash --candump --out-prefix listen
pause
