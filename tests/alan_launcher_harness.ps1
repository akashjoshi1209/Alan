param([Parameter(Mandatory = $true)][string]$Scenario)

<#
Mock harness for scripts/alan-desktop.ps1.

It dot-sources the launcher in library mode, then replaces every function that
would inspect or change real Windows processes, ports, logs or jobs. The tests
therefore exercise launcher decision logic and lifecycle ordering without
starting or stopping any process.
#>

$launcher = [System.IO.Path]::GetFullPath(
    (Join-Path $PSScriptRoot '..\scripts\alan-desktop.ps1')
)
. $launcher -LibraryOnly

$script:Calls = [System.Collections.Generic.List[string]]::new()
$script:Stops = [System.Collections.Generic.List[string]]::new()
$script:Started = [System.Collections.Generic.List[string]]::new()
$script:Identities = @{}
$script:Running = @{}
$script:PortState = @{ 8182 = $null; 8183 = $null }
$script:AlanPolls = 0
$script:AlanExitAfter = 2
$script:AudioReady = $true
$script:PiperReady = $true
$script:PiperModel = 'en_US-lessac-medium'
$script:AudioTokenPresent = $true
$script:Scenario = $Scenario

function New-FakeIdentity {
    param(
        [Parameter(Mandatory = $true)][int]$ProcId,
        [AllowEmptyString()][string]$Exe,
        [AllowEmptyString()][string]$Cmd,
        [string]$Creation = '2026-01-01T00:00:00Z',
        [bool]$AmbiguousValue = $false,
        [string]$Reason = ''
    )
    return [pscustomobject]@{
        ProcessId       = $ProcId
        ExecutablePath  = $Exe
        CommandLine     = $Cmd
        CreationDateUtc = $Creation
        Inspectable     = -not $AmbiguousValue
        Ambiguous       = $AmbiguousValue
        Pids            = @($ProcId)
        Reason          = $Reason
    }
}

function Get-FakeAudioIdentity {
    param([int]$ProcId = 9101, [string]$Creation = '2026-01-01T00:00:00Z')
    $root = Get-AlanLauncherRoot
    return New-FakeIdentity -ProcId $ProcId -Creation $Creation `
        -Exe (Join-Path $root 'env\audio\python\python.exe') `
        -Cmd ('"{0}" {1}' -f (Join-Path $root 'env\audio\python\python.exe'), (Join-Path $root 'src\audio_sidecar.py'))
}

function Get-FakePiperIdentity {
    param([int]$ProcId = 9201, [string]$Creation = '2026-01-01T00:00:00Z')
    $root = Get-AlanLauncherRoot
    return New-FakeIdentity -ProcId $ProcId -Creation $Creation `
        -Exe (Join-Path $root 'env\tts\python\python.exe') `
        -Cmd ('"{0}" -u {1}' -f (Join-Path $root 'env\tts\python\python.exe'), (Join-Path $root 'src\tts_server_piper.py'))
}

function Get-FakeOmniVoiceIdentity {
    param([int]$ProcId = 9211, [string]$Creation = '2026-01-01T00:00:00Z')
    $root = Get-AlanLauncherRoot
    return New-FakeIdentity -ProcId $ProcId -Creation $Creation `
        -Exe (Join-Path $root 'env\tts\python\python.exe') `
        -Cmd ('"{0}" {1}' -f (Join-Path $root 'env\tts\python\python.exe'), (Join-Path $root 'src\tts_server.py'))
}

function Get-FakeUnrelatedIdentity {
    param([int]$ProcId = 9999)
    return New-FakeIdentity -ProcId $ProcId -Exe 'C:\Windows\System32\notepad.exe' -Cmd 'notepad.exe'
}

