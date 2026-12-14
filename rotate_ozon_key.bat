@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
cd /d "%~dp0" || exit /b 1
where uv.exe >nul 2>nul || (
    echo Install uv from https://docs.astral.sh/uv/getting-started/installation/ and retry.
    pause
    exit /b 1
)
uv run --locked --no-dev --inexact python -m backend.rotate_ozon_key %*
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
