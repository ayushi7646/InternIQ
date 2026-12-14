@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title InternIQ launcher

echo ============================================================
echo  InternIQ launcher
echo ============================================================
echo.

REM ---------- 1. Gemini API key ----------
findstr /r /c:"^GEMINI_API_KEY=..*" .env >nul 2>&1
if errorlevel 1 (
  echo [1/5] Your Gemini API key is missing.
  echo       1. Get a free key at https://aistudio.google.com/apikey
  echo       2. In the Notepad window that opens, paste it right after GEMINI_API_KEY=
  echo       3. Save with Ctrl+S and close Notepad.
  echo.
  start /wait notepad .env
  findstr /r /c:"^GEMINI_API_KEY=..*" .env >nul 2>&1
  if errorlevel 1 (
    echo       Still no key. The app will start, but resumes stay unscreened until you add one
    echo       and run this launcher again.
    echo.
  ) else (
    echo       Key saved.
  )
) else (
  echo [1/5] Gemini API key found.
)

REM ---------- 2. Docker ----------
docker info >nul 2>&1
if not errorlevel 1 goto docker_ok
echo [2/5] Starting Docker Desktop...
if exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" (
  start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
) else if exist "%USERPROFILE%\Desktop\Docker Desktop.lnk" (
  start "" "%USERPROFILE%\Desktop\Docker Desktop.lnk"
) else (
  echo       Could not find Docker Desktop. Please start it yourself, then press a key.
  pause
)
set /a tries=0
:wait_docker
timeout /t 5 /nobreak >nul
docker info >nul 2>&1
if not errorlevel 1 goto docker_ok
set /a tries+=1
if !tries! lss 60 goto wait_docker
echo       Docker did not start within 5 minutes. Open Docker Desktop, wait until it says
echo       "Engine running", then run this launcher again.
goto fail
:docker_ok
echo [2/5] Docker is running.

REM ---------- 3. Free ports ----------
set "API_PORT=8000"
netstat -ano | findstr /r /c:":8000 .*LISTENING" >nul && set "API_PORT=8001"
set "POSTGRES_HOST_PORT=5432"
netstat -ano | findstr /r /c:":5432 .*LISTENING" >nul && set "POSTGRES_HOST_PORT=5433"
docker compose ps --status running 2>nul | findstr /c:"interniq" >nul && (
  set "API_PORT=8000"
  set "POSTGRES_HOST_PORT=5432"
  for /f "tokens=2 delims=:" %%p in ('docker compose port api 8000 2^>nul') do set "API_PORT=%%p"
  for /f "tokens=2 delims=:" %%p in ('docker compose port db 5432 2^>nul') do set "POSTGRES_HOST_PORT=%%p"
)
echo [3/5] Using API port !API_PORT!, Postgres port !POSTGRES_HOST_PORT!.

REM ---------- 4. Build and start ----------
echo [4/5] Building and starting containers (first run takes a few minutes)...
docker compose up --build -d
if errorlevel 1 goto fail

echo       Waiting for the API to answer...
set /a tries=0
:wait_api
timeout /t 3 /nobreak >nul
curl.exe -s -f http://localhost:!API_PORT!/health >nul 2>&1
if not errorlevel 1 goto api_ok
set /a tries+=1
if !tries! lss 100 goto wait_api
echo       The API did not come up. Showing its logs:
docker compose logs --tail 40 api
goto fail
:api_ok

REM ---------- 5. Demo data ----------
echo [5/5] Creating demo users and sample jobs...
docker compose exec -T api python -m scripts.seed --password "demo-password-123"
if errorlevel 1 goto fail

echo.
echo ============================================================
echo  InternIQ is running:  http://localhost:!API_PORT!/   (API docs: /docs)
echo.
echo  Sign in with:
echo    recruiter@example.com   /  demo-password-123
echo    manager@example.com     /  demo-password-123
echo    admin@example.com       /  demo-password-123
echo.
echo  Sample resumes to upload are in:  %~dp0data\resumes
echo  Watch screenings happen:  docker compose logs -f worker
echo  Stop everything: double-click stop-interniq.bat
echo ============================================================
start "" http://localhost:!API_PORT!/
echo.
pause
exit /b 0

:fail
echo.
echo Something failed. Take a screenshot of this window and send it to Claude.
pause
exit /b 1