if ($Scenario -eq 'decision') {
    $audio = Get-FakeAudioIdentity
    $piper = Get-FakePiperIdentity
    $omnivoice = Get-FakeOmniVoiceIdentity
    $unrelated = Get-FakeUnrelatedIdentity
    $ambiguous = New-FakeIdentity -ProcId 9998 -Exe '' -Cmd '' -AmbiguousValue $true -Reason 'two listeners'
    $root = Get-AlanLauncherRoot

    $planNone = Get-AlanLauncherPlan -AudioIdentity $null -PiperIdentity $null -Root $root
    $planReuse = Get-AlanLauncherPlan -AudioIdentity $audio -PiperIdentity $piper -Root $root
    $planReuseOmniVoice = Get-AlanLauncherPlan -AudioIdentity $audio -PiperIdentity $omnivoice -Root $root
    $planBadAudio = Get-AlanLauncherPlan -AudioIdentity $unrelated -PiperIdentity $null -Root $root
    $planBadPiper = Get-AlanLauncherPlan -AudioIdentity $null -PiperIdentity $unrelated -Root $root
    $planAmbiguous = Get-AlanLauncherPlan -AudioIdentity $ambiguous -PiperIdentity $null -Root $root

    $audioReuse = Get-AlanAudioReuseDecision -Identity $audio -TokenPresent $true -Root $root
    $audioRestart = Get-AlanAudioReuseDecision -Identity $audio -TokenPresent $false -Root $root
    $audioUnrelated = Get-AlanAudioReuseDecision -Identity $unrelated -TokenPresent $true -Root $root

    $staleReadyState = [pscustomobject]@{
        Model       = 'en_US-ryan-medium'
        ModelLoaded = $true
    }
    $ttsNone = Get-AlanTtsReuseDecision -Identity $null -Root $root
    $ttsReuse = Get-AlanTtsReuseDecision -Identity $piper -Root $root
    $ttsReuseOmniVoice = Get-AlanTtsReuseDecision -Identity $omnivoice -Root $root
    $ttsStaleVoice = Get-AlanTtsReuseDecision -Identity $piper -ReadyState $staleReadyState -Root $root
    $ttsUnrelated = Get-AlanTtsReuseDecision -Identity $unrelated -Root $root

    $reusedPid = Test-AlanProcessIdentityMatch -Expected $audio `
        -Actual (Get-FakeAudioIdentity -ProcId $audio.ProcessId -Creation '1999-01-01T00:00:00Z')
    $sameIdentity = Test-AlanProcessIdentityMatch -Expected $audio `
        -Actual (Get-FakeAudioIdentity -ProcId $audio.ProcessId -Creation $audio.CreationDateUtc)

    [pscustomobject]@{
        plan_none       = '{0}/{1}/{2}' -f $planNone.Audio, $planNone.Piper, $planNone.Safe
        plan_reuse      = '{0}/{1}/{2}' -f $planReuse.Audio, $planReuse.Piper, $planReuse.Safe
        plan_reuse_omnivoice = '{0}/{1}/{2}' -f $planReuseOmniVoice.Audio, $planReuseOmniVoice.Piper, $planReuseOmniVoice.Safe
        plan_bad_audio  = '{0}/{1}/{2}' -f $planBadAudio.Audio, $planBadAudio.Piper, $planBadAudio.Safe
        plan_bad_piper  = '{0}/{1}/{2}' -f $planBadPiper.Audio, $planBadPiper.Piper, $planBadPiper.Safe
        plan_ambiguous  = '{0}/{1}/{2}' -f $planAmbiguous.Audio, $planAmbiguous.Piper, $planAmbiguous.Safe
        audio_reuse     = $audioReuse
        audio_restart   = $audioRestart
        audio_unrelated = $audioUnrelated
        tts_none        = $ttsNone
        tts_reuse       = $ttsReuse
        tts_reuse_omnivoice = $ttsReuseOmniVoice
        tts_stale_voice = $ttsStaleVoice
        tts_unrelated   = $ttsUnrelated
        reused_pid      = $reusedPid
        same_identity   = $sameIdentity
        shutdown_owned  = Get-AlanShutdownDecision -Owned $true
        shutdown_other  = Get-AlanShutdownDecision -Owned $false
        cleanup_failed  = (Get-AlanCleanupDecision -AlanStarted $true -PiperStarted $true -AudioStarted $true -Failed $true |
            ForEach-Object { '{0}/{1}/{2}' -f $_.StopAlan, $_.StopPiper, $_.StopAudio })
        cleanup_normal  = (Get-AlanCleanupDecision -AlanStarted $true -PiperStarted $true -AudioStarted $true -Failed $false |
            ForEach-Object { '{0}/{1}/{2}' -f $_.StopAlan, $_.StopPiper, $_.StopAudio })
    } | ConvertTo-Json -Compress
    return
}

function Write-AlanLauncherLog {
    param([string]$Message, [string]$Level = 'INFO', [string]$Root = '')
    $script:Calls.Add("log:${Level}:${Message}")
}

function Get-AlanProcessIdentity {
    param([int]$ProcessId)
    if ($script:Identities.ContainsKey($ProcessId)) { return $script:Identities[$ProcessId] }
    return $null
}

function Get-AlanServiceIdentityForPort {
    param([int]$Port, [string]$Root = '')
    if ($script:PortState.ContainsKey($Port)) { return $script:PortState[$Port] }
    return $null
}

function New-AlanLauncherJob { return [IntPtr]::Zero }
function Add-AlanProcessToJob { param([IntPtr]$Job, [int]$ProcessId) }
function Close-AlanLauncherJob { param([IntPtr]$Job) }
function Register-AlanCancelHandler { }
function Test-AlanCancelRequested {
    if ($script:Scenario -eq 'interrupt' -and $script:AlanPolls -ge 1) { return $true }
    return $false
}
function Start-Sleep { param([int]$Milliseconds = 0, [int]$Seconds = 0) }

