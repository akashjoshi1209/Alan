# Launch Alan's whisper-flow STT sidecar on loopback port 8181.
# Mirrors scripts\tts-serve.ps1: runs under the dedicated whisper interpreter,
# killed when the desktop exits via a Windows Job Object.
param(
    [Parameter()][int]$Port = 8181
)

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$alanHome = Resolve-Path (Join-Path $scriptDir "..")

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
$startInfo.Arguments = "-m uvicorn whisperflow.fast_server:app --host 127.0.0.1 --port $Port"
$startInfo.WorkingDirectory = $vendor
$startInfo.UseShellExecute = $false
$startInfo.RedirectStandardOutput = $false
$startInfo.RedirectStandardError = $false
$startInfo.CreateNoWindow = $true

$proc = [System.Diagnostics.Process]::Start($startInfo)
if ($job) { [Job]::AssignProcessToJobObject($job, $proc.Handle) }

Write-Host "whisper sidecar started pid=$($proc.Id) port=$Port"
$proc.WaitForExit()
