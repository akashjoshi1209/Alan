<#
Unified Alan desktop launcher for Windows.

Double-clicking Alan should be the only user action needed:

    Audio I/O (8183) -> Piper TTS (8182) -> Alan desktop -> supervise -> cleanup

The launcher reuses services it can positively identify as Alan-owned and
refuses to touch unrelated listeners. It never assumes a fixed PID is still the
same process: every managed process is tracked by executable path, command line
and creation time, and is re-verified before termination.

Use -LibraryOnly to dot-source the functions without starting Alan. The
automated lifecycle tests use that mode with mock identities; they never stop
real processes.
#>
param(
    [switch]$LibraryOnly,
    [switch]$SkipSingleton,
    [int]$AudioPort = 8183,
    [int]$PiperPort = 8182,
    [int]$ReadyTimeoutSeconds = 120
)

$ErrorActionPreference = 'Stop'

# Piper voice chosen for live talkback: Joe is a clean, unmistakably male
# narrator with a steadier delivery than the high-tier voices, which matters
# when Alan reads replies for hours. The launcher owns this choice so both a
# fresh start and a relaunch after a voice change end up on the same voice.
$script:AlanTtsVoice = 'en_US-joe-medium'
$script:AlanTtsLengthScale = '1.05'
$script:AlanTtsNoiseScale = '0.667'
$script:AlanTtsNoiseWidth = '0.8'

function Get-AlanLauncherRoot {
    if ($PSScriptRoot) { return (Split-Path -Parent $PSScriptRoot) }
    return (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path))
}