function Test-AlanAudioTokenFile {
    param([string]$Root = '')
    $script:Calls.Add('token:audio:' + $script:AudioTokenPresent)
    return $script:AudioTokenPresent
}

function Test-AlanAudioReady {
    param([int]$Port, [int]$TimeoutSeconds, [string]$Root = '')
    $script:Calls.Add('ready:audio:' + $script:AudioReady)
    return $script:AudioReady
}

function Get-AlanPiperReadyState {
    param([int]$Port, [int]$TimeoutSeconds)
    $script:Calls.Add('ready-state:piper:' + $script:PiperModel)
    if (-not $script:PiperReady) { return $null }
    return [pscustomobject]@{
        Model       = $script:PiperModel
        ModelLoaded = $true
    }
}

function Test-AlanPiperReady {
    param([int]$Port, [int]$TimeoutSeconds)
    $script:Calls.Add('ready:piper:' + $script:PiperReady)
    return $script:PiperReady
}

function Start-AlanAudioService {
    param([int]$Port, [IntPtr]$Job, [string]$Root = '')
    $script:Calls.Add('start:audio-wrapper')
    $script:Started.Add('audio-wrapper')
    $wrapper = Get-FakeAudioIdentity -ProcId 3101 -Creation '2026-02-01T00:00:00Z'
    $child = Get-FakeAudioIdentity -ProcId 3102 -Creation '2026-02-01T00:00:01Z'
    $script:Identities[3101] = $wrapper
    $script:Identities[3102] = $child
    $script:Running[3101] = $true
    $script:Running[3102] = $true
    $script:PortState[$Port] = $child
    return New-AlanManagedRecord -Kind 'audio-wrapper' -CleanupOrder 1 -Process $null -Identity $wrapper
}

function Start-AlanPiperService {
    param([int]$Port, [IntPtr]$Job, [string]$Root = '')
    $script:Calls.Add('start:piper')
    $script:Started.Add('piper')
    $piper = Get-FakePiperIdentity -ProcId 3201 -Creation '2026-03-01T00:00:00Z'
    $script:Identities[3201] = $piper
    $script:Running[3201] = $true
    $script:PortState[$Port] = $piper
    return New-AlanManagedRecord -Kind 'piper' -CleanupOrder 2 -Process $null -Identity $piper -Graceful 'none'
}

function Start-AlanDesktopProcess {
    param([IntPtr]$Job, [string]$Root = '')
    $script:Calls.Add('start:alan')
    $script:Started.Add('alan')
    $root = Get-AlanLauncherRoot
    $alan = New-FakeIdentity -ProcId 3301 -Creation '2026-04-01T00:00:00Z' `
        -Exe (Join-Path $root '.venv\Scripts\python.exe') `
        -Cmd ('"{0}" {1}' -f (Join-Path $root '.venv\Scripts\python.exe'), (Join-Path $root 'run_desktop_neon.py'))
    $script:Identities[3301] = $alan
    $script:Running[3301] = $true
    return New-AlanManagedRecord -Kind 'alan' -CleanupOrder 4 -Process $null -Identity $alan -Graceful 'window'
}

function Test-AlanManagedRecordRunning {
    param([Parameter(Mandatory = $true)][object]$Record)
    $procId = [int]$Record.Identity.ProcessId
    if (-not $script:Running.ContainsKey($procId)) { return $false }
    if ($Record.Kind -eq 'alan') {
        $script:AlanPolls++
        if ($script:AlanPolls -ge $script:AlanExitAfter) {
            $script:Running[$procId] = $false
            return $false
        }
    }
    return [bool]$script:Running[$procId]
}

function Stop-AlanManagedProcess {
    param([Parameter(Mandatory = $true)][object]$Record, [string]$Root = '')
    $procId = [int]$Record.Identity.ProcessId
    $script:Calls.Add(('stop:{0}:{1}' -f $Record.Kind, $procId))
    $script:Stops.Add([string]$Record.Kind)
    $script:Running[$procId] = $false
    if ($Record.Kind -in @('piper', 'piper-stale')) { $script:PortState[8182] = $null }
    if ($Record.Kind -like 'audio-sidecar*') { $script:PortState[8183] = $null }
}

function Send-AlanWebSocketJson {
    param(
        [int]$Port,
        [string]$Payload,
        [int]$TimeoutSeconds = 3,
        [string]$ExpectType = '',
        $ExpectStatus = $null,
        [AllowNull()][string]$HelloToken = $null
    )
    $script:Calls.Add('ws:mocked')
    return $false
}

