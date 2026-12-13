@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
cd /d "%~dp0" || goto failed

where uv.exe >nul 2>nul || (
    echo Install uv from https://docs.astral.sh/uv/getting-started/installation/ and retry.
    goto failed
)

reg query "HKLM\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64" /v Installed /reg:64 2>nul | findstr /r /i /c:"Installed .*REG_DWORD .*0x1$" >nul
if errorlevel 1 (
    echo Install Microsoft Visual C++ Redistributable x64 and retry.
    echo https://aka.ms/vc14/vc_redist.x64.exe
    goto failed
)

uv run --locked --no-dev --inexact python -m backend.launch backup || goto failed
uv run --locked --no-dev --inexact alembic upgrade head || goto failed
uv run --locked --no-dev --inexact python -m backend.launch serve || goto failed
exit /b 0

:failed
echo Studio could not start. See the message above.
pause
exit /b 1
