#requires -Version 5.1
# phone-gate.ps1 - Open/close the PC <-> OPPO A9 bridge for Alan's mobile body.
#
# The phone is the body; Alan's brain stays on the PC. "Opening the gate" means:
#   1. verify ADB sees exactly the pinned device (default QCAENF75C65P8SPB),
#   2. make sure the PhoneBox desk panel + Iriun webcam are running,
#   3. launch a scrcpy VIRTUAL DISPLAY - the "hidden room" where Alan can drive
#      apps off-screen while the real screen stays free.
#
# EVERY adb call below is pinned with -s $Serial. No other device is ever touched.
# The shared ADB server (fork-server) is never stopped. scrcpy's host-side ADB
# child is tracked, strictly verified, and terminated only inside this lifecycle.
#
# v2: owned-process tracking, graceful close, bounded verification, retain state
#     on incomplete cleanup, and strict recovery of orphaned sessions.

param(
    [Parameter()][ValidateSet('open','close','status','none')][string]$Action = 'open',
    [Parameter()][string]$Serial = 'QCAENF75C65P8SPB',
    [Parameter()][switch]$NoPhoneBox,
    [Parameter()][switch]$NoWebcam,
    [Parameter()][switch]$ShowMirror,
    # Library mode is used by the focused Pester tests: define helpers, run nothing.
    [Parameter()][switch]$LibraryMode,
    [Parameter()][int]$CleanupTimeoutSeconds = 20,
    [Parameter()][int]$DisplayTimeoutSeconds = 12,
    [Parameter()][int]$GracefulWaitSeconds = 5
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$alanHome  = (Resolve-Path (Join-Path $scriptDir '..')).Path
$logDir    = Join-Path $alanHome 'logs'
$logFile   = Join-Path $logDir 'phone-gate.log'
$stateFile = Join-Path $alanHome '.phone-gate.state.json'

$adb      = 'C:\Users\joshi\tools\android-sdk\platform-tools\adb.exe'
$scrcpy   = 'C:\Users\joshi\tools\scrcpy\extract\scrcpy-win64-v4.1\scrcpy.exe'
$phonebox = 'C:\Users\joshi\AppData\Local\PhoneBox\app\PhoneBoxAgent.exe'
$iriun    = 'C:\Program Files (x86)\Iriun Webcam\IriunWebcam.exe'

$ExpectedModel    = 'CPH1938'
$ExpectedAndroid  = '11'
$ServerPath       = '/data/local/tmp/scrcpy-server.jar'
$ServerClass      = 'com.genymobile.scrcpy.Server'
$CleanupClass     = 'com.genymobile.scrcpy.CleanUp'
$StateVersion     = 2
# Get-Process.StartTime and WMI CreationDate round to slightly different ticks
# for the same process. Absorb that rounding, but still reject PID reuse.
$CreationTicksTolerance = 20000000  # 2 seconds in 100ns ticks

if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }

function Log {
    param([string]$Message)
    $line = '{0} [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Action.ToUpper(), $Message
    Write-Host $line
    Add-Content -Path $logFile -Value $line
}

function Fail {
    param([string]$Message)
    Log "FAIL: $Message"
    throw $Message
}

function Adb {
    param([string[]]$AdbArgs)
    $out = & $adb -s $Serial @AdbArgs 2>&1 | Out-String
    return $out
}

# ---------------------------------------------------------------------------
# Pure helpers (also exercised by tests/phone-gate.tests.ps1)
# ---------------------------------------------------------------------------

function Get-ScidFromCommandLine {
    param([string]$CommandLine)
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $null }
    $m = [regex]::Match($CommandLine, 'scid=([0-9a-fA-F]+)')
    if ($m.Success) { return $m.Groups[1].Value }
    return $null
}

function Test-ScrcpyServerAdbCommandLine {
    # Strict ownership predicate for the host-side `adb shell app_process ... Server` child.
    param([string]$CommandLine, [string]$ExpectedSerial, [string]$Scid)
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $false }
    $c = ' ' + [regex]::Replace($CommandLine.Replace('"', ' '), '\s+', ' ').Trim() + ' '
    # Explicitly exclude the pre-existing shared ADB server and kill-server calls.
    if ($c.Contains(' fork-server ') -or $c.Contains(' kill-server ')) { return $false }
    $required = @(
        ('-s ' + $ExpectedSerial),
        'shell',
        ('CLASSPATH=' + $ServerPath),
        'app_process',
        $ServerClass
    )
    foreach ($token in $required) {
        if (-not $c.Contains(' ' + $token + ' ')) { return $false }
    }
    if ($Scid -and -not $c.Contains('scid=' + $Scid)) { return $false }
    return $true
}

