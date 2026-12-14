@echo off
cd /d "%~dp0"
title Stop InternIQ
echo Stopping InternIQ (your data is kept; add -v to "docker compose down" to wipe it)...
docker compose down
echo Done.
pause
