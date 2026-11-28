# Launch Alan's whisper-flow STT sidecar on loopback port 8181.
# Mirrors scripts\tts-serve.ps1: runs under the dedicated whisper interpreter,
# killed when the desktop exits via a Windows Job Object.
param(
    [Parameter()][int]$Port = 8181
)

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$alanHome = Resolve-Path (Join-Path $scriptDir "..")

function Get-ListeningPids {
    param([Parameter(Mandatory = $true)][int]$TcpPort)
    $connections = @(
        Get-NetTCPConnection -LocalPort $TcpPort -ErrorAction SilentlyContinue |
            Where-Object { $_.State -eq 'Listen' }
    )
    $owners = @()
    foreach ($connection in $connections) {
        $ownerPid = 0
        if (-not [int]::TryParse([string]$connection.OwningProcess, [ref]$ownerPid) -or $ownerPid -le 0) {
            Write-Error "invalid listener PID on port ${TcpPort}: '$($connection.OwningProcess)'"
            exit 1
        }
        $owners += $ownerPid
    }
    return @($owners | Sort-Object -Unique)
}

$py = Join-Path $alanHome "env\whisper\python\python.exe"
if (-not (Test-Path $py)) {
    Write-Error "whisper sidecar interpreter not found: $py"
    exit 1
}

$vendor = Join-Path $alanHome "vendor\whisper-flow"
if (-not (Test-Path $vendor -PathType Container)) {
    Write-Error "whisper-flow vendor not found: $vendor"
    exit 1
}

# Stop only a verified Alan whisper sidecar on this port so a relaunch binds
# cleanly. The old one-liner passed a Process object to Stop-Process -Id and
# silently failed, leaving the old model loaded while the new process exited.
$expectedExe = [System.IO.Path]::GetFullPath([string]$py)
foreach ($listenerPid in @(Get-ListeningPids -TcpPort $Port)) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $listenerPid" -ErrorAction SilentlyContinue
    if ($null -eq $process) {
        Write-Error "listener PID $listenerPid could not be inspected"
        exit 1
    }
    $actualExe = [System.IO.Path]::GetFullPath([string]$process.ExecutablePath)
    if ($actualExe -ine $expectedExe -or [string]$process.CommandLine -notlike '*whisperflow.fast_server*') {
        Write-Error "refusing to stop unrelated listener PID $listenerPid on port $Port"
        exit 1
    }
    $procObject = Get-Process -Id $listenerPid -ErrorAction SilentlyContinue
    if ($null -ne $procObject) {
        try {
            Stop-Process -Id $listenerPid -Force -ErrorAction Stop
        } catch {
            if ($null -ne (Get-Process -Id $listenerPid -ErrorAction SilentlyContinue)) {
                Write-Error "failed to stop whisper sidecar PID ${listenerPid}: $($_.Exception.Message)"
                exit 1
            }
        }
        if (-not $procObject.WaitForExit(5000)) {
            Write-Error "whisper sidecar PID ${listenerPid} did not exit after Stop-Process"
            exit 1
        }
    }
}
if (@(Get-ListeningPids -TcpPort $Port).Count -gt 0) {
    Write-Error "port $Port is still in use after stopping the previous sidecar"
    exit 1
}

# Create a job object so all descendant processes die when the desktop exits.
$sig = @"
using System;
using System.Runtime.InteropServices;
public class Job {
    [DllImport("kernel32.dll")] public static extern IntPtr CreateJobObject(IntPtr a, string b);
    [DllImport("kernel32.dll")] public static extern bool SetInformationJobObject(IntPtr h, int c, IntPtr p, int s);
    [DllImport("kernel32.dll")] public static extern bool AssignProcessToJobObject(IntPtr h, IntPtr p);
}
"@
Add-Type -TypeDefinition $sig
$job = [Job]::CreateJobObject([IntPtr]::Zero, $null)
$limit = 0x00002000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
$buf = [System.Runtime.InteropServices.Marshal]::AllocHGlobal(4)
[System.Runtime.InteropServices.Marshal]::WriteInt32($buf, $limit)
[Job]::SetInformationJobObject($job, 6, $buf, 4)

$startInfo = New-Object System.Diagnostics.ProcessStartInfo
$startInfo.FileName = $py
$startInfo.Arguments = "-m uvicorn whisperflow.fast_server:app --host 127.0.0.1 --port $Port"
$startInfo.WorkingDirectory = $vendor
$startInfo.UseShellExecute = $false
$startInfo.RedirectStandardOutput = $false
$startInfo.RedirectStandardError = $false
$startInfo.CreateNoWindow = $true

# whisper-flow preloads WF_MODEL at startup; keep that in sync with the model
# the recorder and WebSocket client request from config\settings.toml.
$settings = Join-Path $alanHome "config\settings.toml"
$model = "small.pt"
if (Test-Path -LiteralPath $settings) {
    $inVoice = $false
    foreach ($line in Get-Content -LiteralPath $settings -Encoding UTF8) {
        $trimmed = $line.Trim()
        if ($trimmed -match '^\[([^\]]+)\]') {
            $inVoice = ([string]$Matches[1] -ieq 'voice')
            continue
        }
        if ($inVoice -and $trimmed -match '^model\s*=\s*"([^"]+)"') {
            $model = [string]$Matches[1]
            break
        }
    }
}
$modelFile = Join-Path $vendor "whisperflow\models\$model"
if (-not (Test-Path -LiteralPath $modelFile)) {
    Write-Error "configured whisper model not found: $modelFile"
    exit 1
}
$env:WF_MODEL = $model

$proc = [System.Diagnostics.Process]::Start($startInfo)
if ($job) { [Job]::AssignProcessToJobObject($job, $proc.Handle) }

Write-Host "whisper sidecar started pid=$($proc.Id) port=$Port"
$deadline = [DateTime]::UtcNow.AddSeconds(30)
$bound = $false
while ([DateTime]::UtcNow -lt $deadline) {
    $currentPids = @(Get-ListeningPids -TcpPort $Port)
    if ($currentPids.Count -eq 1 -and $currentPids[0] -eq [int]$proc.Id) {
        $bound = $true
        break
    }
    if ($proc.HasExited) { break }
    Start-Sleep -Milliseconds 500
}
if (-not $bound) {
    Write-Error "whisper sidecar pid=$($proc.Id) did not bind port $Port"
    if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
    exit 1
}

Write-Host "whisper sidecar ready pid=$($proc.Id) port=$Port"
$proc.WaitForExit()