function Test-ScrcpyHostCommandLine {
    param([string]$CommandLine, [string]$ExpectedSerial)
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $false }
    $c = ' ' + [regex]::Replace($CommandLine.Replace('"', ' '), '\s+', ' ').Trim() + ' '
    if ($c -notmatch '(?i)scrcpy\.exe(?=\s|$)') { return $false }
    $required = @('--serial', $ExpectedSerial, '--new-display')
    foreach ($token in $required) {
        if (-not $c.Contains(' ' + $token + ' ')) { return $false }
    }
    return $true
}

function Test-ProcessMatchesContext {
    # PID alone is never sufficient: require command-line signature, parent PID and
    # creation ticks to all match the recorded context (PID-reuse protection).
    param([object]$Process, [string]$Kind, [object]$Session)
    if (-not $Process) { return $false }
    if ($Kind -eq 'scrcpy') {
        if ($Process.Name -ne 'scrcpy.exe') { return $false }
        if (-not (Test-ScrcpyHostCommandLine $Process.CommandLine $Session.serial)) { return $false }
        if ($Session.scrcpy_created_ticks -and [math]::Abs($Process.CreationDate.Ticks - [long]$Session.scrcpy_created_ticks) -gt $CreationTicksTolerance) { return $false }
    } elseif ($Kind -eq 'adb-child') {
        if ($Process.Name -ne 'adb.exe') { return $false }
        if (-not (Test-ScrcpyServerAdbCommandLine $Process.CommandLine $Session.serial $Session.scid)) { return $false }
        if ($Session.adb_child_ppid -and $Process.ParentProcessId -ne [int]$Session.adb_child_ppid) { return $false }
        if ($Session.adb_child_created_ticks -and [math]::Abs($Process.CreationDate.Ticks - [long]$Session.adb_child_created_ticks) -gt $CreationTicksTolerance) { return $false }
    } else {
        return $false
    }
    return $true
}

function Get-ScrcpyDisplayIdFromDump {
    # Dynamic discovery: never hardcode a display number.
    param([string]$DisplayDump)
    if ([string]::IsNullOrWhiteSpace($DisplayDump)) { return $null }
    $m = [regex]::Match($DisplayDump, 'DisplayInfo\{"scrcpy",\s*displayId\s+(\d+)')
    if ($m.Success) { return $m.Groups[1].Value }
    return $null
}

function Test-PhysicalDisplay0FromDump {
    param([string]$DisplayDump)
    if ([string]::IsNullOrWhiteSpace($DisplayDump)) { return $false }
    return [bool]($DisplayDump -match 'mBaseDisplayInfo=DisplayInfo\{"Built-in Screen",\s*displayId 0,[^\r\n]*state ON,[^\r\n]*type INTERNAL,[^\r\n]*uniqueId "local:0"')
}

function Test-DeviceIdentityValues {
    param([string]$State, [string]$Model, [string]$Android)
    return ($State -eq 'device' -and $Model -eq $ExpectedModel -and $Android -eq $ExpectedAndroid)
}

function Test-GracefulCloseSupported {
    # A real SDL window exposes a main window handle; CloseMainWindow() then sends
    # WM_CLOSE, which scrcpy turns into SDL_QUIT -> sc_server_stop() (supported path).
    param([object]$ProcessObject)
    if (-not $ProcessObject) { return $false }
    try { return ($ProcessObject.MainWindowHandle -ne [IntPtr]::Zero) } catch { return $false }
}