function Assert-AlanPortsReleased {
    param([int[]]$Ports, [object[]]$Records, [string]$Root = '')
    foreach ($port in $Ports) { $script:Calls.Add('assert:' + $port) }
}

switch ($Scenario) {
    'ws-response' {
        $shutdownAck = [pscustomobject]@{ type = 'shutdown.ack'; request_id = 'x' }
        $helloAck = [pscustomobject]@{ type = 'hello.ack'; status = 'ok' }
        $badHello = [pscustomobject]@{ type = 'hello.ack'; status = 'error' }
        [pscustomobject]@{
            shutdown_ack_no_status_expected = [bool](Test-AlanWebSocketResponse -Parsed $shutdownAck -ExpectType 'shutdown.ack')
            hello_ack_ok_expected            = [bool](Test-AlanWebSocketResponse -Parsed $helloAck -ExpectType 'hello.ack' -ExpectStatus 'ok')
            hello_ack_bad_status             = [bool](Test-AlanWebSocketResponse -Parsed $badHello -ExpectType 'hello.ack' -ExpectStatus 'ok')
            wrong_type                       = [bool](Test-AlanWebSocketResponse -Parsed $helloAck -ExpectType 'shutdown.ack')
            null_frame                       = [bool](Test-AlanWebSocketResponse -Parsed $null -ExpectType 'shutdown.ack')
        } | ConvertTo-Json -Compress
        return
    }
    'shutdown-hello' {
        function Send-AlanWebSocketJson {
            param(
                [int]$Port,
                [string]$Payload,
                [int]$TimeoutSeconds = 3,
                [string]$ExpectType = '',
                $ExpectStatus = $null,
                [AllowNull()][string]$HelloToken = $null
            )
            $script:Calls.Add('ws:hello=' + [int](-not [string]::IsNullOrWhiteSpace($HelloToken)))
            return $true
        }
        # Never depend on (or modify) the real sidecar token file.
        $script:HarnessTokenPath = Join-Path ([System.IO.Path]::GetTempPath()) 'alan-launcher-harness.token'
        [System.IO.File]::WriteAllText($script:HarnessTokenPath, 'harness-local-token', [System.Text.Encoding]::UTF8)
        function Get-AlanAudioTokenPath {
            param([string]$Root = '')
            return $script:HarnessTokenPath
        }
        $script:PortState[8183] = Get-FakeAudioIdentity
        $ok = Send-AlanAudioShutdown -Port 8183 -Root (Get-AlanLauncherRoot)
        Remove-Item -LiteralPath $script:HarnessTokenPath -Force -ErrorAction SilentlyContinue
        [pscustomobject]@{
            result = [bool]$ok
            calls  = @($script:Calls)
        } | ConvertTo-Json -Depth 6 -Compress
        return
    }
    'reuse-both' {
        $script:PortState[8183] = Get-FakeAudioIdentity
        $script:PortState[8182] = Get-FakePiperIdentity
    }
    'reuse-omnivoice' {
        $script:PortState[8183] = Get-FakeAudioIdentity
        $script:PortState[8182] = Get-FakeOmniVoiceIdentity
    }
    'stale-voice' {
        $script:PortState[8183] = Get-FakeAudioIdentity
        $script:PortState[8182] = Get-FakePiperIdentity
        $script:PiperModel = 'en_US-ryan-medium'
    }
    'stale-audio' {
        $script:PortState[8183] = Get-FakeAudioIdentity
        $script:AudioTokenPresent = $false
    }
    'only-piper' { $script:PortState[8182] = Get-FakePiperIdentity }
    'only-audio' { $script:PortState[8183] = Get-FakeAudioIdentity }
    'unrelated-audio' { $script:PortState[8183] = Get-FakeUnrelatedIdentity }
    'unrelated-piper' { $script:PortState[8182] = Get-FakeUnrelatedIdentity }
    'ambiguous-audio' {
        $script:PortState[8183] = New-FakeIdentity -ProcId 9998 -Exe '' -Cmd '' `
            -AmbiguousValue $true -Reason 'two listeners'
    }
    'audio-failure' { $script:AudioReady = $false }
    'piper-failure' { $script:PiperReady = $false }
    'interrupt' { $script:AlanExitAfter = 99 }
    'alan-crash' { $script:AlanExitAfter = 1 }
    default { }
}

$result = Invoke-AlanDesktopLauncher -SkipSingleton -AudioPort 8183 -PiperPort 8182 -ReadyTimeoutSeconds 5

[pscustomobject]@{
    result  = [bool]$result
    calls   = @($script:Calls)
    stops   = @($script:Stops)
    started = @($script:Started)
} | ConvertTo-Json -Depth 6 -Compress
