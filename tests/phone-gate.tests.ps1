# Focused tests for the protected phone gate lifecycle (PowerShell 5.1 / Pester 3.x).
# These are pure-logic tests: they never touch the device, PhoneBox, Iriun or the
# shared ADB server. Run with: Invoke-Pester .\tests\phone-gate.tests.ps1

$gatePath = Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts\phone-gate.ps1'
. $gatePath -LibraryMode -Serial 'QCAENF75C65P8SPB'

$script:ValidChildCmd = '"adb" "-s" "QCAENF75C65P8SPB" "shell" "CLASSPATH=/data/local/tmp/scrcpy-server.jar" "app_process" "/" "com.genymobile.scrcpy.Server" "4.1" "scid=298638eb" "log_level=info" "audio=false" "stay_awake=true" "new_display=" "vd_destroy_content=false"'
$script:SharedAdbCmd  = 'adb -L tcp:5037 fork-server server --reply-fd 604'
$script:HostCmd       = 'C:\Users\joshi\tools\scrcpy\extract\scrcpy-win64-v4.1\scrcpy.exe --serial QCAENF75C65P8SPB --new-display --no-audio --stay-awake --no-vd-destroy-content'
$script:CreatedTicks  = ([datetime]'2026-11-23T12:08:31').Ticks

function New-FakeProcess {
    param([int]$Id, [string]$Name, [string]$CommandLine, [int]$PPID,
          [long]$Ticks, [int]$WindowHandle = 0)
    [pscustomobject]@{
        ProcessId        = $Id
        Name             = $Name
        CommandLine      = $CommandLine
        ParentProcessId  = $PPID
        CreationDate     = [datetime]::new($Ticks)
        MainWindowHandle = [IntPtr]$WindowHandle
    }
}

function New-FakeSession {
    [pscustomobject]@{
        serial                  = 'QCAENF75C65P8SPB'
        model                   = 'CPH1938'
        android                 = '11'
        scid                    = '298638eb'
        scrcpy_pid              = 7716
        scrcpy_created_ticks    = $script:CreatedTicks
        adb_child_pid           = 14400
        adb_child_ppid          = 7716
        adb_child_created_ticks = $script:CreatedTicks
        hidden_display          = 8
        shared_adb_server_pid   = 15204
        opened_at               = '2026-11-23T12:08:31+00:00'
        lifecycle_status        = 'open'
    }
}

Describe 'phone-gate v2 - process-tree ownership and strict matching' {
    Context 'process-tree ownership' {
        It 'accepts the recorded host and ADB child context' {
            $s = New-FakeSession
            $hostProc = New-FakeProcess -Id 7716 -Name 'scrcpy.exe' -CommandLine $script:HostCmd -PPID 1234 -Ticks $script:CreatedTicks
            $child = New-FakeProcess -Id 14400 -Name 'adb.exe' -CommandLine $script:ValidChildCmd -PPID 7716 -Ticks $script:CreatedTicks
            (Test-ProcessMatchesContext $hostProc 'scrcpy' $s) | Should Be $true
            (Test-ProcessMatchesContext $child 'adb-child' $s) | Should Be $true
        }
    }

    Context 'strict ADB child command-line matching' {
        It 'accepts the exact scrcpy 4.1 server command line' {
            (Test-ScrcpyServerAdbCommandLine $script:ValidChildCmd 'QCAENF75C65P8SPB' '298638eb') | Should Be $true
        }
        It 'rejects missing shell/app_process/server tokens' {
            $bad = $script:ValidChildCmd.Replace('"shell" ', '')
            (Test-ScrcpyServerAdbCommandLine $bad 'QCAENF75C65P8SPB' '298638eb') | Should Be $false
        }
        It 'rejects a different serial' {
            (Test-ScrcpyServerAdbCommandLine $script:ValidChildCmd 'OTHERSERIAL123' '298638eb') | Should Be $false
        }
    }

    Context 'shared ADB server exclusion' {
        It 'rejects the pre-existing fork-server process' {
            (Test-ScrcpyServerAdbCommandLine $script:SharedAdbCmd 'QCAENF75C65P8SPB' '298638eb') | Should Be $false
        }
        It 'rejects kill-server style command lines' {
            $bad = $script:ValidChildCmd + ' kill-server'
            (Test-ScrcpyServerAdbCommandLine $bad 'QCAENF75C65P8SPB' '298638eb') | Should Be $false
        }
    }

    Context 'PID reuse protection' {
        It 'accepts sub-microsecond tick rounding between Get-Process and WMI' {
            $s = New-FakeSession
            $s.adb_child_created_ticks = $script:CreatedTicks + 6
            $child = New-FakeProcess -Id 14400 -Name 'adb.exe' -CommandLine $script:ValidChildCmd -PPID 7716 -Ticks $script:CreatedTicks
            (Test-ProcessMatchesContext $child 'adb-child' $s) | Should Be $true
        }
        It 'rejects a reused PID with a creation time a day later' {
            $s = New-FakeSession
            $s.adb_child_created_ticks = $script:CreatedTicks + ([timespan]::FromDays(1).Ticks)
            $child = New-FakeProcess -Id 14400 -Name 'adb.exe' -CommandLine $script:ValidChildCmd -PPID 7716 -Ticks $script:CreatedTicks
            (Test-ProcessMatchesContext $child 'adb-child' $s) | Should Be $false
        }
        It 'rejects a reused PID with wrong creation ticks' {
            $s = New-FakeSession
            $reused = New-FakeProcess -Id 14400 -Name 'adb.exe' -CommandLine $script:ValidChildCmd -PPID 7716 -Ticks ([datetime]'2020-01-01T00:00:00').Ticks
            (Test-ProcessMatchesContext $reused 'adb-child' $s) | Should Be $false
        }
        It 'rejects a reused PID with wrong parent' {
            $s = New-FakeSession
            $reused = New-FakeProcess -Id 14400 -Name 'adb.exe' -CommandLine $script:ValidChildCmd -PPID 9999 -Ticks $script:CreatedTicks
            (Test-ProcessMatchesContext $reused 'adb-child' $s) | Should Be $false
        }
    }

    Context 'session ID validation' {
        It 'rejects a mismatched scid' {
            (Test-ScrcpyServerAdbCommandLine $script:ValidChildCmd 'QCAENF75C65P8SPB' 'deadbeef') | Should Be $false
        }
        It 'rejects a missing scid when one is required' {
            $noScid = $script:ValidChildCmd.Replace('"scid=298638eb" ', '')
            (Test-ScrcpyServerAdbCommandLine $noScid 'QCAENF75C65P8SPB' '298638eb') | Should Be $false
        }
        It 'extracts the scid from the orphan command line' {
            (Get-ScidFromCommandLine $script:ValidChildCmd) | Should Be '298638eb'
        }
    }
}