function Get-CleanupFailures {
    # Aggregate cleanup contract (Phase B conditions 1-9). Condition 10 (state
    # removal) is performed by the caller only when this list is empty.
    param(
        [bool]$IdentityOk, [bool]$HostAbsent, [bool]$ChildAbsent,
        [bool]$ServerAbsent, [bool]$DisplayAbsent, [bool]$PhysicalOk,
        [bool]$SharedAdbOk, [bool]$PhoneBoxOk, [bool]$IriunOk
    )
    $f = @()
    if (-not $IdentityOk)  { $f += 'device identity changed or unavailable' }
    if (-not $HostAbsent)  { $f += 'execution-owned scrcpy.exe still running' }
    if (-not $ChildAbsent) { $f += 'execution-owned scrcpy ADB child still running' }
    if (-not $ServerAbsent){ $f += 'matching Android scrcpy server session still running' }
    if (-not $DisplayAbsent){ $f += 'recorded scrcpy virtual display still present in Android metadata' }
    if (-not $PhysicalOk)  { $f += 'physical display 0 is not ON' }
    if (-not $SharedAdbOk) { $f += 'pre-existing shared ADB server changed or missing' }
    if (-not $PhoneBoxOk)  { $f += 'PhoneBox port 8765 is not listening' }
    if (-not $IriunOk)     { $f += 'Iriun Webcam is not running' }
    return $f
}

function New-SessionStateObject {
    param([object]$Session, [string]$Status, [string[]]$Failures)
    $o = [ordered]@{
        version                  = $StateVersion
        serial                   = $Session.serial
        model                    = $Session.model
        android                  = $Session.android
        scrcpy_pid               = $Session.scrcpy_pid
        scrcpy_created_ticks     = $Session.scrcpy_created_ticks
        adb_child_pid            = $Session.adb_child_pid
        adb_child_ppid           = $Session.adb_child_ppid
        adb_child_created_ticks  = $Session.adb_child_created_ticks
        scid                     = $Session.scid
        hidden_display                  = $Session.hidden_display
        shared_adb_server_pid           = $Session.shared_adb_server_pid
        shared_adb_server_created_ticks = $Session.shared_adb_server_created_ticks
        opened_at                       = $Session.opened_at
        lifecycle_status         = $Status
        last_failures            = @($Failures)
        updated_at               = (Get-Date -Format 'o')
    }
    return $o
}

function Test-RecoveryNeeded {
    param([int]$HostCount, [int]$ChildCount, [string]$DisplayId)
    return ($HostCount -gt 0 -or $ChildCount -gt 0 -or -not [string]::IsNullOrWhiteSpace($DisplayId))
}

# ---------------------------------------------------------------------------
# Live probes
# ---------------------------------------------------------------------------

function Get-ScrcpyDisplayId {
    return (Get-ScrcpyDisplayIdFromDump (Adb @('shell','dumpsys','display')))
}

function Get-DeviceIdentity {
    $st      = (Adb @('get-state')).Trim()
    $model   = (Adb @('shell','getprop','ro.product.model')).Trim()
    $android = (Adb @('shell','getprop','ro.build.version.release')).Trim()
    return [pscustomobject]@{ state=$st; model=$model; android=$android; serial=$Serial }
}

function Assert-DeviceIdentity {
    $id = Get-DeviceIdentity
    if (-not (Test-DeviceIdentityValues $id.state $id.model $id.android)) {
        Fail "device identity mismatch for $Serial (state=$($id.state) model=$($id.model) android=$($id.android))"
    }
    $devLines = @(( & $adb devices 2>&1 | Out-String ) -split "`r?`n" |
        Where-Object { $_ -match '^(\S+)\s+(device|unauthorized|offline|recovery|sideload)\b' } |
        ForEach-Object { ($_ -split '\s+')[0] })
    $others = @($devLines | Where-Object { $_ -ne $Serial })
    if ($others.Count -gt 0) { Fail "unexpected ADB device(s) present: $($others -join ', ')" }
    Log "device verified: serial=$Serial model=$($id.model) android=$($id.android)"
    return $id
}

function Test-PortListening {
    param([int]$Port)
    return [bool](Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Get-SharedAdbServer {
    # The pre-existing shared ADB server is never stopped; record its identity so
    # cleanup can prove it was not replaced (PID reuse included).
    $p = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'adb.exe' -and $_.CommandLine -like '*fork-server server*' })
    if ($p.Count -eq 1) {
        return [pscustomobject]@{ Pid = [int]$p[0].ProcessId; CreatedTicks = [long]$p[0].CreationDate.Ticks }
    }
    return $null
}

function Get-SharedAdbServerPid {
    $s = Get-SharedAdbServer
    if ($s) { return $s.Pid }
    return $null
}

