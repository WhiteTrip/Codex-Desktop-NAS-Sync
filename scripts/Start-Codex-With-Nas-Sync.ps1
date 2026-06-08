param(
    [string]$CodexExe = "C:\Program Files\WindowsApps\OpenAI.Codex_26.506.3741.0_x64__2p2nqsd0c76g0\app\Codex.exe",
    [string]$CodexHome = (Join-Path $env:USERPROFILE ".codex"),
    [string]$ProjectRoot,
    [string]$ArchiveHubRoot,
    [string]$BackupRoot,
    [string]$Proxy = "http://127.0.0.1:10809",
    [string]$NoProxy = "localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,10.144.0.0/16",
    [string]$MachineKey,
    [switch]$SkipStartupImport,
    [switch]$SkipShutdownExport,
    [switch]$IncludeMissingRoots,
    [switch]$DryRun,
    [switch]$NoLaunch,
    [switch]$KeepExistingCodex
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"

$repoRoot = Split-Path -Parent $PSScriptRoot
if (-not $ProjectRoot) {
    $ProjectRoot = Split-Path -Parent $repoRoot
}
if (-not $ArchiveHubRoot) {
    $ArchiveHubRoot = Join-Path $repoRoot "payload\machine-archives"
}
if (-not $BackupRoot) {
    $BackupRoot = Join-Path $repoRoot "backups\machine-import"
}
if (-not $MachineKey) {
    $rawMachineKey = "$($env:COMPUTERNAME)-$($env:USERNAME)"
    $MachineKey = $rawMachineKey -replace '[^A-Za-z0-9_.-]', '-'
}

$logRoot = Join-Path $repoRoot "logs"
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$logPath = Join-Path $logRoot ("codex-nas-launcher-{0}-{1}.log" -f $MachineKey, (Get-Date -Format "yyyyMMdd-HHmmss"))

function Write-Log {
    param([string]$Message)
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Write-Host $line
    Add-LogLine -Line $line
}

function Add-LogLine {
    param([string]$Line)
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Line + [Environment]::NewLine)
    $stream = [System.IO.File]::Open(
        $logPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::ReadWrite
    )
    try {
        $stream.Seek(0, [System.IO.SeekOrigin]::End) | Out-Null
        $stream.Write($bytes, 0, $bytes.Length)
    } finally {
        $stream.Dispose()
    }
}

function Resolve-PythonExe {
    if ($env:PYTHON -and (Test-Path -LiteralPath $env:PYTHON)) {
        return $env:PYTHON
    }
    $bundled = Join-Path $env:USERPROFILE ".cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
    if (Test-Path -LiteralPath $bundled) {
        return $bundled
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "Python was not found. Run this from Codex Desktop or install Python, then try again."
}

function Invoke-Core {
    param([string[]]$Arguments)
    $python = Resolve-PythonExe
    $core = Join-Path $PSScriptRoot "codex_two_layer.py"
    $fullArgs = @($core) + $Arguments
    Write-Log ("python {0}" -f ($fullArgs -join " "))
    $output = & $python @fullArgs 2>&1
    $exitCode = $LASTEXITCODE
    foreach ($line in $output) {
        $text = [string]$line
        Write-Host $text
        Add-LogLine -Line $text
    }
    if ($exitCode -ne 0) {
        throw "codex_two_layer.py failed with exit code $exitCode"
    }
}

function Get-CodexProcess {
    Get-Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessName -match "^(Codex|codex)$"
    }
}

function Resolve-CodexExe {
    if ($CodexExe -and (Test-Path -LiteralPath $CodexExe)) {
        return $CodexExe
    }

    $windowsApps = Join-Path $env:ProgramFiles "WindowsApps"
    $candidates = @(Get-ChildItem -LiteralPath $windowsApps -Directory -Filter "OpenAI.Codex_*" -ErrorAction SilentlyContinue |
        ForEach-Object { Join-Path $_.FullName "app\Codex.exe" } |
        Where-Object { Test-Path -LiteralPath $_ } |
        Sort-Object -Descending)
    if ($candidates) {
        return $candidates[0]
    }

    throw "Codex executable not found. Tried: $CodexExe"
}

function Stop-CodexIfRunning {
    $processes = @(Get-CodexProcess)
    if (-not $processes) {
        return
    }
    Write-Log ("Stopping existing Codex processes: {0}" -f (($processes | ForEach-Object { $_.Id }) -join ","))
    $processes | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}

function Get-MachineMetadataPath {
    param([string]$ArchiveRoot)
    Join-Path $ArchiveRoot "machine-sync.json"
}

function Read-MachineMetadata {
    param([string]$ArchiveRoot)
    $metadataPath = Get-MachineMetadataPath -ArchiveRoot $ArchiveRoot
    if (-not (Test-Path -LiteralPath $metadataPath)) {
        return $null
    }
    try {
        return Get-Content -LiteralPath $metadataPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        Write-Log ("Skipping unreadable metadata: {0} | {1}" -f $metadataPath, $_.Exception.Message)
        return $null
    }
}