Describe 'phone-gate v2 - shutdown paths and state' {
    Context 'graceful shutdown' {
        It 'recognises a scrcpy process with a real window' {
            $p = New-FakeProcess -Id 7716 -Name 'scrcpy.exe' -CommandLine $script:HostCmd -PPID 1234 -Ticks $script:CreatedTicks -WindowHandle 12345
            (Test-GracefulCloseSupported $p) | Should Be $true
        }
        It 'reports no graceful path for a hidden scrcpy' {
            $p = New-FakeProcess -Id 7716 -Name 'scrcpy.exe' -CommandLine $script:HostCmd -PPID 1234 -Ticks $script:CreatedTicks
            (Test-GracefulCloseSupported $p) | Should Be $false
        }
        It 'attempts graceful close before fallback termination' {
            $content = Get-Content $gatePath -Raw
            $graceful = $content.IndexOf('CloseMainWindow')
            $fallback = $content.IndexOf('terminated verified scrcpy ADB child')
            ($graceful -gt -1 -and $fallback -gt $graceful) | Should Be $true
        }
    }

    Context 'fallback cleanup guard' {
        It 'allows fallback only for the strictly verified child' {
            $s = New-FakeSession
            $child = New-FakeProcess -Id 14400 -Name 'adb.exe' -CommandLine $script:ValidChildCmd -PPID 7716 -Ticks $script:CreatedTicks
            (Test-ProcessMatchesContext $child 'adb-child' $s) | Should Be $true
        }
        It 'blocks fallback for the shared ADB server' {
            $s = New-FakeSession
            $shared = New-FakeProcess -Id 15204 -Name 'adb.exe' -CommandLine $script:SharedAdbCmd -PPID 10604 -Ticks $script:CreatedTicks
            (Test-ProcessMatchesContext $shared 'adb-child' $s) | Should Be $false
        }
    }

    Context 'dynamic display discovery' {
        It 'parses an arbitrary positive virtual display id (4)' {
            $dump = 'mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 4, type VIRTUAL, state ON}'
            (Get-ScrcpyDisplayIdFromDump $dump) | Should Be '4'
        }
        It 'parses display id 8 without hardcoding it' {
            $dump = 'mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 8, type VIRTUAL, state ON}'
            (Get-ScrcpyDisplayIdFromDump $dump) | Should Be '8'
        }
        It 'returns null when no scrcpy display exists' {
            (Get-ScrcpyDisplayIdFromDump 'DisplayInfo{"Built-in Screen", displayId 0, type INTERNAL') | Should BeNullOrEmpty
        }
        It 'recognises physical display 0 ON' {
            $dump = 'mBaseDisplayInfo=DisplayInfo{"Built-in Screen", displayId 0, FLAG_SECURE, real 1080 x 2340, rotation 0, state ON, type INTERNAL, uniqueId "local:0", layerStack 0}'
            (Test-PhysicalDisplay0FromDump $dump) | Should Be $true
        }
    }

    Context 'incomplete state retention' {
        It 'keeps incomplete status and diagnostics in state' {
            $s = New-FakeSession
            $o = New-SessionStateObject -Session $s -Status 'incomplete' -Failures @('virtual display still present')
            $o.lifecycle_status | Should Be 'incomplete'
            @($o.last_failures).Count | Should Be 1
            $round = ($o | ConvertTo-Json | ConvertFrom-Json)
            $round.lifecycle_status | Should Be 'incomplete'
        }
    }

    Context 'stale state recovery' {
        It 'detects an orphan by child process alone' {
            (Test-RecoveryNeeded 0 1 '') | Should Be $true
        }
        It 'detects an orphan by display alone' {
            (Test-RecoveryNeeded 0 0 '8') | Should Be $true
        }
        It 'reports nothing to recover for a clean system' {
            (Test-RecoveryNeeded 0 0 '') | Should Be $false
        }
    }
}