function Get-SessionProcesses {
    param([string]$Scid)
    $all = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('adb.exe','scrcpy.exe') })
    $hosts = @($all | Where-Object { $_.Name -eq 'scrcpy.exe' -and (Test-ScrcpyHostCommandLine $_.CommandLine $Serial) })
    $children = @($all | Where-Object { $_.Name -eq 'adb.exe' -and (Test-ScrcpyServerAdbCommandLine $_.CommandLine $Serial $Scid) })
    return [pscustomobject]@{ Host=$hosts; AdbChild=$children }
}

function Get-AppProcessPidsFromPsDump {
    # Pure parser for the device's default `ps -A` table:
    #   USER PID PPID VSZ RSS WCHAN PC STAT NAME
    param([string]$PsDump)
    if ([string]::IsNullOrWhiteSpace($PsDump)) { return @() }
    $pids = @()
    foreach ($line in ($PsDump -split "`r?`n")) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = @($line.Trim() -split '\s+')
        if ($parts.Count -lt 9) { continue }
        if ($parts[-1] -ne 'app_process' -or $parts[1] -notmatch '^\d+$') { continue }
        $pids += [int]$parts[1]
    }
    return $pids
}

function Get-AndroidScrcpyServerPids {
    # Device-side session = scrcpy Server plus its CleanUp helper. The full
    # command line is read from /proc so the scid can be matched strictly.
    param([string]$Scid)
    $out = (Adb @('shell','ps','-A') | Out-String)
    $pids = @()
    foreach ($candidate in @(Get-AppProcessPidsFromPsDump $out)) {
        $cmd = (Adb @('shell', "cat /proc/$candidate/cmdline | tr '\0' ' '") | Out-String)
        $isServer  = $cmd -like ('*' + $ServerClass + '*')
        $isCleanup = $cmd -like ('*' + $CleanUpClass + '*')
        if (-not ($isServer -or $isCleanup)) { continue }
        if ($Scid -and $isServer -and $cmd -notlike "*scid=$Scid*") { continue }
        $pids += [int]$candidate
    }
    return $pids
}

function Test-CleanupComplete {
    param([object]$Session)
    $identityOk = $false
    try { $null = Assert-DeviceIdentity; $identityOk = $true } catch { Log $_.Exception.Message }

    $sp = Get-SessionProcesses -Scid $null
    $hostAbsent = ($sp.Host.Count -eq 0)
    $childAbsent = ($sp.AdbChild.Count -eq 0)
    $serverPids = @(Get-AndroidScrcpyServerPids -Scid $null)
    $serverAbsent = ($serverPids.Count -eq 0)

    $dump = (Adb @('shell','dumpsys','display') | Out-String)
    $displayId = Get-ScrcpyDisplayIdFromDump $dump
    $expectedDisplay = if ($Session.hidden_display) { [string][int]$Session.hidden_display } else { $null }
    $displayAbsent = [string]::IsNullOrWhiteSpace($displayId)
    if (-not $displayAbsent -and $expectedDisplay -and $displayId -ne $expectedDisplay) {
        # A different scrcpy display is still an incomplete cleanup.
        $displayAbsent = $false
    }
    $physicalOk = (Test-PhysicalDisplay0FromDump $dump)

    $sharedPid = if ($Session.shared_adb_server_pid) { [int]$Session.shared_adb_server_pid } else { 0 }
    $shared = Get-CimInstance Win32_Process -Filter "ProcessId=$sharedPid" -ErrorAction SilentlyContinue
    $sharedAdbOk = [bool]($shared -and $shared.Name -eq 'adb.exe' -and $shared.CommandLine -like '*fork-server server*')
    if ($sharedAdbOk -and $Session.shared_adb_server_created_ticks) {
        $sharedAdbOk = ([long]$shared.CreationDate.Ticks -eq [long]$Session.shared_adb_server_created_ticks)
    }
    $phoneBoxOk = (Test-PortListening -Port 8765)
    $iriunOk = [bool](Get-Process -Name IriunWebcam -ErrorAction SilentlyContinue)

    $failures = @(Get-CleanupFailures -IdentityOk $identityOk -HostAbsent $hostAbsent -ChildAbsent $childAbsent `
        -ServerAbsent $serverAbsent -DisplayAbsent $displayAbsent -PhysicalOk $physicalOk `
        -SharedAdbOk $sharedAdbOk -PhoneBoxOk $phoneBoxOk -IriunOk $iriunOk)
    return [pscustomobject]@{ Complete = ($failures.Count -eq 0); Failures = $failures }
}

