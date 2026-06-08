param(
    [string]$BatPath,
    [string]$ProjectRoot,
    [string]$CodexExe = "C:\Program Files\WindowsApps\OpenAI.Codex_26.506.3741.0_x64__2p2nqsd0c76g0\app\Codex.exe",
    [string]$Proxy = "http://127.0.0.1:10809",
    [string]$NoProxy = "localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,10.144.0.0/16"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$repoRoot = Split-Path -Parent $PSScriptRoot
if (-not $BatPath) {
    $BatPath = Join-Path $repoRoot "Start-Codex-With-Nas-Sync.bat"
}
if (-not $ProjectRoot) {
    $ProjectRoot = Split-Path -Parent $repoRoot
}
$syncScript = Join-Path $PSScriptRoot "Start-Codex-With-Nas-Sync.ps1"
if (-not (Test-Path -LiteralPath $syncScript)) {
    throw "Launcher script not found: $syncScript"
}

$batParent = Split-Path -Parent $BatPath
if ($batParent -and -not (Test-Path -LiteralPath $batParent)) {
    New-Item -ItemType Directory -Path $batParent -Force | Out-Null
}

$backup = $null
if (Test-Path -LiteralPath $BatPath) {
    $backup = "$BatPath.$(Get-Date -Format 'yyyyMMdd-HHmmss').bak"
    Copy-Item -LiteralPath $BatPath -Destination $backup -Force
}

$lines = @(
    "@echo off",
    "chcp 65001 >nul",
    "setlocal",
    "",
    "set ""SYNC_SCRIPT=$syncScript""",
    "set ""CODEX_EXE=$CodexExe""",
    "set ""PROJECT_ROOT=$ProjectRoot""",
    "set ""PROXY=$Proxy""",
    "set ""NO_PROXY=$NoProxy""",
    "",
    "if not exist ""%SYNC_SCRIPT%"" (",
    "  echo Codex NAS sync launcher script not found:",
    "  echo %SYNC_SCRIPT%",
    "  pause",
    "  exit /b 1",
    ")",
    "",
    "powershell.exe -NoProfile -ExecutionPolicy Bypass -File ""%SYNC_SCRIPT%"" -CodexExe ""%CODEX_EXE%"" -ProjectRoot ""%PROJECT_ROOT%"" -Proxy ""%PROXY%"" -NoProxy ""%NO_PROXY%""",
    "set ""EXITCODE=%ERRORLEVEL%""",
    "",
    "if not ""%EXITCODE%""==""0"" (",
    "  echo.",
    "  echo Codex NAS sync launcher failed with exit code %EXITCODE%.",
    "  echo Check logs under $repoRoot\logs.",
    "  pause",
    "  exit /b %EXITCODE%",
    ")",
    "",
    "endlocal",
    "exit /b 0"
)

$content = ($lines -join "`r`n") + "`r`n"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($BatPath, $content, $utf8NoBom)

[ordered]@{
    bat_path = $BatPath
    backup = $backup
    sync_script = $syncScript
    project_root = $ProjectRoot
} | ConvertTo-Json -Depth 5