Describe 'phone-gate v2 - cleanup contract' {
    Context 'successful cleanup' {
        It 'reports no failures when all conditions pass' {
            $f = @(Get-CleanupFailures -IdentityOk $true -HostAbsent $true -ChildAbsent $true `
                -ServerAbsent $true -DisplayAbsent $true -PhysicalOk $true `
                -SharedAdbOk $true -PhoneBoxOk $true -IriunOk $true)
            $f.Count | Should Be 0
        }
    }

    Context 'failed cleanup' {
        It 'reports each failed condition' {
            $f = @(Get-CleanupFailures -IdentityOk $true -HostAbsent $false -ChildAbsent $false `
                -ServerAbsent $true -DisplayAbsent $false -PhysicalOk $true `
                -SharedAdbOk $true -PhoneBoxOk $true -IriunOk $true)
            $f.Count | Should Be 3
            ($f -join '; ') | Should Match 'scrcpy.exe'
            ($f -join '; ') | Should Match 'virtual display'
        }
    }

    Context 'wrong serial/model rejection' {
        It 'accepts the pinned identity' {
            (Test-DeviceIdentityValues 'device' 'CPH1938' '11') | Should Be $true
        }
        It 'rejects a different model' {
            (Test-DeviceIdentityValues 'device' 'OTHERMODEL' '11') | Should Be $false
        }
        It 'rejects a non-device state' {
            (Test-DeviceIdentityValues 'offline' 'CPH1938' '11') | Should Be $false
        }
    }

    Context 'PhoneBox and Iriun preservation' {
        It 'fails the contract if PhoneBox disappeared' {
            $f = @(Get-CleanupFailures -IdentityOk $true -HostAbsent $true -ChildAbsent $true `
                -ServerAbsent $true -DisplayAbsent $true -PhysicalOk $true `
                -SharedAdbOk $true -PhoneBoxOk $false -IriunOk $true)
            ($f -join '; ') | Should Match 'PhoneBox'
        }
        It 'fails the contract if Iriun disappeared' {
            $f = @(Get-CleanupFailures -IdentityOk $true -HostAbsent $true -ChildAbsent $true `
                -ServerAbsent $true -DisplayAbsent $true -PhysicalOk $true `
                -SharedAdbOk $true -PhoneBoxOk $true -IriunOk $false)
            ($f -join '; ') | Should Match 'Iriun'
        }
    }

    Context 'idempotent close behaviour' {
        It 'does nothing when no owned process and no display remain' {
            (Test-RecoveryNeeded 0 0 $null) | Should Be $false
        }
    }
}

Describe 'phone-gate v2 - device-side session detection' {
    Context 'ps -A parser' {
        It 'parses app_process PIDs from the real Android ps -A column layout' {
            $dump = @'
shell          6927  23934 2124664   2744 SyS_rt_sigsuspend   0 S sh
shell          6929   6927 4650964 136060 futex_wait_queue_me 0 S app_process
shell          6948   6929 4455156 126996 pipe_read           0 S app_process
shell         10778  23934 2127208   3396 0                   0 R ps
'@
            $pids = @(Get-AppProcessPidsFromPsDump $dump)
            $pids.Count | Should Be 2
            ($pids -join ',') | Should Be '6929,6948'
        }
        It 'ignores the truncated custom ps -o output' {
            $dump = @'
   PID   PPID STAT  WCHAN  CMD
  6929   6927 S     futex_wait_queue_me main
  6948   6929 Ss    pipe_read main
'@
            @(Get-AppProcessPidsFromPsDump $dump).Count | Should Be 0
        }
    }
}