function Write-SessionState {
    param([object]$Session, [string]$Status, [string[]]$Failures)
    $o = New-SessionStateObject -Session $Session -Status $Status -Failures @($Failures)
    $o | ConvertTo-Json | Set-Content $stateFile -Encoding UTF8
}

function New-RecoverySession {
    # Rebuild ownership from live evidence when the state file is missing.
    param([string]$ExpectedSerial)
    $sp = Get-SessionProcesses -Scid $null
    $display = Get-ScrcpyDisplayId
    if (-not (Test-RecoveryNeeded $sp.Host.Count $sp.AdbChild.Count $display)) { return $null }
    if ($sp.Host.Count -gt 1 -or $sp.AdbChild.Count -gt 1) {
        Fail "ambiguous ownership: $($sp.Host.Count) scrcpy host(s), $($sp.AdbChild.Count) ADB child(ren) for $ExpectedSerial"
    }
    $scids = @($sp.AdbChild | ForEach-Object { Get-ScidFromCommandLine $_.CommandLine } |
        Where-Object { $_ } | Select-Object -Unique)
    if ($scids.Count -gt 1) { Fail "ambiguous scrcpy session IDs: $($scids -join ', ')" }
    $child = if ($sp.AdbChild.Count -eq 1) { $sp.AdbChild[0] } else { $null }
    $hostProc = if ($sp.Host.Count -eq 1) { $sp.Host[0] } else { $null }
    $sharedSrv = Get-SharedAdbServer
    return [pscustomobject]@{
        serial                         = $ExpectedSerial
        model                          = $ExpectedModel
        android                        = $ExpectedAndroid
        scid                           = if ($scids.Count -eq 1) { $scids[0] } else { $null }
        scrcpy_pid                     = if ($hostProc) { [int]$hostProc.ProcessId } else { $null }
        scrcpy_created_ticks           = if ($hostProc) { [long]$hostProc.CreationDate.Ticks } else { $null }
        adb_child_pid                  = if ($child) { [int]$child.ProcessId } else { $null }
        adb_child_ppid                 = if ($child) { [int]$child.ParentProcessId } else { $null }
        adb_child_created_ticks        = if ($child) { [long]$child.CreationDate.Ticks } else { $null }
        hidden_display                 = if ($display) { [int]$display } else { $null }
        shared_adb_server_pid          = if ($sharedSrv) { $sharedSrv.Pid } else { $null }
        shared_adb_server_created_ticks = if ($sharedSrv) { $sharedSrv.CreatedTicks } else { $null }
        opened_at                      = if ($hostProc) { $hostProc.CreationDate.ToString('o') } else { (Get-Date -Format 'o') }
        lifecycle_status               = 'recovered'
    }
}

# ---------------------------------------------------------------------------
# Cleanup engine
# ---------------------------------------------------------------------------

