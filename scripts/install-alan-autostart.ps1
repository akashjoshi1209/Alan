$ErrorActionPreference = 'Stop'

# Register Alan Desktop and its independent wake listener once at logon.
# Closing Alan stays closed until the next logon, a manual Start Menu shortcut,
# or a fresh spoken "Alan, wake up" to the listener. The listener is not a
# watchdog: it never relaunches a manually closed desktop by itself.

$Scripts = $PSScriptRoot
$Root = Split-Path -Parent $Scripts
$Launcher = Join-Path $Scripts 'alan-desktop.ps1'
$WakeListener = Join-Path $Root 'run_wake_listener.py'
$WakePython = Join-Path $Root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $Launcher)) {
    throw "Alan launcher not found: $Launcher"
}
if (-not (Test-Path -LiteralPath $WakeListener)) {
    throw "Wake listener not found: $WakeListener"
}
if (-not (Test-Path -LiteralPath $WakePython)) {
    throw "Wake listener interpreter not found: $WakePython"
}

$powershellPath = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $powershellPath)) {
    $powershellPath = 'powershell.exe'
}

$legacyTask = Get-ScheduledTask -TaskName 'Alan Always On' -ErrorAction SilentlyContinue
if ($legacyTask) {
    Unregister-ScheduledTask -TaskName 'Alan Always On' -Confirm:$false
}

$existingTask = Get-ScheduledTask -TaskName 'Alan Desktop (Logon)' -ErrorAction SilentlyContinue
if ($existingTask) {
    Unregister-ScheduledTask -TaskName 'Alan Desktop (Logon)' -Confirm:$false
}

$wakeTaskName = 'Alan Wake Listener (Logon)'
$existingWakeTask = Get-ScheduledTask -TaskName $wakeTaskName -ErrorAction SilentlyContinue
if ($existingWakeTask) {
    Unregister-ScheduledTask -TaskName $wakeTaskName -Confirm:$false
}

$action = New-ScheduledTaskAction `
    -Execute $powershellPath `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $Launcher) `
    -WorkingDirectory $Root

$wakeAction = New-ScheduledTaskAction `
    -Execute $WakePython `
    -Argument ('"{0}"' -f $WakeListener) `
    -WorkingDirectory $Root

$trigger = New-ScheduledTaskTrigger -AtLogOn

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew

$startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
New-Item -ItemType Directory -Path $startup -Force | Out-Null

$legacyVbs = Join-Path $startup 'Alan Always On.vbs'
if (Test-Path -LiteralPath $legacyVbs) {
    Remove-Item -LiteralPath $legacyVbs -Force
}

# Remove the no-elevation fallbacks first so successful task registration can
# never leave two logon launchers or two listeners behind.
$logonVbs = Join-Path $startup 'Alan Desktop (logon).vbs'
if (Test-Path -LiteralPath $logonVbs) {
    Remove-Item -LiteralPath $logonVbs -Force
}
$wakeLogonVbs = Join-Path $startup 'Alan Wake Listener (logon).vbs'
if (Test-Path -LiteralPath $wakeLogonVbs) {
    Remove-Item -LiteralPath $wakeLogonVbs -Force
}

try {
    Register-ScheduledTask `
        -TaskName 'Alan Desktop (Logon)' `
        -Description 'Starts Alan Desktop once when the user signs in.' `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Force | Out-Null
    Write-Host 'Registered scheduled task: Alan Desktop (Logon)'
} catch {
    Write-Host ('Task registration unavailable; installing logon shortcut instead: ' + $_.Exception.Message)
    $launcherArg = $Launcher.Replace('"', '""')
    $payload = @'
Set ws = CreateObject("WScript.Shell")
ws.Run "POWERSHELL_PATH -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""LAUNCHER_PATH""", 0, False
'@.Replace('POWERSHELL_PATH', $powershellPath.Replace('"', '""')).Replace('LAUNCHER_PATH', $launcherArg)
    Set-Content -LiteralPath $logonVbs -Value $payload -Encoding ASCII
    Write-Host ('Installed logon shortcut: ' + $logonVbs)
}

try {
    Register-ScheduledTask `
        -TaskName $wakeTaskName `
        -Description 'Listens for "Alan, wake up" while Alan Desktop is closed.' `
        -Action $wakeAction `
        -Trigger $trigger `
        -Settings $settings `
        -Force | Out-Null
    Write-Host ('Registered scheduled task: ' + $wakeTaskName)
} catch {
    Write-Host ('Wake listener task registration unavailable; installing logon shortcut instead: ' + $_.Exception.Message)
    $wakePythonArg = $WakePython.Replace('"', '""')
    $wakeScriptArg = $WakeListener.Replace('"', '""')
    $wakePayload = @'
Set ws = CreateObject("WScript.Shell")
ws.Run """WAKE_PYTHON_PATH"" ""WAKE_SCRIPT_PATH""", 0, False
'@.Replace('WAKE_PYTHON_PATH', $wakePythonArg).Replace('WAKE_SCRIPT_PATH', $wakeScriptArg)
    Set-Content -LiteralPath $wakeLogonVbs -Value $wakePayload -Encoding ASCII
    Write-Host ('Installed wake listener logon shortcut: ' + $wakeLogonVbs)
}

$programs = [Environment]::GetFolderPath('Programs')
$shortcut = Join-Path $programs 'Alan Desktop.lnk'
$wsh = New-Object -ComObject WScript.Shell
$lnk = $wsh.CreateShortcut($shortcut)
$lnk.TargetPath = $powershellPath
$lnk.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $Launcher
$lnk.WorkingDirectory = $Root
$lnk.Description = 'Start Alan Desktop manually'
$lnk.Save()
Write-Host ('Installed manual shortcut: ' + $shortcut)
