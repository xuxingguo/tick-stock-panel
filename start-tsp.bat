@echo off
chcp 65001 >nul
setlocal

REM ============================================================
REM  Tick Stock Panel - one click launcher
REM  Backend : uvicorn 127.0.0.1:3018  (python from backend\.venv)
REM  Frontend: vite    127.0.0.1:3011  (pnpm, proxies /api to 3018)
REM  Sources : 3021 tencent quote/kline, 3022 sina financial,
REM            3023 sina sector (concept/industry boards),
REM            3024 eastmoney dragon-tiger (review page)
REM ============================================================

set "ROOT=D:\Githubresource\tick-stock-panel"
set "NODE_DIR=C:\Users\xuxg\.workbuddy\binaries\node\versions\22.23.4-6"
set "BACKEND_PORT=3018"
set "FRONTEND_PORT=3011"
set "SOURCE_PORT=3021"
set "SINA_PORT=3022"
set "SECTOR_PORT=3023"
set "LHB_PORT=3024"

REM node / pnpm are not in the persistent PATH, add them explicitly
set "PATH=%NODE_DIR%;%PATH%"

title Tick Stock Panel

echo ==========================================================
echo    Tick Stock Panel
echo    tencent source : http://127.0.0.1:%SOURCE_PORT%   (quote / kline)
echo    sina financial : http://127.0.0.1:%SINA_PORT%   (financial statements)
echo    sina sector    : http://127.0.0.1:%SECTOR_PORT%   (concept / industry)
echo    eastmoney lhb  : http://127.0.0.1:%LHB_PORT%   (dragon-tiger / review)
echo    backend        : http://127.0.0.1:%BACKEND_PORT%
echo    frontend       : http://127.0.0.1:%FRONTEND_PORT%
echo ==========================================================
echo.

if not exist "%ROOT%\backend\.venv\Scripts\python.exe" goto no_venv
if not exist "%ROOT%\frontend\node_modules" goto no_modules

REM 1) Tencent quote adapter (daily kline / realtime / depth5 / minute / adj_factor)
netstat -ano | findstr ":%SOURCE_PORT%" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 goto start_source
echo [1/7] tencent datasource already on %SOURCE_PORT%, skip
goto check_sina

:start_source
echo [1/7] starting tencent datasource ...
start "TSP-DataSource" cmd /k "cd /d %ROOT% && backend\.venv\Scripts\python.exe tools\qq-source\qq_source.py"
timeout /t 2 >nul

:check_sina
netstat -ano | findstr ":%SINA_PORT%" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 goto start_sina
echo [2/7] sina financial source already on %SINA_PORT%, skip
goto check_sector

:start_sina
echo [2/7] starting sina financial source ...
start "TSP-SinaSource" cmd /k "cd /d %ROOT% && backend\.venv\Scripts\python.exe tools\sina-source\sina_source.py"
timeout /t 2 >nul

:check_sector
netstat -ano | findstr ":%SECTOR_PORT%" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 goto start_sector
echo [3/7] sina sector source already on %SECTOR_PORT%, skip
goto check_lhb

:start_sector
echo [3/7] starting sina sector source ...
start "TSP-SectorSource" cmd /k "cd /d %ROOT% && backend\.venv\Scripts\python.exe tools\sina-source\sector_source.py"
timeout /t 2 >nul

:check_lhb
netstat -ano | findstr ":%LHB_PORT%" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 goto start_lhb
echo [4/7] eastmoney dragon-tiger already on %LHB_PORT%, skip
goto check_backend

:start_lhb
echo [4/7] starting eastmoney dragon-tiger source ...
start "TSP-LhbSource" cmd /k "cd /d %ROOT% && backend\.venv\Scripts\python.exe tools\em-source\lhb_source.py"
timeout /t 2 >nul

:check_backend
netstat -ano | findstr ":%BACKEND_PORT%" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 goto start_backend
echo [5/7] backend already listening on %BACKEND_PORT%, skip
goto check_frontend

:start_backend
echo [5/7] starting backend ...
start "TSP-Backend" cmd /k "cd /d %ROOT%\backend && .venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port %BACKEND_PORT%"

:check_frontend
netstat -ano | findstr ":%FRONTEND_PORT%" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 goto start_frontend
echo [6/7] frontend already listening on %FRONTEND_PORT%, skip
goto wait_backend

:start_frontend
echo [6/7] starting frontend ...
start "TSP-Frontend" cmd /k "cd /d %ROOT%\frontend && set BACKEND_PORT=%BACKEND_PORT%&& pnpm dev --host 127.0.0.1 --port %FRONTEND_PORT%"

:wait_backend
echo [7/7] waiting for services ...
set /a tries=0
:probe_backend
set /a tries+=1
curl -s -o nul --max-time 2 http://127.0.0.1:%BACKEND_PORT%/health
if not errorlevel 1 goto backend_ready
if %tries% lss 45 goto retry_backend
echo   WARN: backend not ready after 45s - check the TSP-Backend window
goto wait_frontend
:retry_backend
timeout /t 1 >nul
goto probe_backend
:backend_ready
echo   backend ready

:wait_frontend
set /a tries=0
:probe_frontend
set /a tries+=1
curl -s -o nul --max-time 2 http://127.0.0.1:%FRONTEND_PORT%/
if not errorlevel 1 goto frontend_ready
if %tries% lss 25 goto retry_frontend
echo   WARN: frontend not ready after 25s - check the TSP-Frontend window
goto open_browser
:retry_frontend
timeout /t 1 >nul
goto probe_frontend
:frontend_ready
echo   frontend ready

:open_browser
start "" http://127.0.0.1:%FRONTEND_PORT%
echo.
echo ==========================================================
echo   OK. Close the TSP-* windows to stop, or run stop-tsp.bat
echo ==========================================================
timeout /t 4 >nul
endlocal
exit /b 0

:no_venv
echo [ERROR] backend\.venv not found.
echo         Run:  cd /d "%ROOT%\backend"  ^&^&  uv sync --frozen
pause
exit /b 1

:no_modules
echo [ERROR] frontend\node_modules not found.
echo         Run:  cd /d "%ROOT%\frontend"  ^&^&  pnpm install
pause
exit /b 1
