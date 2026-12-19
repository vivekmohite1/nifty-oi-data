@echo off
REM तिन्ही instruments एकत्र सुरू करतो (प्रत्येक वेगळ्या खिडकीत, 40 सेकंदांच्या अंतराने)
start "NIFTY" /D "%~dp0NIFTY" cmd /k python oi_monitor.py
timeout /t 40 /nobreak >nul
start "BANKNIFTY" /D "%~dp0BANKNIFTY" cmd /k python oi_monitor.py
timeout /t 40 /nobreak >nul
start "CRUDEOIL" /D "%~dp0CRUDEOIL" cmd /k python oi_monitor.py
