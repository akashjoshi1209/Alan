# Build Alan's dedicated Audio I/O sidecar environment at env\audio\python.
#
# The audio sidecar owns all physical audio devices (microphone input and
# speaker output) via PyAudio/PortAudio. Per ADR-003, PyAudio and PortAudio
# must remain isolated from the main .venv, so they live here.
#
# This script copies the verified whisper sidecar environment
# (env\whisper\python) to env\audio\python, which already has PyAudio 0.2.14,
# websocket-client, and websockets working. It is idempotent: re-running it on
# an existing environment is a no-op.
#
# Usage: powershell -ExecutionPolicy Bypass -File scripts\setup-audio.ps1

param(
    [Parameter()][switch]$Recreate
)

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$alanHome = Resolve-Path (Join-Path $scriptDir "..")

$sourceEnv = Join-Path $alanHome "env\whisper\python"
$targetEnv = Join-Path $alanHome "env\audio\python"

if (-not (Test-Path $sourceEnv -PathType Container)) {
    Write-Error "source whisper environment not found: $sourceEnv"
    exit 1
}

# Idempotent: if the target already exists and we are not recreating, done.
if (Test-Path $targetEnv -PathType Container) {
    if ($Recreate) {
        Write-Host "removing existing audio environment: $targetEnv"
        Remove-Item -Path $targetEnv -Recurse -Force -ErrorAction Stop
    } else {
        Write-Host "audio environment already exists: $targetEnv"
        Write-Host "use -Recreate to rebuild it."
        exit 0
    }
}

Write-Host "copying whisper environment to audio environment..."
Write-Host "  from: $sourceEnv"
Write-Host "  to:   $targetEnv"

try {
    Copy-Item -Path $sourceEnv -Destination $targetEnv -Recurse -Force -ErrorAction Stop
} catch {
    Write-Error "failed to copy audio environment: $_"
    exit 1
}

# Verify PyAudio imports in the new environment.
$py = Join-Path $targetEnv "python.exe"
$verify = @"
import pyaudio
import websocket
import websockets
print("PyAudio:", pyaudio.__version__)
print("websocket-client:", websocket.__version__)
print("websockets:", websockets.__version__)
pa = pyaudio.PyAudio()
print("devices:", pa.get_device_count())
pa.terminate()
print("audio environment verified OK")
"@

$verifyPath = Join-Path $alanHome "verify_audio_env_tmp.py"
Set-Content -Path $verifyPath -Value $verify -Encoding UTF8

try {
    & $py $verifyPath 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "audio environment verification failed"
        exit 1
    }
} finally {
    if (Test-Path $verifyPath) {
        Remove-Item -Path $verifyPath -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "audio environment setup complete: $targetEnv"