function Invoke-Cleanup {
    param([object]$Session)

    # Resolve strictly-verified live objects from the recorded context.
    $hostProc = $null
    if ($Session.scrcpy_pid) {
        $c = Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$Session.scrcpy_pid)" -ErrorAction SilentlyContinue
        if (Test-ProcessMatchesContext $c 'scrcpy' $Session) { $hostProc = $c }
        else { Log "WARN: recorded scrcpy pid does not match ownership signature; not terminating by PID" }
    }
    $childProc = $null
    if ($Session.adb_child_pid) {
        $c = Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$Session.adb_child_pid)" -ErrorAction SilentlyContinue
        if (Test-ProcessMatchesContext $c 'adb-child' $Session) { $childProc = $c }
        else { Log "WARN: recorded ADB child pid does not match ownership signature; not terminating by PID" }
    }

    # 1. Supported graceful path: WM_CLOSE -> SDL_QUIT -> sc_server_stop().
    if ($hostProc) {
        $managed = Get-Process -Id $hostProc.ProcessId -ErrorAction SilentlyContinue
        if (Test-GracefulCloseSupported $managed) {
            $closed = $managed.CloseMainWindow()
            Log "graceful CloseMainWindow on scrcpy pid=$($hostProc.ProcessId) result=$closed"
        } else {
            Log 'graceful window close unavailable (hidden scrcpy); using lifecycle fallback'
        }
        for ($i = 0; $i -lt $GracefulWaitSeconds; $i++) {
            Start-Sleep -Milliseconds 1000
            $alive = Get-CimInstance Win32_Process -Filter "ProcessId=$($hostProc.ProcessId)" -ErrorAction SilentlyContinue
            if (-not $alive) { break }
        }
    }

    # 2. Fallback: terminate the strictly verified ADB child. This is the same
    #    action scrcpy's own 1-second watchdog takes when sockets do not wake the
    #    server: dropping the host shell makes the Android server exit and release
    #    its VirtualDisplay. The shared ADB server is explicitly excluded.
    $childTarget = $childProc
    if (-not $childTarget) {
        $discovered = @(Get-CimInstance Win32_Process |
            Where-Object { $_.Name -eq 'adb.exe' -and (Test-ScrcpyServerAdbCommandLine $_.CommandLine $Session.serial $Session.scid) })
        if ($discovered.Count -gt 1) { Fail 'ambiguous scrcpy ADB children; refusing fallback cleanup' }
        if ($discovered.Count -eq 1) { $childTarget = $discovered[0] }
    }
    if ($childTarget) {
        $fresh = Get-CimInstance Win32_Process -Filter "ProcessId=$($childTarget.ProcessId)" -ErrorAction SilentlyContinue
        if (Test-ProcessMatchesContext $fresh 'adb-child' $Session) {
            Stop-Process -Id $fresh.ProcessId -Force
            Log "terminated verified scrcpy ADB child pid=$($fresh.ProcessId)"
        } else {
            Log 'WARN: ADB child changed before termination; refusing to stop it'
        }
    }

    # 3. If the client is still alive after its server link is gone, stop the
    #    strictly verified scrcpy host so no client can recreate the session.
    $hostTarget = $hostProc
    if (-not $hostTarget) {
        $discovered = @(Get-CimInstance Win32_Process |
            Where-Object { $_.Name -eq 'scrcpy.exe' -and (Test-ScrcpyHostCommandLine $_.CommandLine $Session.serial) })
        if ($discovered.Count -gt 1) { Fail 'ambiguous scrcpy hosts; refusing fallback cleanup' }
        if ($discovered.Count -eq 1) { $hostTarget = $discovered[0] }
    }
    if ($hostTarget) {
        $fresh = Get-CimInstance Win32_Process -Filter "ProcessId=$($hostTarget.ProcessId)" -ErrorAction SilentlyContinue
        if (Test-ProcessMatchesContext $fresh 'scrcpy' $Session) {
            Stop-Process -Id $fresh.ProcessId -Force
            Log "terminated verified scrcpy host pid=$($fresh.ProcessId)"
        } else {
            Log 'WARN: scrcpy host changed before termination; refusing to stop it'
        }
    }
}

# ---------------------------------------------------------------------------
# STATUS
# ---------------------------------------------------------------------------
function Invoke-Status {
    if (-not (Test-Path $adb)) { Fail "adb not found: $adb" }
    $id = Get-DeviceIdentity
    $vd = Get-ScrcpyDisplayId
    $sp = Get-SessionProcesses -Scid $null
    $scid = if ($sp.AdbChild.Count -gt 0) { Get-ScidFromCommandLine $sp.AdbChild[0].CommandLine } else { $null }
    $st = if (Test-Path $stateFile) { (Get-Content $stateFile -Raw | ConvertFrom-Json).lifecycle_status } else { '(none)' }
    Log "device=$($id.state) model=$($id.model) serial=$Serial"
    Log "hidden-display=$vd scrcpy-hosts=$($sp.Host.Count) scrcpy-adb-children=$($sp.AdbChild.Count) scid=$scid state=$st"
    Log "phonebox-agent(8765)=$(Test-PortListening -Port 8765) iriun=$([bool](Get-Process -Name IriunWebcam -ErrorAction SilentlyContinue))"
    Log "shared-adb-server-pid=$(Get-SharedAdbServerPid)"
    Log "stay-on-while-charging=$((Adb @('shell','settings','get','global','stay_on_while_plugged_in')).Trim()) (7 = AC+USB+wireless)"
    exit 0
}

