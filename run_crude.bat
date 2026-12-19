@echo off
REM फक्त Crude Oil सुरू करतो (रात्री घरी आल्यावर)
start "CRUDEOIL" /D "%~dp0CRUDEOIL" cmd /k python oi_monitor.py
