# Launch Alan's TTS sidecar on loopback port 8182.
# Mirrors scripts\whisper-serve.ps1 and scripts\audio-serve.ps1: runs under
# the dedicated TTS interpreter (env\tts\python), killed when the desktop
# exits via a Windows Job Object. Piper is the default because OmniVoice needs
# minutes per sentence on this CPU box; it remains available as an opt-in.
param(
    [Parameter()][int]$Port = 8182,
    [Parameter()][ValidateSet('Piper', 'OmniVoice')][string]$Engine = 'Piper',
    [Parameter()][string]$Voice = 'en_US-lessac-medium'
)

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$alanHome = (Resolve-Path (Join-Path $scriptDir "..")).ProviderPath

$py = Join-Path $alanHome "env\tts\python\python.exe"
if (-not (Test-Path $py)) {
    Write-Error "TTS sidecar interpreter not found: $py"
    exit 1
}

$sidecarName = if ($Engine -eq 'Piper') { "src\tts_server_piper.py" } else { "src\tts_server.py" }
$sidecar = Join-Path $alanHome $sidecarName
if (-not (Test-Path $sidecar)) {
    Write-Error "TTS sidecar not found: $sidecar"
    exit 1
}

# Kill any previous sidecar on this port so a relaunch always binds cleanly.
try { Stop-Process -Id (Get-Process -Id (Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue).OwningProcess -ErrorAction SilentlyContinue) -Force -ErrorAction SilentlyContinue } catch {}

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
$env:TTS_PORT = $Port
$env:TTS_HOST = "127.0.0.1"
if ($Engine -eq 'Piper') {
    $env:TTS_VOICE = $Voice
    $env:TTS_VOICES_DIR = (Join-Path $alanHome "data\tts\piper")
    $env:TTS_LENGTH_SCALE = "1.05"
    $env:TTS_NOISE_SCALE = "0.667"
    $env:TTS_NOISE_W_SCALE = "0.8"
}

$proc = [System.Diagnostics.Process]::Start($startInfo)
if ($null -eq $proc) {
    Write-Error "failed to start TTS sidecar on port $Port"
    exit 1
}
if ($job -ne [IntPtr]::Zero) { [Job]::AssignProcessToJobObject($job, $proc.Handle) }

$deadline = (Get-Date).AddSeconds(10)
$ownsPort = $false
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Write-Error "TTS sidecar exited before binding port ${Port}: exit_code=$($proc.ExitCode)"
        exit 1
    }
    $currentPids = @(Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | Where-Object { $_.State -eq 'Listen' } | Select-Object -ExpandProperty OwningProcess)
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
    Write-Error "TTS sidecar PID $($proc.Id) did not become the sole listener on port $Port"
    exit 1
}

Write-Host "TTS sidecar started pid=$($proc.Id) port=$Port engine=$Engine"
$proc.WaitForExit()
