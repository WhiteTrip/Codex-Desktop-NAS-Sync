@echo off
chcp 65001 >nul
setlocal

rem This bat is portable as long as it is placed in the codex-Windows-sync repo.
set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
for %%I in ("%REPO_ROOT%\..") do set "PROJECT_ROOT=%%~fI"

set "SYNC_SCRIPT=%REPO_ROOT%\scripts\Start-Codex-With-Nas-Sync.ps1"
set "CODEX_EXE=C:\Program Files\WindowsApps\OpenAI.Codex_26.506.3741.0_x64__2p2nqsd0c76g0\app\Codex.exe"
set "PROXY=http://127.0.0.1:10809"
set "NO_PROXY=localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,10.144.0.0/16"

if not exist "%SYNC_SCRIPT%" (
  echo Codex NAS sync launcher script not found:
  echo %SYNC_SCRIPT%
  pause
  exit /b 1
)

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SYNC_SCRIPT%" -CodexExe "%CODEX_EXE%" -ProjectRoot "%PROJECT_ROOT%" -Proxy "%PROXY%" -NoProxy "%NO_PROXY%"
set "EXITCODE=%ERRORLEVEL%"

if not "%EXITCODE%"=="0" (
  echo.
  echo Codex NAS sync launcher failed with exit code %EXITCODE%.
  echo Check logs under %REPO_ROOT%\logs.
  pause
  exit /b %EXITCODE%
)

endlocal
exit /b 0
