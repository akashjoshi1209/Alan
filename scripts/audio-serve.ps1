# Launch Alan's dedicated Audio I/O sidecar on loopback port 8183.
# The audio sidecar owns all physical audio devices (microphone input and
# speaker output) via PyAudio/PortAudio, isolated from the main .venv (ADR-003).
# Runs under env\audio\python, killed when the desktop exits via a Windows Job
# Object. Mirrors scripts\whisper-serve.ps1 and scripts\tts-serve.ps1.
param(
    [Parameter()][int]$Port = 8183
)

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$alanHome = (Resolve-Path (Join-Path $scriptDir "..")).ProviderPath

function Get-ListeningPids {
    param([Parameter(Mandatory = $true)][int]$TcpPort)

    if (-not (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) {
        Write-Error "Get-NetTCPConnection is unavailable; cannot verify port $TcpPort safely"
        exit 1
    }

    # A free port makes Get-NetTCPConnection report "no matching objects";
    # SilentlyContinue plus an explicit state filter treats that as no listeners.
    $connections = @(
        Get-NetTCPConnection -LocalPort $TcpPort -ErrorAction SilentlyContinue |
            Where-Object { $_.State -eq 'Listen' }
    )

    $owners = @()
    foreach ($connection in $connections) {
        $ownerPid = 0
        $rawOwner = [string]$connection.OwningProcess
        if (-not [int]::TryParse($rawOwner, [ref]$ownerPid) -or $ownerPid -le 0) {
            Write-Error "invalid listener PID on port ${TcpPort}: '$rawOwner'"
            exit 1
        }
        $owners += $ownerPid
    }
    return @($owners | Sort-Object -Unique)
}

function Assert-SidecarOwner {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][string]$ExpectedExe,
        [Parameter(Mandatory = $true)][string]$ExpectedScript
    )

    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if ($null -eq $process) {
        Write-Error "listener PID $ProcessId could not be inspected with Win32_Process"
        exit 1
    }

    $actualExe = ""
    if ($process.ExecutablePath) {
        try {
            $actualExe = [System.IO.Path]::GetFullPath([string]$process.ExecutablePath)
        } catch {
            $actualExe = [string]$process.ExecutablePath
        }
    }
    $actualCommand = ([string]$process.CommandLine).Trim()
    $expectedCommands = @(
        ('"{0}" "{1}"' -f $ExpectedExe, $ExpectedScript)
        ('"{0}" {1}' -f $ExpectedExe, $ExpectedScript)
        ('{0} "{1}"' -f $ExpectedExe, $ExpectedScript)
        ('{0} {1}' -f $ExpectedExe, $ExpectedScript)
    )

    if ($actualExe -ine $ExpectedExe -or $expectedCommands -notcontains $actualCommand) {
        Write-Error ("refusing to stop unrelated listener PID {0}: exe='{1}' command='{2}'" -f $ProcessId, $actualExe, $actualCommand)
        exit 1
    }
}

$py = Join-Path $alanHome "env\audio\python\python.exe"
if (-not (Test-Path $py)) {
    Write-Error "audio sidecar interpreter not found: $py"
    Write-Error "run scripts\setup-audio.ps1 to create it"
    exit 1
}

$sidecar = Join-Path $alanHome "src\audio_sidecar.py"
if (-not (Test-Path $sidecar)) {
    Write-Error "audio sidecar not found: $sidecar"
    exit 1
}

$expectedExe = [System.IO.Path]::GetFullPath($py)
$expectedScript = [System.IO.Path]::GetFullPath($sidecar)

# Stop only verified sidecar processes on this port so a relaunch binds cleanly.
$listenerPids = @(Get-ListeningPids -TcpPort $Port)
foreach ($listenerPid in $listenerPids) {
    Assert-SidecarOwner -ProcessId $listenerPid -ExpectedExe $expectedExe -ExpectedScript $expectedScript

    $process = Get-Process -Id $listenerPid -ErrorAction SilentlyContinue
    if ($null -ne $process) {
        try {
            Stop-Process -Id $listenerPid -Force -ErrorAction Stop
        } catch {
            if ($null -ne (Get-Process -Id $listenerPid -ErrorAction SilentlyContinue)) {
                Write-Error "failed to stop sidecar PID ${listenerPid}: $($_.Exception.Message)"
                exit 1
            }
        }
        if (-not $process.WaitForExit(5000)) {
            Write-Error "sidecar PID ${listenerPid} did not exit after Stop-Process"
            exit 1
        }
    }
    if ($null -ne (Get-Process -Id $listenerPid -ErrorAction SilentlyContinue)) {
        Write-Error "sidecar PID ${listenerPid} is still running after stop"
        exit 1
    }
}

$remainingPids = @(Get-ListeningPids -TcpPort $Port)
if ($remainingPids.Count -gt 0) {
    Write-Error "port $Port is still in use by PID(s): $($remainingPids -join ', ')"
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
$startInfo.Arguments = $sidecar
$startInfo.WorkingDirectory = $alanHome
$startInfo.UseShellExecute = $false
$startInfo.RedirectStandardOutput = $false
$startInfo.RedirectStandardError = $false
$startInfo.CreateNoWindow = $true
$env:AUDIO_PORT = $Port
$env:AUDIO_HOST = "127.0.0.1"
# audio_sidecar.py writes its auth token under ALAN_HOME (falling back to the
# process working directory). Pin it to this repository so the token always
# lands where alan-desktop.ps1 and the desktop client look for it.
$env:ALAN_HOME = $alanHome

$proc = [System.Diagnostics.Process]::Start($startInfo)
if ($null -eq $proc) {
    Write-Error "failed to start audio sidecar on port $Port"
    exit 1
}
if ($job -ne [IntPtr]::Zero) { [Job]::AssignProcessToJobObject($job, $proc.Handle) }

$deadline = (Get-Date).AddSeconds(10)
$ownsPort = $false
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Write-Error "audio sidecar exited before binding port ${Port}: exit_code=$($proc.ExitCode)"
        exit 1
    }
    $currentPids = @(Get-ListeningPids -TcpPort $Port)
    if ($currentPids.Count -eq 1 -and $currentPids[0] -eq [int]$proc.Id) {
        $ownsPort = $true
        break
    }
    Start-Sleep -Milliseconds 100
}
if (-not $ownsPort) {
    if (-not $proc.HasExited) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    }
    Write-Error "audio sidecar PID $($proc.Id) did not become the sole listener on port $Port"
    exit 1
}

Write-Host "audio sidecar started pid=$($proc.Id) port=$Port"
$proc.WaitForExit()