# ---------------------------------------------------------------------------
# CLOSE
# ---------------------------------------------------------------------------
function Invoke-Close {
    if (-not (Test-Path $adb)) { Fail "adb not found: $adb" }
    $null = Assert-DeviceIdentity

    $session = $null
    if (Test-Path $stateFile) {
        $session = Get-Content $stateFile -Raw | ConvertFrom-Json
        if ($session.serial -ne $Serial) { Fail "state file serial '$($session.serial)' does not match pinned serial $Serial" }
        Log "loaded state lifecycle_status=$($session.lifecycle_status) display=$($session.hidden_display) scid=$($session.scid)"
    } else {
        $session = New-RecoverySession -ExpectedSerial $Serial
        if (-not $session) { Log 'close: no owned session and no virtual display - idempotent no-op'; exit 0 }
        Log "no state file; recovered ownership by strict signature scan (scid=$($session.scid) display=$($session.hidden_display))"
    }

    Write-SessionState -Session $session -Status 'closing' -Failures @()
    Invoke-Cleanup -Session $session

    $result = $null
    for ($i = 0; $i -le $CleanupTimeoutSeconds; $i++) {
        $result = Test-CleanupComplete -Session $session
        if ($result.Complete) { break }
        Start-Sleep -Milliseconds 1000
    }

    if ($result.Complete) {
        Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
        Log "GATE CLOSED: device=$Serial display=$($session.hidden_display) scid=$($session.scid) state-removed=True"
        exit 0
    }

    Write-SessionState -Session $session -Status 'incomplete' -Failures $result.Failures
    Log "FAIL: cleanup unverified: $($result.Failures -join '; ')"
    exit 1
}

