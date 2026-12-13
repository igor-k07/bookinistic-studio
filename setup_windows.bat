@echo off
setlocal
"%SystemRoot%\System32\chcp.com" 65001 >nul
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "$ErrorActionPreference = 'Stop'; $identity = [Security.Principal.WindowsIdentity]::GetCurrent(); $principal = [Security.Principal.WindowsPrincipal]::new($identity); if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Write-Host 'Run setup_windows.bat as Administrator.'; exit 1 }; $name = 'BookinisticStudio-LAN-8000'; if (-not (Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue)) { New-NetFirewallRule -Name $name -DisplayName 'Bookinistic Studio (private LAN, TCP 8000)' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8000 -Profile Private -RemoteAddress LocalSubnet -InterfaceType Wired,Wireless -EdgeTraversalPolicy Block | Out-Null }; Write-Host 'Firewall rule available for the private local network (TCP 8000).'"
set "setup_result=%ERRORLEVEL%"
pause
exit /b %setup_result%