function ConvertTo-AlanAbsolutePath {
    param([AllowNull()][string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return '' }
    try { return [System.IO.Path]::GetFullPath($Path) } catch { return $Path }
}

function ConvertTo-AlanSafeCommandLine {
    param([AllowNull()][string]$CommandLine)
    if ([string]::IsNullOrWhiteSpace([string]$CommandLine)) { return '' }
    # Control-frame tokens travel over the WebSocket, never in a command line.
    # This redaction is defence in depth for any future argument that does.
    return [regex]::Replace(
        [string]$CommandLine,
        '(?i)((?:token|api[-_]?key|secret|password|passwd|pwd)\s*[:=]\s*)\S+',
        '$1[redacted]'
    )
}

function Get-AlanLauncherLogPath {
    param([string]$Root = (Get-AlanLauncherRoot))
    return Join-Path $Root 'data\logs\alan-launcher.log'
}

function Write-AlanLauncherLog {
    param(
        [Parameter(Mandatory = $true)][string]$Message,
        [ValidateSet('INFO', 'WARN', 'ERROR')][string]$Level = 'INFO',
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $path = Get-AlanLauncherLogPath -Root $Root
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $safe = ConvertTo-AlanSafeCommandLine $Message
    $line = '{0} [{1}] {2}' -f $stamp, $Level, $safe
    [System.IO.File]::AppendAllText(
        $path, $line + [Environment]::NewLine, [System.Text.Encoding]::UTF8
    )
}

function Get-AlanProcessIdentity {
    param([Parameter(Mandatory = $true)][int]$ProcessId)

    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return $null }

    $created = ''
    if ($proc.CreationDate) {
        try {
            $created = ([DateTime]$proc.CreationDate).ToUniversalTime().ToString('o')
        } catch {
            $created = [string]$proc.CreationDate
        }
    }

    return [pscustomobject]@{
        ProcessId       = [int]$ProcessId
        ExecutablePath  = ConvertTo-AlanAbsolutePath ([string]$proc.ExecutablePath)
        CommandLine     = ([string]$proc.CommandLine).Trim()
        CreationDateUtc = $created
        Inspectable     = $true
        Ambiguous       = $false
        Pids            = @([int]$ProcessId)
    }
}

function Get-AlanServiceIdentityForPort {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [string]$Root = (Get-AlanLauncherRoot)
    )

    if (-not (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) {
        throw 'Get-NetTCPConnection is unavailable; cannot inspect listeners safely'
    }

    $connections = @(
        Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    )
    if ($connections.Count -eq 0) { return $null }

    $pids = @(
        $connections |
            ForEach-Object { [int]$_.OwningProcess } |
            Sort-Object -Unique
    )

    if ($pids.Count -ne 1 -or $pids[0] -le 0) {
        return [pscustomobject]@{
            ProcessId       = 0
            ExecutablePath  = ''
            CommandLine     = ''
            CreationDateUtc = ''
            Inspectable     = $false
            Ambiguous       = $true
            Pids            = $pids
            Reason          = "port $Port has $($pids.Count) listener PID(s)"
        }
    }

    $identity = Get-AlanProcessIdentity -ProcessId $pids[0]
    if ($null -eq $identity) {
        return [pscustomobject]@{
            ProcessId       = [int]$pids[0]
            ExecutablePath  = ''
            CommandLine     = ''
            CreationDateUtc = ''
            Inspectable     = $false
            Ambiguous       = $true
            Pids            = $pids
            Reason          = "listener PID $($pids[0]) could not be inspected"
        }
    }
    return $identity
}

function Test-AlanAudioIdentity {
    param(
        [AllowNull()][object]$Identity,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    if ($null -eq $Identity -or -not $Identity.Inspectable -or $Identity.Ambiguous) {
        return $false
    }
    $expectedExe = ConvertTo-AlanAbsolutePath (Join-Path $Root 'env\audio\python\python.exe')
    $expectedScript = ConvertTo-AlanAbsolutePath (Join-Path $Root 'src\audio_sidecar.py')
    $exeOk = [string]::Equals(
        [string]$Identity.ExecutablePath, $expectedExe, [StringComparison]::OrdinalIgnoreCase
    )
    $cmdOk = (-not [string]::IsNullOrWhiteSpace([string]$Identity.CommandLine)) -and
        ([string]$Identity.CommandLine).IndexOf(
            $expectedScript, [StringComparison]::OrdinalIgnoreCase
        ) -ge 0
    return ($exeOk -and $cmdOk)
}

# Both TTS engines share the 8182 wire protocol and run under env\tts\python.
# Ownership and engine choice are separate checks: OmniVoice is still Alan's
# service, but on this CPU box it needs minutes to say one sentence. Treating
# "one of ours" as good enough made the launcher reuse it and left Alan silent
# for two minutes after every reply, so the launcher replaces it with Piper.
function Test-AlanTtsIdentityForScript {
    param(
        [AllowNull()][object]$Identity,
        [Parameter(Mandatory = $true)][string]$ScriptName,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    if ($null -eq $Identity -or -not $Identity.Inspectable -or $Identity.Ambiguous) {
        return $false
    }
    $expectedExe = ConvertTo-AlanAbsolutePath (Join-Path $Root 'env\tts\python\python.exe')
    $expectedScript = ConvertTo-AlanAbsolutePath (Join-Path $Root $ScriptName)
    $exeOk = [string]::Equals(
        [string]$Identity.ExecutablePath, $expectedExe, [StringComparison]::OrdinalIgnoreCase
    )
    $command = [string]$Identity.CommandLine
    $cmdOk = -not [string]::IsNullOrWhiteSpace($command)
    if ($cmdOk) {
        $cmdOk = $command.IndexOf($expectedScript, [StringComparison]::OrdinalIgnoreCase) -ge 0
    }
    return ($exeOk -and $cmdOk)
}

function Test-AlanPiperEngineIdentity {
    param(
        [AllowNull()][object]$Identity,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    return Test-AlanTtsIdentityForScript -Identity $Identity -ScriptName 'src\tts_server_piper.py' -Root $Root
}

function Test-AlanOmniVoiceIdentity {
    param(
        [AllowNull()][object]$Identity,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    return Test-AlanTtsIdentityForScript -Identity $Identity -ScriptName 'src\tts_server.py' -Root $Root
}

function Test-AlanPiperIdentity {
    param(
        [AllowNull()][object]$Identity,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    return ((Test-AlanPiperEngineIdentity -Identity $Identity -Root $Root) -or
            (Test-AlanOmniVoiceIdentity -Identity $Identity -Root $Root))
}

function Get-AlanIdentityState {
    param(
        [AllowNull()][object]$Identity,
        [ValidateSet('audio', 'piper')][string]$Kind,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    if ($null -eq $Identity) {
        return [pscustomobject]@{ State = 'start'; Reason = 'port free' }
    }
    $isOurs = if ($Kind -eq 'audio') {
        Test-AlanAudioIdentity -Identity $Identity -Root $Root
    } else {
        Test-AlanPiperIdentity -Identity $Identity -Root $Root
    }
    if ($isOurs) {
        return [pscustomobject]@{ State = 'reuse'; Reason = 'verified Alan service' }
    }
    $detail = if ($Identity.Ambiguous) {
        [string]$Identity.Reason
    } else {
        'pid={0} exe={1}' -f $Identity.ProcessId, (ConvertTo-AlanSafeCommandLine $Identity.ExecutablePath)
    }
    return [pscustomobject]@{ State = 'unrelated'; Reason = $detail }
}

function Get-AlanLauncherPlan {
    param(
        [AllowNull()][object]$AudioIdentity,
        [AllowNull()][object]$PiperIdentity,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $audio = Get-AlanIdentityState -Identity $AudioIdentity -Kind audio -Root $Root
    $piper = Get-AlanIdentityState -Identity $PiperIdentity -Kind piper -Root $Root
    $safe = ($audio.State -ne 'unrelated' -and $piper.State -ne 'unrelated')
    $reason = if ($safe) {
        'audio={0}; piper={1}' -f $audio.Reason, $piper.Reason
    } else {
        if ($audio.State -eq 'unrelated') { 'audio port: ' + $audio.Reason }
        else { 'piper port: ' + $piper.Reason }
    }
    return [pscustomobject]@{
        Audio   = $audio.State
        Piper   = $piper.State
        Safe    = $safe
        Reason  = $reason
    }
}

function Test-AlanProcessIdentityMatch {
    param(
        [Parameter(Mandatory = $true)][object]$Expected,
        [AllowNull()][object]$Actual
    )
    if ($null -eq $Actual -or -not $Actual.Inspectable -or $Actual.Ambiguous) { return $false }
    return (
        [int]$Expected.ProcessId -eq [int]$Actual.ProcessId -and
        [string]::Equals(
            [string]$Expected.ExecutablePath, [string]$Actual.ExecutablePath,
            [StringComparison]::OrdinalIgnoreCase
        ) -and
        [string]::Equals(
            [string]$Expected.CommandLine, [string]$Actual.CommandLine,
            [StringComparison]::OrdinalIgnoreCase
        ) -and
        [string]::Equals(
            [string]$Expected.CreationDateUtc, [string]$Actual.CreationDateUtc,
            [StringComparison]::Ordinal
        )
    )
}

function Get-AlanShutdownDecision {
    param([Parameter(Mandatory = $true)][bool]$Owned)
    if ($Owned) { return 'stop' }
    return 'skip'
}

function Get-AlanCleanupDecision {
    param(
        [bool]$AlanStarted = $false,
        [bool]$PiperStarted = $false,
        [bool]$AudioStarted = $false,
        [bool]$Failed = $false
    )
    return [pscustomobject]@{
        StopAlan  = ($AlanStarted -and $Failed)
        StopPiper = $PiperStarted
        StopAudio = $AudioStarted
    }
}

function New-AlanManagedRecord {
    param(
        [Parameter(Mandatory = $true)][string]$Kind,
        [Parameter(Mandatory = $true)][int]$CleanupOrder,
        [AllowNull()][object]$Process,
        [Parameter(Mandatory = $true)][object]$Identity,
        [string]$Graceful = 'none'
    )
    return [pscustomobject]@{
        Kind         = $Kind
        CleanupOrder = $CleanupOrder
        Process      = $Process
        Identity     = $Identity
        Graceful     = $Graceful
        Owned        = $true
    }
}

function New-AlanLauncherJob {
    if (-not ('AlanLauncherJob' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class AlanLauncherJob {
    [DllImport("kernel32.dll")] public static extern IntPtr CreateJobObject(IntPtr a, string b);
    [DllImport("kernel32.dll")] public static extern bool SetInformationJobObject(IntPtr h, int c, IntPtr p, int s);
    [DllImport("kernel32.dll")] public static extern bool AssignProcessToJobObject(IntPtr h, IntPtr p);
    [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
}
'@
    }
    $job = [AlanLauncherJob]::CreateJobObject([IntPtr]::Zero, $null)
    if ($job -eq [IntPtr]::Zero) { return [IntPtr]::Zero }
    $buffer = [System.Runtime.InteropServices.Marshal]::AllocHGlobal(4)
    try {
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE. This is a backstop for a launcher
        # that is terminated outright; explicit shutdown is always attempted.
        [System.Runtime.InteropServices.Marshal]::WriteInt32($buffer, 0x00002000)
        [AlanLauncherJob]::SetInformationJobObject($job, 6, $buffer, 4) | Out-Null
    } finally {
        [System.Runtime.InteropServices.Marshal]::FreeHGlobal($buffer)
    }
    return $job
}

function Add-AlanProcessToJob {
    param(
        [Parameter(Mandatory = $true)][IntPtr]$Job,
        [Parameter(Mandatory = $true)][int]$ProcessId
    )
    if ($Job -eq [IntPtr]::Zero) { return }
    $proc = Get-Process -Id $ProcessId -ErrorAction Stop
    [AlanLauncherJob]::AssignProcessToJobObject($Job, $proc.Handle) | Out-Null
}

function Close-AlanLauncherJob {
    param([IntPtr]$Job)
    if ($Job -eq [IntPtr]::Zero) { return }
    try { [AlanLauncherJob]::CloseHandle($Job) | Out-Null } catch { }
}

function Get-AlanAudioTokenPath {
    param([string]$Root = (Get-AlanLauncherRoot))
    return Join-Path $Root 'data\audio-sidecar.token'
}

function Test-AlanAudioTokenFile {
    param([string]$Root = (Get-AlanLauncherRoot))
    $tokenPath = Get-AlanAudioTokenPath -Root $Root
    if (-not (Test-Path -LiteralPath $tokenPath)) { return $false }
    try {
        $token = [System.IO.File]::ReadAllText($tokenPath, [System.Text.Encoding]::UTF8).Trim()
    } catch {
        return $false
    }
    return -not [string]::IsNullOrWhiteSpace($token)
}

# A verified Alan sidecar can still be unusable if its token file was deleted
# or written under a different ALAN_HOME. In that case no client can complete
# the mandatory hello handshake, so the launcher must replace that sidecar
# instead of waiting for a handshake that can never succeed.
function Get-AlanAudioReuseDecision {
    param(
        [AllowNull()][object]$Identity,
        [Parameter(Mandatory = $true)][bool]$TokenPresent,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    if ($null -eq $Identity) { return 'start' }
    if (-not (Test-AlanAudioIdentity -Identity $Identity -Root $Root)) { return 'unrelated' }
    if (-not $TokenPresent) { return 'restart' }
    return 'reuse'
}

# "Alan owns the port" is not enough for TTS. The OmniVoice sidecar is verified
# Alan code, but its measured synthesis time on this box is minutes, not
# seconds; reusing it is what made replies arrive long after they were typed.
function Get-AlanTtsReuseDecision {
    param(
        [AllowNull()][object]$Identity,
        [AllowNull()][object]$ReadyState = $null,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    if ($null -eq $Identity) { return 'start' }
    if (Test-AlanPiperEngineIdentity -Identity $Identity -Root $Root) {
        # A verified Piper process is reusable only while it serves the voice
        # this launcher starts. Otherwise a shortcut relaunch keeps the old,
        # disliked voice and no restart ever picks up the replacement.
        $model = if ($null -eq $ReadyState) { '' } else { [string]$ReadyState.Model }
        if (-not [string]::IsNullOrWhiteSpace($model) -and $model -ne $script:AlanTtsVoice) {
            return 'restart'
        }
        return 'reuse'
    }
    if (Test-AlanOmniVoiceIdentity -Identity $Identity -Root $Root) { return 'restart' }
    return 'unrelated'
}

function Test-AlanWebSocketResponse {
    param(
        [AllowNull()]$Parsed,
        [string]$ExpectType = '',
        [AllowNull()]$ExpectStatus = $null
    )
    if ($null -eq $Parsed) { return $false }
    if (-not [string]::IsNullOrEmpty($ExpectType) -and $Parsed.type -ne $ExpectType) { return $false }
    # [AllowNull()][string] materialises a $null default as ''. Treat an empty
    # string the same as no expectation, otherwise status-less frames such as
    # shutdown.ack are wrongly rejected (which silently broke graceful audio
    # shutdown).
    if (-not [string]::IsNullOrEmpty([string]$ExpectStatus) -and $Parsed.status -ne $ExpectStatus) { return $false }
    return $true
}

function Send-AlanWebSocketJson {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string]$Payload,
        [int]$TimeoutSeconds = 3,
        [string]$ExpectType = '',
        [AllowNull()][string]$ExpectStatus = $null,
        [AllowNull()][string]$HelloToken = $null,
        [string]$Root = (Get-AlanLauncherRoot)
    )

    function Send-AlanSocketFrame {
        param([Parameter(Mandatory = $true)][string]$Text)
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
        $buffer = New-Object 'System.ArraySegment[byte]' -ArgumentList (, $bytes)
        [void]$socket.SendAsync(
            $buffer, [System.Net.WebSockets.WebSocketMessageType]::Text,
            $true, $cts.Token
        ).GetAwaiter().GetResult()
    }

    function Receive-AlanSocketFrame {
        $bytes = New-Object byte[] 8192
        $buffer = New-Object 'System.ArraySegment[byte]' -ArgumentList (, $bytes)
        $result = $socket.ReceiveAsync($buffer, $cts.Token).GetAwaiter().GetResult()
        if ($result.MessageType -eq [System.Net.WebSockets.WebSocketMessageType]::Close) {
            return $null
        }
        $text = [System.Text.Encoding]::UTF8.GetString($bytes, 0, $result.Count)
        return ($text | ConvertFrom-Json)
    }

    $socket = $null
    $cts = $null
    try {
        $socket = New-Object System.Net.WebSockets.ClientWebSocket
        $cts = New-Object System.Threading.CancellationTokenSource(
            [TimeSpan]::FromSeconds($TimeoutSeconds)
        )
        [void]$socket.ConnectAsync(
            [Uri]("ws://127.0.0.1:{0}" -f $Port), $cts.Token
        ).GetAwaiter().GetResult()

        # The sidecar binds authentication to one connection. Any frame after
        # hello must share that connection, including shutdown.
        if (-not [string]::IsNullOrWhiteSpace($HelloToken)) {
            $hello = @{
                type             = 'hello'
                protocol_version = 1
                token            = $HelloToken
                request_id       = 'launcher-hello-' + [guid]::NewGuid().ToString('N')
            } | ConvertTo-Json -Compress
            Send-AlanSocketFrame -Text $hello
            $helloAck = Receive-AlanSocketFrame
            if ($null -eq $helloAck -or $helloAck.type -ne 'hello.ack' -or $helloAck.status -ne 'ok') {
                if ($HelloToken) {
                    Write-AlanLauncherLog -Message 'graceful audio shutdown: hello was not acknowledged' -Level WARN -Root $Root
                }
                return $false
            }
        }

        Send-AlanSocketFrame -Text $Payload
        $parsed = Receive-AlanSocketFrame
        if (-not (Test-AlanWebSocketResponse -Parsed $parsed -ExpectType $ExpectType -ExpectStatus $ExpectStatus)) {
            if ($HelloToken) {
                if ($null -eq $parsed) {
                    Write-AlanLauncherLog -Message 'graceful audio shutdown: no response frame' -Level WARN -Root $Root
                } else {
                    Write-AlanLauncherLog -Message ('graceful audio shutdown: unexpected response type {0}' -f $parsed.type) -Level WARN -Root $Root
                }
            }
            return $false
        }
        return $true
    } catch {
        if ($HelloToken) {
            Write-AlanLauncherLog -Message ('graceful audio shutdown: websocket error {0}' -f $_.Exception.GetType().Name) -Level WARN -Root $Root
        }
        return $false
    } finally {
        if ($null -ne $cts) { $cts.Dispose() }
        if ($null -ne $socket) { $socket.Dispose() }
    }
}

function Test-AlanAudioReady {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][int]$TimeoutSeconds,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $tokenPath = Get-AlanAudioTokenPath -Root $Root
    while ((Get-Date) -lt $deadline -and -not (Test-AlanCancelRequested)) {
        $identity = Get-AlanServiceIdentityForPort -Port $Port -Root $Root
        # Never send the local token to a process that is not the verified sidecar.
        if ((Test-AlanAudioIdentity -Identity $identity -Root $Root) -and (Test-Path -LiteralPath $tokenPath)) {
            $token = [System.IO.File]::ReadAllText($tokenPath, [System.Text.Encoding]::UTF8).Trim()
            if (-not [string]::IsNullOrWhiteSpace($token)) {
                $payload = @{
                    type             = 'hello'
                    protocol_version = 1
                    token            = $token
                    request_id       = 'launcher-' + [guid]::NewGuid().ToString('N')
                } | ConvertTo-Json -Compress
                if (Send-AlanWebSocketJson -Port $Port -Payload $payload -ExpectType 'hello.ack' -ExpectStatus 'ok') {
                    return $true
                }
            }
        }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

function Get-AlanPiperReadyState {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][int]$TimeoutSeconds
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline -and -not (Test-AlanCancelRequested)) {
        try {
            $response = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/ready" -f $Port) -TimeoutSec 3
            if ($response.status -eq 'ok') {
                return [pscustomobject]@{
                    Model       = [string]$response.model
                    ModelLoaded = [bool]$response.model_loaded
                }
            }
        } catch {
            # Not listening yet, or the model is still loading. Retry.
        }
        Start-Sleep -Milliseconds 250
    }
    return $null
}

function Test-AlanPiperReady {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][int]$TimeoutSeconds
    )
    $state = Get-AlanPiperReadyState -Port $Port -TimeoutSeconds $TimeoutSeconds
    return ($null -ne $state -and $state.ModelLoaded)
}

function Start-AlanAudioService {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][IntPtr]$Job,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $scriptPath = Join-Path $Root 'scripts\audio-serve.ps1'
    $python = Join-Path $Root 'env\audio\python\python.exe'
    if (-not (Test-Path -LiteralPath $scriptPath)) { throw "audio launcher not found: $scriptPath" }
    if (-not (Test-Path -LiteralPath $python)) { throw "audio interpreter not found: $python" }

    $logDir = Join-Path $Root 'data\logs'
    if (-not (Test-Path -LiteralPath $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
    $stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
    $out = Join-Path $logDir "alan-launcher-audio-$stamp.out.log"
    $err = Join-Path $logDir "alan-launcher-audio-$stamp.err.log"
    $powershellPath = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $arguments = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
        '-File', ('"{0}"' -f $scriptPath), '-Port', ([string]$Port)
    )

    $proc = Start-Process -FilePath $powershellPath -ArgumentList $arguments -WorkingDirectory $Root -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
    Add-AlanProcessToJob -Job $Job -ProcessId $proc.Id
    $identity = Get-AlanProcessIdentity -ProcessId $proc.Id
    if ($null -eq $identity) { throw 'audio launcher exited before it could be identified' }
    return New-AlanManagedRecord -Kind 'audio-wrapper' -CleanupOrder 1 -Process $proc -Identity $identity
}

function Start-AlanPiperService {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][IntPtr]$Job,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $python = Join-Path $Root 'env\tts\python\python.exe'
    $scriptPath = Join-Path $Root 'src\tts_server_piper.py'
    $model = Join-Path $Root ('data\tts\piper\{0}.onnx' -f $script:AlanTtsVoice)
    if (-not (Test-Path -LiteralPath $python)) { throw "Piper interpreter not found: $python" }
    if (-not (Test-Path -LiteralPath $scriptPath)) { throw "Piper server not found: $scriptPath" }
    if (-not (Test-Path -LiteralPath $model)) { throw "Piper model not found: $model" }

    $logDir = Join-Path $Root 'data\logs'
    if (-not (Test-Path -LiteralPath $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
    $stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
    $out = Join-Path $logDir "alan-launcher-piper-$stamp.out.log"
    $err = Join-Path $logDir "alan-launcher-piper-$stamp.err.log"

    $old = @{}
    $values = @{
        TTS_HOST         = '127.0.0.1'
        TTS_PORT         = [string]$Port
        TTS_VOICE        = $script:AlanTtsVoice
        TTS_VOICES_DIR   = (Join-Path $Root 'data\tts\piper')
        TTS_LENGTH_SCALE = $script:AlanTtsLengthScale
        TTS_NOISE_SCALE  = $script:AlanTtsNoiseScale
        TTS_NOISE_W_SCALE = $script:AlanTtsNoiseWidth
    }
    try {
        foreach ($key in $values.Keys) {
            $old[$key] = [Environment]::GetEnvironmentVariable($key)
            [Environment]::SetEnvironmentVariable($key, [string]$values[$key])
        }
        $proc = Start-Process -FilePath $python -ArgumentList @('-u', ('"{0}"' -f $scriptPath)) -WorkingDirectory $Root -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
    } finally {
        foreach ($key in $old.Keys) {
            [Environment]::SetEnvironmentVariable($key, $old[$key])
        }
    }

    Add-AlanProcessToJob -Job $Job -ProcessId $proc.Id
    $identity = Get-AlanProcessIdentity -ProcessId $proc.Id
    if ($null -eq $identity) { throw 'Piper exited before it could be identified' }
    return New-AlanManagedRecord -Kind 'piper' -CleanupOrder 2 -Process $proc -Identity $identity -Graceful 'none'
}

function Start-AlanDesktopProcess {
    param(
        [Parameter(Mandatory = $true)][IntPtr]$Job,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $python = Join-Path $Root '.venv\Scripts\python.exe'
    $scriptPath = Join-Path $Root 'run_desktop_neon.py'
    if (-not (Test-Path -LiteralPath $python)) { throw "Alan interpreter not found: $python" }
    if (-not (Test-Path -LiteralPath $scriptPath)) { throw "Alan desktop script not found: $scriptPath" }

    $old = [Environment]::GetEnvironmentVariable('ALAN_DESKTOP_SERVICES_EXTERNAL')
    try {
        # The launcher owns the sidecars. Alan must not start a second audio
        # service or stop a service it did not start.
        [Environment]::SetEnvironmentVariable('ALAN_DESKTOP_SERVICES_EXTERNAL', '1')
        $proc = Start-Process -FilePath $python -ArgumentList @(('"{0}"' -f $scriptPath)) -WorkingDirectory $Root -PassThru
    } finally {
        [Environment]::SetEnvironmentVariable('ALAN_DESKTOP_SERVICES_EXTERNAL', $old)
    }

    Add-AlanProcessToJob -Job $Job -ProcessId $proc.Id
    $identity = Get-AlanProcessIdentity -ProcessId $proc.Id
    if ($null -eq $identity) { throw 'Alan desktop exited before it could be identified' }
    return New-AlanManagedRecord -Kind 'alan' -CleanupOrder 4 -Process $proc -Identity $identity -Graceful 'window'
}

function Send-AlanAudioShutdown {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $tokenPath = Get-AlanAudioTokenPath -Root $Root
    if (-not (Test-Path -LiteralPath $tokenPath)) {
        Write-AlanLauncherLog -Message 'graceful audio shutdown: token file missing' -Level WARN -Root $Root
        return $false
    }
    # Get-NetTCPConnection can briefly omit a live listener (observed during
    # live shutdown). Retry a bounded number of times so a transient inspection
    # miss does not skip the graceful path, without weakening identity checks.
    $identity = $null
    for ($attempt = 0; $attempt -lt 6; $attempt++) {
        $candidate = Get-AlanServiceIdentityForPort -Port $Port -Root $Root
        if (Test-AlanAudioIdentity -Identity $candidate -Root $Root) {
            $identity = $candidate
            break
        }
        Start-Sleep -Milliseconds 250
    }
    if ($null -eq $identity) {
        Write-AlanLauncherLog -Message 'graceful audio shutdown: port owner is not a verified audio sidecar' -Level WARN -Root $Root
        return $false
    }
    $token = [System.IO.File]::ReadAllText($tokenPath, [System.Text.Encoding]::UTF8).Trim()
    if ([string]::IsNullOrWhiteSpace($token)) {
        Write-AlanLauncherLog -Message 'graceful audio shutdown: token file is empty' -Level WARN -Root $Root
        return $false
    }
    $payload = @{
        type       = 'shutdown'
        token      = $token
        request_id = 'launcher-shutdown-' + [guid]::NewGuid().ToString('N')
    } | ConvertTo-Json -Compress
    return Send-AlanWebSocketJson -Port $Port -Payload $payload -ExpectType 'shutdown.ack' -HelloToken $token
}

function Stop-AlanManagedProcess {
    param(
        [Parameter(Mandatory = $true)][object]$Record,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    $name = '{0} pid={1}' -f $Record.Kind, $Record.Identity.ProcessId
    if ((Get-AlanShutdownDecision -Owned $Record.Owned) -ne 'stop') {
        Write-AlanLauncherLog -Message ("skip {0}: not owned by this launcher" -f $name) -Root $Root
        return
    }

    $current = Get-AlanProcessIdentity -ProcessId $Record.Identity.ProcessId
    if (-not (Test-AlanProcessIdentityMatch -Expected $Record.Identity -Actual $current)) {
        Write-AlanLauncherLog -Message ("skip {0}: identity no longer matches" -f $name) -Root $Root
        return
    }

    if ($Record.Graceful -eq 'audio') {
        if (Send-AlanAudioShutdown -Port $Record.Port -Root $Root) {
            Write-AlanLauncherLog -Message ("graceful shutdown accepted by {0}" -f $name) -Root $Root
            Start-Sleep -Milliseconds 750
        } else {
            Write-AlanLauncherLog -Message ("graceful shutdown unavailable for {0}" -f $name) -Level WARN -Root $Root
        }
    }

    $proc = Get-Process -Id $Record.Identity.ProcessId -ErrorAction SilentlyContinue
    if ($null -ne $proc) {
        try { $proc.CloseMainWindow() | Out-Null } catch { }
        $exited = $false
        try { $exited = $proc.WaitForExit(4000) } catch { $exited = $true }
        if (-not $exited) {
            try {
                Stop-Process -Id $Record.Identity.ProcessId -Force -ErrorAction Stop
                $exited = $proc.WaitForExit(5000)
            } catch {
                $exited = ($null -eq (Get-Process -Id $Record.Identity.ProcessId -ErrorAction SilentlyContinue))
            }
        }
    }

    $after = Get-AlanProcessIdentity -ProcessId $Record.Identity.ProcessId
    if (Test-AlanProcessIdentityMatch -Expected $Record.Identity -Actual $after) {
        Write-AlanLauncherLog -Message ("FAILED to stop {0}" -f $name) -Level ERROR -Root $Root
    } else {
        Write-AlanLauncherLog -Message ("stopped {0}" -f $name) -Root $Root
    }
}

function Stop-AlanStaleAudioService {
    param(
        [Parameter(Mandatory = $true)][object]$Identity,
        [Parameter(Mandatory = $true)][int]$Port,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    # Recheck the port owner immediately before stopping it. A PID alone is
    # never sufficient authority to terminate a process.
    $current = Get-AlanServiceIdentityForPort -Port $Port -Root $Root
    if (-not (Test-AlanProcessIdentityMatch -Expected $Identity -Actual $current)) {
        throw 'stale audio sidecar identity changed before replacement'
    }
    if (-not (Test-AlanAudioIdentity -Identity $current -Root $Root)) {
        throw 'refusing to replace audio port owner that is no longer a verified sidecar'
    }
    $record = New-AlanManagedRecord -Kind 'audio-sidecar-stale' -CleanupOrder 3 -Process $null -Identity $current
    Stop-AlanManagedProcess -Record $record -Root $Root
    $after = Get-AlanServiceIdentityForPort -Port $Port -Root $Root
    if ($null -ne $after) {
        throw ("stale audio sidecar still owns port {0} after replacement stop" -f $Port)
    }
}

function Stop-AlanStaleTtsService {
    param(
        [Parameter(Mandatory = $true)][object]$Identity,
        [Parameter(Mandatory = $true)][int]$Port,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    # Same rule as the audio sidecar: recheck identity, and stop only the exact
    # verified Alan TTS process that is being replaced (slow OmniVoice or a
    # Piper instance still holding the previous voice).
    $current = Get-AlanServiceIdentityForPort -Port $Port -Root $Root
    if (-not (Test-AlanProcessIdentityMatch -Expected $Identity -Actual $current)) {
        throw 'stale TTS sidecar identity changed before replacement'
    }
    if (-not (Test-AlanOmniVoiceIdentity -Identity $current -Root $Root) -and
        -not (Test-AlanPiperEngineIdentity -Identity $current -Root $Root)) {
        throw 'refusing to replace TTS port owner that is no longer a verified Alan sidecar'
    }
    $record = New-AlanManagedRecord -Kind 'piper-stale' -CleanupOrder 2 -Process $null -Identity $current
    Stop-AlanManagedProcess -Record $record -Root $Root
    $after = Get-AlanServiceIdentityForPort -Port $Port -Root $Root
    if ($null -ne $after) {
        throw ("stale TTS sidecar still owns port {0} after replacement stop" -f $Port)
    }
}

function Stop-AlanManagedRecords {
    param(
        [Parameter(Mandatory = $true)][object[]]$Records,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    foreach ($record in @($Records | Sort-Object -Property CleanupOrder -Descending)) {
        Stop-AlanManagedProcess -Record $record -Root $Root
    }
}

function Test-AlanManagedRecordRunning {
    param([Parameter(Mandatory = $true)][object]$Record)
    $current = Get-AlanProcessIdentity -ProcessId $Record.Identity.ProcessId
    return (Test-AlanProcessIdentityMatch -Expected $Record.Identity -Actual $current)
}

function Assert-AlanPortsReleased {
    param(
        [Parameter(Mandatory = $true)][int[]]$Ports,
        [Parameter(Mandatory = $true)][object[]]$Records,
        [string]$Root = (Get-AlanLauncherRoot)
    )
    foreach ($port in $Ports) {
        $owner = Get-AlanServiceIdentityForPort -Port $port -Root $Root
        if ($null -eq $owner) {
            Write-AlanLauncherLog -Message ("port {0} has no listener after cleanup" -f $port) -Root $Root
            continue
        }
        $stillOurs = @(
            $Records | Where-Object {
                $null -ne $owner -and
                [int]$owner.ProcessId -eq [int]$_.Identity.ProcessId -and
                (Test-AlanProcessIdentityMatch -Expected $_.Identity -Actual $owner)
            }
        )
        if ($stillOurs.Count -gt 0) {
            Write-AlanLauncherLog -Message ("port {0} still owned by a launched process" -f $port) -Level ERROR -Root $Root
        } else {
            Write-AlanLauncherLog -Message ("port {0} not owned by this launcher after cleanup" -f $port) -Root $Root
        }
    }
}

function Register-AlanCancelHandler {
    if (-not ('AlanLauncherCancelHook' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
public static class AlanLauncherCancelHook {
    private static bool registered;
    private static bool requested;
    public static bool Requested { get { return requested; } }
    public static void Reset() { requested = false; }
    public static void Register() {
        if (!registered) {
            Console.CancelKeyPress += (sender, e) => {
                requested = true;
                e.Cancel = true;
            };
            registered = true;
        }
    }
}
'@
    }
    [AlanLauncherCancelHook]::Reset()
    [AlanLauncherCancelHook]::Register()
}

function Test-AlanCancelRequested {
    if ('AlanLauncherCancelHook' -as [type]) {
        return [AlanLauncherCancelHook]::Requested
    }
    return [bool]$script:AlanCancelRequested
}

function Invoke-AlanDesktopLauncher {
    param(
        [switch]$SkipSingleton,
        [int]$AudioPort = 8183,
        [int]$PiperPort = 8182,
        [int]$ReadyTimeoutSeconds = 120
    )

    $root = Get-AlanLauncherRoot
    Write-AlanLauncherLog -Message ("launcher start pid={0}" -f $PID) -Root $root

    $mutex = $null
    $createdNew = $false
    if (-not $SkipSingleton) {
        try {
            $mutex = [System.Threading.Mutex]::new(
                $true, 'Local\AlanDesktopLauncher', [ref]$createdNew
            )
        } catch [System.Threading.AbandonedMutexException] {
            $createdNew = $true
            $mutex = [System.Threading.Mutex]::new($false, 'Local\AlanDesktopLauncher')
        }
        if (-not $createdNew) {
            Write-AlanLauncherLog -Message 'another launcher owns the singleton mutex; exiting without starting services' -Level WARN -Root $root
            if ($null -ne $mutex) { $mutex.Dispose() }
            return
        }
    }

    $script:AlanCancelRequested = $false
    Register-AlanCancelHandler
    $job = [IntPtr]::Zero
    $managed = @()
    $alanRecord = $null
    $completed = $false

    try {
        $job = New-AlanLauncherJob

        $audioIdentity = Get-AlanServiceIdentityForPort -Port $AudioPort -Root $root
        $piperIdentity = Get-AlanServiceIdentityForPort -Port $PiperPort -Root $root
        $plan = Get-AlanLauncherPlan -AudioIdentity $audioIdentity -PiperIdentity $piperIdentity -Root $root
        Write-AlanLauncherLog -Message ("port plan: {0}" -f $plan.Reason) -Root $root
        if (-not $plan.Safe) { throw ("unsafe service ownership: " + $plan.Reason) }

        $audioDecision = Get-AlanAudioReuseDecision `
            -Identity $audioIdentity `
            -TokenPresent (Test-AlanAudioTokenFile -Root $root) `
            -Root $root
        if ($audioDecision -eq 'restart') {
            Write-AlanLauncherLog -Message ("replacing unusable Audio I/O sidecar pid={0}: auth token file missing or empty" -f $audioIdentity.ProcessId) -Root $root
            Stop-AlanStaleAudioService -Identity $audioIdentity -Port $AudioPort -Root $root
        }

        if ($audioDecision -ne 'reuse') {
            Write-AlanLauncherLog -Message 'starting Audio I/O sidecar' -Root $root
            $wrapper = Start-AlanAudioService -Port $AudioPort -Job $job -Root $root
            $managed += $wrapper
            if (-not (Test-AlanAudioReady -Port $AudioPort -TimeoutSeconds 60 -Root $root)) {
                throw 'Audio I/O sidecar did not become ready'
            }
            $childIdentity = Get-AlanServiceIdentityForPort -Port $AudioPort -Root $root
            if (-not (Test-AlanAudioIdentity -Identity $childIdentity -Root $root)) {
                throw 'Audio I/O listener could not be identified as the sidecar this launcher started'
            }
            $managed += (New-AlanManagedRecord -Kind 'audio-sidecar' -CleanupOrder 3 -Process $null -Identity $childIdentity -Graceful 'audio' |
                Add-Member -NotePropertyName Port -NotePropertyValue $AudioPort -PassThru)
            Write-AlanLauncherLog -Message ("audio ready pid={0}" -f $childIdentity.ProcessId) -Root $root
        } else {
            if (-not (Test-AlanAudioReady -Port $AudioPort -TimeoutSeconds 30 -Root $root)) {
                throw 'existing Audio I/O service did not pass the hello handshake'
            }
            Write-AlanLauncherLog -Message ("reusing audio pid={0}" -f $audioIdentity.ProcessId) -Root $root
        }

        $piperReadyState = $null
        if ($null -ne $piperIdentity -and (Test-AlanPiperEngineIdentity -Identity $piperIdentity -Root $root)) {
            # Short probe: enough to learn the current voice, not enough to
            # compete with the full readiness wait after a fresh start.
            $piperReadyState = Get-AlanPiperReadyState -Port $PiperPort -TimeoutSeconds 5
        }
        $ttsDecision = Get-AlanTtsReuseDecision `
            -Identity $piperIdentity `
            -ReadyState $piperReadyState `
            -Root $root
        if ($ttsDecision -eq 'restart') {
            Write-AlanLauncherLog -Message ("replacing unusable TTS pid={0} with Piper voice {1}" -f $piperIdentity.ProcessId, $script:AlanTtsVoice) -Root $root
            Stop-AlanStaleTtsService -Identity $piperIdentity -Port $PiperPort -Root $root
            $ttsDecision = 'start'
        }
        if ($ttsDecision -eq 'start') {
            Write-AlanLauncherLog -Message 'starting Piper TTS' -Root $root
            $piper = Start-AlanPiperService -Port $PiperPort -Job $job -Root $root
            $managed += $piper
            if (-not (Test-AlanPiperReady -Port $PiperPort -TimeoutSeconds $ReadyTimeoutSeconds)) {
                throw 'Piper TTS did not become ready'
            }
            $piperOwner = Get-AlanServiceIdentityForPort -Port $PiperPort -Root $root
            if ($null -eq $piperOwner -or [int]$piperOwner.ProcessId -ne [int]$piper.Identity.ProcessId) {
                throw 'Piper port is not owned by the process this launcher started'
            }
            Write-AlanLauncherLog -Message ("piper ready pid={0}" -f $piper.Identity.ProcessId) -Root $root
        } elseif ($ttsDecision -eq 'reuse') {
            if (-not (Test-AlanPiperReady -Port $PiperPort -TimeoutSeconds 30)) {
                throw 'existing Piper service did not report a loaded model'
            }
            Write-AlanLauncherLog -Message ("reusing piper pid={0}" -f $piperIdentity.ProcessId) -Root $root
        } else {
            throw ("unsafe TTS service ownership: {0}" -f $plan.Reason)
        }

        Write-AlanLauncherLog -Message 'launching Alan desktop' -Root $root
        $alanRecord = Start-AlanDesktopProcess -Job $job -Root $root
        Write-AlanLauncherLog -Message ("alan desktop pid={0}" -f $alanRecord.Identity.ProcessId) -Root $root

        while (-not (Test-AlanCancelRequested)) {
            foreach ($record in @($managed)) {
                if (-not (Test-AlanManagedRecordRunning -Record $record)) {
                    throw ("managed service exited unexpectedly: {0} pid={1}" -f $record.Kind, $record.Identity.ProcessId)
                }
            }
            if (-not (Test-AlanManagedRecordRunning -Record $alanRecord)) {
                $exitCode = $null
                try {
                    if ($null -ne $alanRecord.Process -and $alanRecord.Process.HasExited) {
                        $exitCode = $alanRecord.Process.ExitCode
                    }
                } catch { }
                Write-AlanLauncherLog -Message ("alan desktop exited code={0}" -f $exitCode) -Root $root
                $completed = $true
                break
            }
            Start-Sleep -Milliseconds 500
        }
        if ((Test-AlanCancelRequested) -and -not $completed) {
            throw 'launcher interrupted; cleaning up services it started'
        }
    } catch {
        $completed = $false
        $message = $_.Exception.Message
        Write-AlanLauncherLog -Message ("launch failure: {0}" -f $message) -Level ERROR -Root $root
        [Console]::Error.WriteLine("Alan launcher: $message")
    } finally {
        $all = @($managed)
        if ($null -ne $alanRecord) { $all += $alanRecord }
        if ($all.Count -gt 0) {
            Write-AlanLauncherLog -Message 'cleanup: stopping processes owned by this launcher' -Root $root
            Stop-AlanManagedRecords -Records $all -Root $root
            Assert-AlanPortsReleased -Ports @($AudioPort, $PiperPort) -Records $all -Root $root
        }
        Close-AlanLauncherJob -Job $job
        Write-AlanLauncherLog -Message 'launcher exit' -Root $root
        if ($null -ne $mutex) {
            try { $mutex.ReleaseMutex() } catch { }
            $mutex.Dispose()
        }
    }

    return $completed
}

if (-not $LibraryOnly) {
    if (-not (Invoke-AlanDesktopLauncher -SkipSingleton:$SkipSingleton -AudioPort $AudioPort -PiperPort $PiperPort -ReadyTimeoutSeconds $ReadyTimeoutSeconds)) {
        exit 1
    }
}