# ---------------------------------------------------------------------------
# OPEN
# ---------------------------------------------------------------------------
function Invoke-Open {
    if (-not (Test-Path $adb)) { Fail "adb not found: $adb" }
    if (-not (Test-Path $scrcpy)) { Fail "scrcpy not found: $scrcpy" }
    $id = Assert-DeviceIdentity

    if (Test-Path $stateFile) {
        $old = Get-Content $stateFile -Raw | ConvertFrom-Json
        if ($old.serial -ne $Serial) { Fail "state file serial '$($old.serial)' does not match pinned serial $Serial" }
        if ($old.lifecycle_status -in @('incomplete','closing')) {
            Fail "state lifecycle_status='$($old.lifecycle_status)'; run close before open"
        }
        $sp = Get-SessionProcesses -Scid $old.scid
        $display = Get-ScrcpyDisplayId
        if ($display -and $sp.Host.Count -eq 1 -and $sp.AdbChild.Count -eq 1 -and [int]$display -eq [int]$old.hidden_display) {
            Log "GATE ALREADY OPEN: verified reused session display=$display scid=$($old.scid)"
            exit 0
        }
        Fail 'stale state and/or orphaned display present; run close (recovery) before open'
    }

    $orphan = Get-ScrcpyDisplayId
    if ($orphan) { Fail "virtual display $orphan exists without valid state; run close (recovery) before open" }

    # PhoneBox desk panel (the user's control surface on the real screen).
    if ($NoPhoneBox) {
        Log 'PhoneBox start skipped (-NoPhoneBox)'
    } elseif (Test-PortListening -Port 8765) {
        Log 'PhoneBox agent already listening on 127.0.0.1:8765'
    } elseif (Test-Path $phonebox) {
        Start-Process -FilePath $phonebox -WindowStyle Hidden
        Log 'PhoneBox agent started'
    } else {
        Log "WARN: PhoneBox agent not found at $phonebox"
    }

    # Iriun webcam companion.
    if ($NoWebcam) {
        Log 'Iriun start skipped (-NoWebcam)'
    } elseif (Get-Process -Name IriunWebcam -ErrorAction SilentlyContinue) {
        Log 'Iriun Webcam already running'
    } elseif (Test-Path $iriun) {
        Start-Process -FilePath $iriun -WindowStyle Hidden
        Log 'Iriun Webcam started'
    } else {
        Log "WARN: Iriun Webcam not found at $iriun"
    }

    $scrArgs = @('--serial', $Serial, '--new-display', '--no-audio', '--stay-awake', '--no-vd-destroy-content')
    $winStyle = if ($ShowMirror) { 'Normal' } else { 'Hidden' }
    $scOut = Join-Path $logDir 'scrcpy.out.log'
    $scErr = Join-Path $logDir 'scrcpy.err.log'
    $proc = Start-Process -FilePath $scrcpy -ArgumentList $scrArgs -WindowStyle $winStyle -PassThru `
                -RedirectStandardOutput $scOut -RedirectStandardError $scErr
    $startTicks = [long]$proc.StartTime.Ticks
    Log "scrcpy started pid=$($proc.Id) args=$($scrArgs -join ' ')"

    $displayId = $null
    $child = $null
    for ($i = 0; $i -lt $DisplayTimeoutSeconds; $i++) {
        Start-Sleep -Milliseconds 1000
        $displayId = Get-ScrcpyDisplayId
        $child = @(Get-CimInstance Win32_Process |
            Where-Object { $_.Name -eq 'adb.exe' -and $_.ParentProcessId -eq $proc.Id -and
                           (Test-ScrcpyServerAdbCommandLine $_.CommandLine $Serial $null) })
        if ($displayId -and $child.Count -eq 1) { break }
        if ($proc.HasExited) { break }
    }

    if (-not $displayId -or $child.Count -ne 1) {
        $err = if (Test-Path $scErr) { (Get-Content $scErr -Tail 5 -ErrorAction SilentlyContinue) -join ' | ' } else { '' }
        $partial = [pscustomobject]@{
            serial=$Serial; model=$id.model; android=$id.android; scid=$null
            scrcpy_pid=$proc.Id; scrcpy_created_ticks=$startTicks
            adb_child_pid=$null; adb_child_ppid=$null; adb_child_created_ticks=$null
            hidden_display=if ($displayId) { [int]$displayId } else { $null }
            shared_adb_server_pid=(Get-SharedAdbServerPid); opened_at=(Get-Date -Format 'o')
        }
        Invoke-Cleanup -Session $partial
        Fail "virtual display or scrcpy ADB child did not register - hidden room unavailable. scrcpy stderr: $err"
    }

    $childProc = $child[0]
    $scid = Get-ScidFromCommandLine $childProc.CommandLine
    if (-not $scid) {
        Invoke-Cleanup -Session ([pscustomobject]@{ serial=$Serial; scid=$null; scrcpy_pid=$proc.Id;
            scrcpy_created_ticks=$startTicks; adb_child_pid=$childProc.ProcessId;
            adb_child_ppid=$childProc.ParentProcessId; adb_child_created_ticks=[long]$childProc.CreationDate.Ticks })
        Fail 'scrcpy session id (scid) not found; refusing to track an unidentifiable session'
    }

    $sharedSrv = Get-SharedAdbServer
    $session = [pscustomobject]@{
        serial                          = $Serial
        model                           = $id.model
        android                         = $id.android
        scrcpy_pid                      = [int]$proc.Id
        scrcpy_created_ticks            = $startTicks
        adb_child_pid                   = [int]$childProc.ProcessId
        adb_child_ppid                  = [int]$childProc.ParentProcessId
        adb_child_created_ticks         = [long]$childProc.CreationDate.Ticks
        scid                            = $scid
        hidden_display                  = [int]$displayId
        shared_adb_server_pid           = if ($sharedSrv) { $sharedSrv.Pid } else { $null }
        shared_adb_server_created_ticks = if ($sharedSrv) { $sharedSrv.CreatedTicks } else { $null }
        opened_at                       = (Get-Date -Format 'o')
        lifecycle_status                = 'open'
    }
    Write-SessionState -Session $session -Status 'open' -Failures @()
    Log "GATE OPEN: device=$Serial hidden-room=display$displayId scrcpy_pid=$($proc.Id) adb_child_pid=$($childProc.ProcessId) scid=$scid"
    Log 'PhoneBox panel + Iriun webcam ready on the real screen; Alan operates on the hidden display.'
    exit 0
}

# ---------------------------------------------------------------------------
# DISPATCH
# ---------------------------------------------------------------------------
if (-not $LibraryMode) {
    try {
        switch ($Action) {
            'status' { Invoke-Status }
            'close'  { Invoke-Close }
            'open'   { Invoke-Open }
            'none'   { }
        }
    } catch {
        Log "FAIL: $($_.Exception.Message)"
        exit 1
    }
}