function Invoke-StartupImport {
    New-Item -ItemType Directory -Path $ArchiveHubRoot -Force | Out-Null
    $archives = @(Get-ChildItem -LiteralPath $ArchiveHubRoot -Directory -ErrorAction SilentlyContinue)
    $remoteArchives = @($archives | Where-Object { $_.Name -ne $MachineKey })
    if (-not $remoteArchives) {
        Write-Log "No remote machine archives found."
        return
    }

    foreach ($archive in $remoteArchives) {
        $manifest = Join-Path $archive.FullName "archive-manifest.json"
        if (-not (Test-Path -LiteralPath $manifest)) {
            Write-Log ("Skipping archive without manifest: {0}" -f $archive.FullName)
            continue
        }

        $metadata = Read-MachineMetadata -ArchiveRoot $archive.FullName
        $sourceProjectRoot = $null
        if ($metadata -and $metadata.project_root) {
            $sourceProjectRoot = [string]$metadata.project_root
        }

        Write-Log ("Importing remote archive {0} source_root={1}" -f $archive.Name, $sourceProjectRoot)
        $argsList = @(
            "import-archive",
            "--codex-home", $CodexHome,
            "--archive-root", $archive.FullName,
            "--backup-root", $BackupRoot,
            "--target-project-root", $ProjectRoot
        )
        if ($sourceProjectRoot) {
            $argsList += @("--source-project-root", $sourceProjectRoot)
        }
        if ($IncludeMissingRoots) {
            $argsList += "--include-missing-roots"
        }
        if (-not $DryRun) {
            $argsList += "--apply"
        }
        Invoke-Core -Arguments $argsList

        if ($sourceProjectRoot) {
            $sanitizeBackupRoot = Join-Path $repoRoot "backups\machine-sanitize"
            $sanitizeArgs = @(
                "sanitize-project-roots",
                "--codex-home", $CodexHome,
                "--backup-root", $sanitizeBackupRoot,
                "--source-project-root", $sourceProjectRoot,
                "--target-project-root", $ProjectRoot
            )
            if ($metadata -and $metadata.codex_home) {
                $sourceUserProfile = Split-Path -Parent ([string]$metadata.codex_home)
                if ($sourceUserProfile) {
                    $sanitizeArgs += @("--source-user-profile", $sourceUserProfile)
                }
            }
            $targetUserProfile = Split-Path -Parent $CodexHome
            if ($targetUserProfile) {
                $sanitizeArgs += @("--target-user-profile", $targetUserProfile)
            }
            if (-not $DryRun) {
                $sanitizeArgs += "--apply"
            }
            Write-Log ("Sanitizing imported project roots from {0} to {1}" -f $sourceProjectRoot, $ProjectRoot)
            Invoke-Core -Arguments $sanitizeArgs
        }
    }
}

function Invoke-ShutdownExport {
    $localArchiveRoot = Join-Path $ArchiveHubRoot $MachineKey
    New-Item -ItemType Directory -Path $localArchiveRoot -Force | Out-Null
    Write-Log ("Exporting local archive to {0}" -f $localArchiveRoot)

    $argsList = @(
        "archive",
        "--codex-home", $CodexHome,
        "--archive-root", $localArchiveRoot
    )
    if ($DryRun) {
        $argsList += "--dry-run"
    }
    Invoke-Core -Arguments $argsList

    if (-not $DryRun) {
        $metadata = [ordered]@{
            schema = "codex-machine-sync/v1"
            machine_key = $MachineKey
            computer_name = $env:COMPUTERNAME
            user_name = $env:USERNAME
            codex_home = $CodexHome
            project_root = $ProjectRoot
            archive_root = $localArchiveRoot
            exported_at = (Get-Date).ToUniversalTime().ToString("o")
        }
        $metadataPath = Get-MachineMetadataPath -ArchiveRoot $localArchiveRoot
        $metadata | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $metadataPath -Encoding UTF8
        Write-Log ("Wrote metadata {0}" -f $metadataPath)
    }
}

function Start-CodexAndWait {
    $resolvedCodexExe = Resolve-CodexExe

    $env:HTTP_PROXY = $Proxy
    $env:HTTPS_PROXY = $Proxy
    $env:ALL_PROXY = $Proxy
    $env:NO_PROXY = $NoProxy

    Write-Log ("Starting Codex: {0}" -f $resolvedCodexExe)
    Start-Process -FilePath $resolvedCodexExe | Out-Null
    Start-Sleep -Seconds 3

    while ($true) {
        $processes = @(Get-CodexProcess)
        if (-not $processes) {
            break
        }
        Write-Log ("Waiting for Codex to close. PIDs: {0}" -f (($processes | ForEach-Object { $_.Id }) -join ","))
        try {
            Wait-Process -Id $processes[0].Id -ErrorAction SilentlyContinue
        } catch {
        }
        Start-Sleep -Seconds 2
    }
    Write-Log "Codex is closed."
}

Write-Log "Codex NAS sync launcher started."
Write-Log ("MachineKey={0}" -f $MachineKey)
Write-Log ("RepoRoot={0}" -f $repoRoot)
Write-Log ("ProjectRoot={0}" -f $ProjectRoot)
Write-Log ("ArchiveHubRoot={0}" -f $ArchiveHubRoot)
Write-Log ("CodexHome={0}" -f $CodexHome)
Write-Log ("Log={0}" -f $logPath)

try {
    if (-not $KeepExistingCodex) {
        Stop-CodexIfRunning
    } else {
        Write-Log "KeepExistingCodex specified; existing Codex processes were not stopped."
    }
    if (-not $SkipStartupImport) {
        Invoke-StartupImport
    } else {
        Write-Log "Startup import skipped."
    }

    if (-not $NoLaunch) {
        Start-CodexAndWait
    } else {
        Write-Log "NoLaunch specified; Codex was not started."
    }

    if (-not $SkipShutdownExport) {
        if (-not $KeepExistingCodex) {
            Stop-CodexIfRunning
        } else {
            Write-Log "KeepExistingCodex specified; Codex processes were not stopped before export."
        }
        Invoke-ShutdownExport
    } else {
        Write-Log "Shutdown export skipped."
    }
    Write-Log "Codex NAS sync launcher finished."
} catch {
    Write-Log ("ERROR: {0}" -f $_.Exception.Message)
    throw
}
