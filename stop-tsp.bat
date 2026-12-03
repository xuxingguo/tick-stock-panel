@echo off
chcp 65001 >nul
setlocal

set "BACKEND_PORT=3018"
set "FRONTEND_PORT=3011"
set "SOURCE_PORT=3021"
set "SINA_PORT=3022"
set "SECTOR_PORT=3023"
set "LHB_PORT=3024"

echo stopping Tick Stock Panel ...

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%SOURCE_PORT%" ^| findstr "LISTENING"') do (
    echo   kill tencent datasource pid %%p
    taskkill /F /T /PID %%p >nul 2>&1
)

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%SINA_PORT%" ^| findstr "LISTENING"') do (
    echo   kill sina financial src pid %%p
    taskkill /F /T /PID %%p >nul 2>&1
)

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%SECTOR_PORT%" ^| findstr "LISTENING"') do (
    echo   kill sina sector src pid %%p
    taskkill /F /T /PID %%p >nul 2>&1
)

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%LHB_PORT%" ^| findstr "LISTENING"') do (
    echo   kill eastmoney lhb src pid %%p
    taskkill /F /T /PID %%p >nul 2>&1
)

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%BACKEND_PORT%" ^| findstr "LISTENING"') do (
    echo   kill backend  pid %%p
    taskkill /F /T /PID %%p >nul 2>&1
)

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%FRONTEND_PORT%" ^| findstr "LISTENING"') do (
    echo   kill frontend pid %%p
    taskkill /F /T /PID %%p >nul 2>&1
)

echo done.
timeout /t 2 >nul
endlocal
exit /b 0
