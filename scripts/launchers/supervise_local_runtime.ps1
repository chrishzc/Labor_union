#requires -Version 5.1
# File: supervise_local_runtime.ps1
# Description: Owns local Windows runtime identities, readiness checks, and scoped cleanup.
<#
.SYNOPSIS
  Own and supervise the Windows local development runtime.

.DESCRIPTION
  This is deliberately a small process supervisor. It starts each service as
  a direct child, waits for the two HTTP endpoints, reports JSON-line runtime
  events, and recovers owned production remote children after full startup.
  Cleanup is limited to immutable
  PID/start-time identities created or discovered by this invocation.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectRoot,

    [Parameter(Mandatory = $true)]
    [string]$PythonPath,

    [int]$ApiPort = 8000,
    [int]$ReactPort = 5173,

    [switch]$DryRun,
    [switch]$StopRuntime,
    [string]$FrontendArtifact,
    [string]$AdoptFrontendState
)

$ErrorActionPreference = "Stop"
$script:Owned = [System.Collections.Generic.List[object]]::new()
$script:IdentityRegistry = [System.Collections.Generic.List[object]]::new()
$script:ExitCode = 0
$script:Stopping = $false
$script:StopRequested = $false
$script:CleanupSucceeded = $false
$script:RunId = [guid]::NewGuid().ToString("N")
$script:RunStartedAt = (Get-Date).ToUniversalTime()
$script:BusinessTimeZone = [System.TimeZoneInfo]::FindSystemTimeZoneById('Taipei Standard Time')
$script:CleanupUnknown = $false
$script:ReactContainerName = $null
$script:UnknownRootPids = [System.Collections.Generic.List[int]]::new()
$script:SkipRuntimeCleanup = $false
$script:RemoteFrontendControlEnabled = $false
$script:RecoveryRoles = [ordered]@{}
$script:CaptureRecoveryCommands = $false
$script:RecoveryEnabled = $false
$script:RecoveryClock = [Diagnostics.Stopwatch]::StartNew()
$script:RecoveryDelays = @(5, 15, 30)

. (Join-Path $PSScriptRoot 'windows_frontend_control.ps1')

function Get-RootStartTime {
    $root = @($script:Owned | Select-Object -First 1)
    if ($root.Count -eq 0) { return $null }
    return ([datetime]$root[0].StartTime).ToUniversalTime().ToString("o")
}

function Write-RuntimeEvent {
    param(
        [Parameter(Mandatory = $true)][string]$Event,
        [string]$Label,
        [int]$ProcessId = 0,
        [int]$Code = 0,
        [string]$Detail,
        [int[]]$StoppedPids,
        [int[]]$SkippedPids,
        [int[]]$FailedPids,
        [int[]]$UnknownPids,
        [hashtable]$ChildExitCodes
    )
    $eventTime = [DateTimeOffset]::UtcNow
    $payload = [ordered]@{
        schema = "local-runtime-supervision.v1"
        event = $Event
        run_id = $script:RunId
        timestamp_utc = $eventTime.UtcDateTime.ToString("o")
        timestamp_taipei = [System.TimeZoneInfo]::ConvertTime($eventTime, $script:BusinessTimeZone).ToString("o")
        run_started_at_utc = $script:RunStartedAt.ToString("o")
        root_start_time = Get-RootStartTime
        label = $Label
        pid = if ($ProcessId) { $ProcessId } else { $null }
        exit_code = if ($Code -ne 0) { $Code } else { $null }
        child_exit_codes = if ($null -ne $ChildExitCodes) { $ChildExitCodes } else { @{} }
        stopped_pids = if ($null -ne $StoppedPids) { @($StoppedPids) } else { @() }
        skipped_pids = if ($null -ne $SkippedPids) { @($SkippedPids) } else { @() }
        failed_pids = if ($null -ne $FailedPids) { @($FailedPids) } else { @() }
        unknown_pids = if ($null -ne $UnknownPids) { @($UnknownPids) } else { @() }
        detail = if ($Detail) { $Detail } else { $null }
    }
    # The prefix makes the evidence machine-readable without hiding it from a
    # developer watching the launcher console.
    Write-Host ("RUNTIME_EVENT " + ($payload | ConvertTo-Json -Compress))
}

function Initialize-InternalServiceSharedKey {
    $configured = [Environment]::GetEnvironmentVariable(
        "INTERNAL_SERVICE_SHARED_KEY",
        [EnvironmentVariableTarget]::Process
    )
    if ([string]::IsNullOrWhiteSpace($configured)) {
        $dotenv = Join-Path $ProjectRoot ".env"
        if (Test-Path -LiteralPath $dotenv -PathType Leaf) {
            foreach ($line in @(Get-Content -LiteralPath $dotenv -ErrorAction Stop)) {
                if ($line -match '^\s*INTERNAL_SERVICE_SHARED_KEY\s*=\s*(.*?)\s*$') {
                    $configured = $Matches[1].Trim().Trim('"').Trim("'")
                }
            }
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($configured)) {
        if ($configured.Trim().Length -lt 32) {
            throw "INTERNAL_SERVICE_SHARED_KEY must contain at least 32 characters"
        }
        $env:INTERNAL_SERVICE_SHARED_KEY = $configured.Trim()
        return
    }

    $bytes = New-Object byte[] 32
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $random.GetBytes($bytes)
    }
    finally {
        $random.Dispose()
    }
    $env:INTERNAL_SERVICE_SHARED_KEY = [Convert]::ToBase64String($bytes)
}

function Assert-PrivateApiAuthentication {
    param([switch]$ForRecovery)
    if ($ForRecovery) {
        & $PythonPath -c "from infrastructure.http.private_operations_client import PrivateOperationsClient; PrivateOperationsClient('runtime-supervisor', timeout_seconds=5).check()"
    }
    else {
        & $PythonPath -c "from infrastructure.http.private_operations_client import PrivateOperationsClient; PrivateOperationsClient('runtime-supervisor').check()"
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Private API authentication handshake failed with exit code $LASTEXITCODE"
    }
    Write-RuntimeEvent -Event "ready" -Label "Private API Authentication" -Detail "authenticated no-effect check passed"
}

function Assert-LocalPortAvailable {
    param([Parameter(Mandatory = $true)][int]$Port)
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
    $listener.ExclusiveAddressUse = $true
    try {
        $listener.Start()
    }
    catch {
        throw "Local runtime port 127.0.0.1:$Port is unavailable. Close the existing local service and retry; no existing process was stopped."
    }
    finally {
        $listener.Stop()
    }
}

function Assert-OwnedTcpListener {
    param(
        [Parameter(Mandatory = $true)]$Entry,
        [Parameter(Mandatory = $true)][int]$Port
    )
    Refresh-OwnedIdentityRegistry
    $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
        Where-Object { $_.LocalAddress -in @("127.0.0.1", "0.0.0.0") })
    foreach ($listener in $listeners) {
        foreach ($identity in @($script:IdentityRegistry)) {
            if ($identity.RootPid -ne $Entry.Pid -or $identity.Pid -ne $listener.OwningProcess) { continue }
            $snapshot = Get-ProcessSnapshot -ProcessId $identity.Pid
            if ($snapshot.State -eq "alive" -and (Test-SameProcessIdentity -Entry $identity -Snapshot $snapshot)) {
                return
            }
        }
    }
    throw "$($Entry.Label) readiness belongs to another process on 127.0.0.1:$Port. Close the existing local service and retry; no existing process was stopped."
}

function Get-ProcessSnapshot {
    param([int]$ProcessId)
    try {
        $process = Get-Process -Id $ProcessId -ErrorAction Stop
        $exitCode = $null
        $state = "alive"
        try {
            if ($process.HasExited) {
                try { $exitCode = [int]$process.ExitCode } catch { }
                return [pscustomobject]@{ Id = $ProcessId; State = 'exited'; StartTime = $null; Process = $process; ExitCode = $exitCode; Alive = $false; Error = $null }
            }
        }
        catch {
            return [pscustomobject]@{ Id = $ProcessId; State = "unknown"; StartTime = $null; Process = $process; ExitCode = $null; Alive = $false; Error = $_.Exception.Message }
        }
        try { $startTime = $process.StartTime.ToUniversalTime() }
        catch {
            # A console child may exit between Get-Process and StartTime. A
            # verified exited handle needs no identity and must never be killed.
            try {
                if ($process.HasExited) {
                    return [pscustomobject]@{ Id = $ProcessId; State = 'exited'; StartTime = $null; Process = $process; ExitCode = $null; Alive = $false; Error = $null }
                }
            } catch { }
            return [pscustomobject]@{ Id = $ProcessId; State = "unknown"; StartTime = $null; Process = $process; ExitCode = $exitCode; Alive = $false; Error = $_.Exception.Message }
        }
        return [pscustomobject]@{
            Id = $ProcessId
            State = $state
            StartTime = $startTime
            Process = $process
            ExitCode = $exitCode
            Alive = $state -eq "alive"
            Error = $null
        }
    }
    catch {
        $notFound = $_.FullyQualifiedErrorId -match "NoProcessFoundForGivenId|ProcessNotFound"
        $state = if ($notFound) { "exited" } else { "unknown" }
        return [pscustomobject]@{ Id = $ProcessId; State = $state; StartTime = $null; Process = $null; ExitCode = $null; Alive = $false; Error = $_.Exception.Message }
    }
}

function Get-LastKnownExitCode {
    param([Parameter(Mandatory = $true)]$Entry)
    if ($null -ne $Entry.ExitCode) { return $Entry.ExitCode }
    if ($null -eq $Entry.Process) { return $null }
    try {
        $Entry.Process.Refresh()
        if ($Entry.Process.HasExited) {
            $Entry.ExitCode = [int]$Entry.Process.ExitCode
            return $Entry.ExitCode
        }
    }
    catch { }
    return $null
}

function Test-SameProcessIdentity {
    param(
        [Parameter(Mandatory = $true)]$Entry,
        [Parameter(Mandatory = $true)]$Snapshot
    )
    return ([datetime]$Snapshot.StartTime).ToUniversalTime().Ticks -eq ([datetime]$Entry.StartTime).ToUniversalTime().Ticks
}

function Mark-CleanupUnknown {
    param([int]$ProcessId)
    $script:CleanupUnknown = $true
    if (-not $script:UnknownRootPids.Contains($ProcessId)) {
        [void]$script:UnknownRootPids.Add($ProcessId)
    }
}

function Add-Identity {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][datetime]$StartTime,
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][int]$RootPid,
        [Parameter(Mandatory = $true)][bool]$IsRoot,
        [int]$Depth = 0,
        $Process,
        $ExitCode
    )
    foreach ($existing in @($script:IdentityRegistry)) {
        if ($existing.Pid -eq $ProcessId -and
            ([datetime]$existing.StartTime).ToUniversalTime().Ticks -eq $StartTime.ToUniversalTime().Ticks) {
            if ($null -ne $Process) { $existing.Process = $Process }
            if ($null -ne $ExitCode) { $existing.ExitCode = $ExitCode }
            return $existing
        }
    }
    $entry = [pscustomobject]@{
        Label = $Label
        Pid = $ProcessId
        RootPid = $RootPid
        IsRoot = $IsRoot
        Depth = $Depth
        StartTime = $StartTime.ToUniversalTime()
        Process = $Process
        ExitCode = $ExitCode
        LastSeenAt = (Get-Date).ToUniversalTime()
    }
    $script:IdentityRegistry.Add($entry)
    return $entry
}

function Get-ProcessTreeSnapshot {
    try {
        $processes = @()
        foreach ($process in @(Get-CimInstance -ClassName Win32_Process)) {
            try {
                $creation = ([datetime]$process.CreationDate).ToUniversalTime()
                $processes += [pscustomobject]@{ Pid = [int]$process.ProcessId; ParentPid = [int]$process.ParentProcessId; CreationDate = $creation; State = "known" }
            }
            catch {
                $processes += [pscustomobject]@{ Pid = [int]$process.ProcessId; ParentPid = [int]$process.ParentProcessId; CreationDate = $null; State = "unknown" }
            }
        }
        return [pscustomobject]@{ State = "known"; Processes = $processes; Error = $null }
    }
    catch {
        return [pscustomobject]@{ State = "unknown"; Processes = @(); Error = $_.Exception.Message }
    }
}

function Test-CimCreationTime {
    param([datetime]$CreationDate, [datetime]$StartTime)
    # CIM dates have microsecond precision; GetProcessTimes retains 100 ns.
    # This comparison only corroborates the immutable tree snapshot. Registered
    # identities and every destructive stop still use exact native StartTime.
    $cimTicks = $CreationDate.ToUniversalTime().Ticks
    $nativeTicks = $StartTime.ToUniversalTime().Ticks
    return ($cimTicks - ($cimTicks % 10)) -eq ($nativeTicks - ($nativeTicks % 10))
}

function Get-DescendantIds {
    param([int[]]$RootIds, [object[]]$Processes)
    $children = @{}
    foreach ($process in $Processes) {
        $parent = [int]$process.ParentPid
        if (-not $children.ContainsKey($parent)) { $children[$parent] = [System.Collections.Generic.List[int]]::new() }
        $children[$parent].Add([int]$process.Pid)
    }
    $seen = [System.Collections.Generic.HashSet[int]]::new()
    $queue = [System.Collections.Generic.Queue[int]]::new()
    foreach ($root in $RootIds) { if ($root -gt 0) { $queue.Enqueue($root) } }
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        if (-not $seen.Add($current)) { continue }
        if ($children.ContainsKey($current)) {
            foreach ($child in $children[$current]) { $queue.Enqueue($child) }
        }
    }
    return @($seen)
}

function Refresh-OwnedIdentityRegistry {
    foreach ($entry in @($script:IdentityRegistry)) {
        $snapshot = Get-ProcessSnapshot -ProcessId $entry.Pid
        if ($snapshot.State -eq "unknown") {
            Mark-CleanupUnknown -ProcessId ([int]$entry.Pid)
        }
        elseif ($snapshot.State -eq "alive" -and (Test-SameProcessIdentity -Entry $entry -Snapshot $snapshot)) {
            $entry.Process = $snapshot.Process
            if ($null -ne $snapshot.ExitCode) { $entry.ExitCode = $snapshot.ExitCode }
            $entry.LastSeenAt = (Get-Date).ToUniversalTime()
        }
        else {
            [void](Get-LastKnownExitCode -Entry $entry)
        }
    }

    $treeSnapshot = Get-ProcessTreeSnapshot
    if ($treeSnapshot.State -eq "unknown") {
        foreach ($root in @($script:Owned)) { Mark-CleanupUnknown -ProcessId ([int]$root.Pid) }
        return
    }
    $processById = @{}
    foreach ($process in $treeSnapshot.Processes) { $processById[[int]$process.Pid] = $process }

    # Only roots matched in this one immutable Win32_Process snapshot may be
    # used as numeric traversal anchors. A dead or reused PID is never passed
    # to Get-DescendantIds.
    $activeRoots = [System.Collections.Generic.List[int]]::new()
    foreach ($root in @($script:Owned)) {
        $snapshot = Get-ProcessSnapshot -ProcessId $root.Pid
        $record = $null
        if ($processById.ContainsKey([int]$root.Pid)) { $record = $processById[[int]$root.Pid] }
        $sameCreation = $null -ne $record -and $record.State -eq "known" -and
            (Test-CimCreationTime -CreationDate $record.CreationDate -StartTime $root.StartTime)
        if ($snapshot.State -eq "alive" -and $sameCreation -and (Test-SameProcessIdentity -Entry $root -Snapshot $snapshot)) {
            $root.Process = $snapshot.Process
            if ($null -ne $snapshot.ExitCode) { $root.ExitCode = $snapshot.ExitCode }
            [void]$activeRoots.Add([int]$root.Pid)
        }
        else {
            [void](Get-LastKnownExitCode -Entry $root)
            $knownDescendant = @($script:IdentityRegistry | Where-Object { -not $_.IsRoot -and $_.RootPid -eq $root.Pid }).Count -gt 0
            # A registered root that exited is no longer a traversal anchor;
            # its previously verified descendants remain in the registry.
            if ($snapshot.State -ne "exited" -and ($snapshot.State -eq "unknown" -or
                $null -eq $record -or $record.State -eq "unknown" -or -not $knownDescendant)) {
                Mark-CleanupUnknown -ProcessId ([int]$root.Pid)
            }
        }
    }
    if ($activeRoots.Count -eq 0) { return }

    # Keep the immutable root identity even when it has already exited. The
    # registry is what lets cleanup find descendants that became orphaned.
    $allIds = @(Get-DescendantIds -RootIds $activeRoots.ToArray() -Processes $treeSnapshot.Processes)
    $parentById = @{}
    foreach ($process in $treeSnapshot.Processes) { $parentById[[int]$process.Pid] = [int]$process.ParentPid }
    foreach ($id in $allIds) {
        if ($activeRoots -contains $id) { continue }
        $record = $processById[[int]$id]
        if ($null -eq $record -or $record.State -eq "unknown" -or $null -eq $record.CreationDate) {
            Mark-CleanupUnknown -ProcessId ([int]$id)
            continue
        }
        $snapshot = Get-ProcessSnapshot -ProcessId $id
        if ($snapshot.State -eq "unknown") { Mark-CleanupUnknown -ProcessId ([int]$id); continue }
        if ($snapshot.State -ne "alive") { continue }
        if (-not (Test-CimCreationTime -CreationDate $record.CreationDate -StartTime $snapshot.StartTime)) {
            Mark-CleanupUnknown -ProcessId ([int]$id)
            continue
        }
        $rootPid = $null
        $cursor = [int]$id
        $walked = [System.Collections.Generic.HashSet[int]]::new()
        while ($parentById.ContainsKey($cursor) -and $walked.Add($cursor)) {
            $parent = [int]$parentById[$cursor]
            if ($activeRoots -contains $parent) { $rootPid = $parent; break }
            $cursor = $parent
        }
        if ($null -eq $rootPid) { Mark-CleanupUnknown -ProcessId ([int]$id); continue }
        $known = $false
        foreach ($entry in @($script:IdentityRegistry)) {
            if ($entry.Pid -eq $id -and
                ([datetime]$entry.StartTime).ToUniversalTime().Ticks -eq $snapshot.StartTime.ToUniversalTime().Ticks) {
                $known = $true
                $entry.Process = $snapshot.Process
                if ($null -ne $snapshot.ExitCode) { $entry.ExitCode = $snapshot.ExitCode }
                $entry.LastSeenAt = (Get-Date).ToUniversalTime()
                break
            }
        }
        if (-not $known) {
            [void](Add-Identity -ProcessId $id -StartTime $snapshot.StartTime -Label "descendant" -RootPid $rootPid -IsRoot $false -Depth 1 -Process $snapshot.Process -ExitCode $snapshot.ExitCode)
        }
    }
}

function Stop-OwnedProcessTrees {
    if ($script:Stopping) { return }
    $script:Stopping = $true

    Refresh-OwnedIdentityRegistry
    if ($script:IdentityRegistry.Count -eq 0) {
        if ($script:CleanupUnknown) {
            $script:ExitCode = 1
            Write-RuntimeEvent -Event "cleanup_unknown" -Code $script:ExitCode -Detail "a started root had no safely captured immutable identity; cleanup did not guess" -StoppedPids @() -SkippedPids @() -FailedPids @() -UnknownPids @($script:UnknownRootPids) -ChildExitCodes @{}
        }
        else {
            $script:CleanupSucceeded = $true
            Write-RuntimeEvent -Event "cleanup_complete" -Detail "owned_identities=none" -StoppedPids @() -SkippedPids @() -FailedPids @() -UnknownPids @() -ChildExitCodes @{}
        }
        return
    }

    $stopped = [System.Collections.Generic.List[int]]::new()
    $skipped = [System.Collections.Generic.List[int]]::new()
    $failed = [System.Collections.Generic.List[int]]::new()
    $childExitCodes = @{}
    $identities = @($script:IdentityRegistry | Sort-Object `
        @{Expression = "IsRoot"; Descending = $false},
        @{Expression = "Depth"; Descending = $true})

    # Descendants first, then roots. Every Stop-Process is preceded by an
    # immediate PID + immutable StartTime check, so PID reuse is harmless.
    foreach ($entry in $identities) {
        $id = [int]$entry.Pid
        $current = Get-ProcessSnapshot -ProcessId $id
        if ($current.State -eq "unknown") {
            Mark-CleanupUnknown -ProcessId $id
            continue
        }
        if ($current.State -eq "exited") {
            $code = Get-LastKnownExitCode -Entry $entry
            if ($null -ne $code) { $childExitCodes[([string]$id)] = $code }
            [void]$skipped.Add($id)
            continue
        }
        if (-not (Test-SameProcessIdentity -Entry $entry -Snapshot $current)) {
            [void]$skipped.Add($id)
            continue
        }
        try {
            # Re-read immediately before this destructive operation.
            $verified = Get-ProcessSnapshot -ProcessId $id
            if ($verified.State -eq "unknown") {
                Mark-CleanupUnknown -ProcessId $id
                continue
            }
            if ($verified.State -eq "exited" -or -not (Test-SameProcessIdentity -Entry $entry -Snapshot $verified)) {
                [void]$skipped.Add($id)
                continue
            }
            Stop-Process -Id $id -Force -ErrorAction Stop
            try { [void]$verified.Process.WaitForExit(2000) } catch { }
            $after = Get-ProcessSnapshot -ProcessId $id
            if ($after.State -eq "unknown") {
                Mark-CleanupUnknown -ProcessId $id
            }
            elseif ($after.State -eq "exited" -or -not (Test-SameProcessIdentity -Entry $entry -Snapshot $after)) {
                [void]$stopped.Add($id)
            }
            else {
                [void]$failed.Add($id)
            }
        }
        catch {
            # A race with natural exit is a skip; a still-live matching process
            # is a real cleanup failure and makes the supervisor non-zero.
            $after = Get-ProcessSnapshot -ProcessId $id
            if ($after.State -eq "unknown") {
                Mark-CleanupUnknown -ProcessId $id
            }
            elseif ($after.State -eq "exited" -or -not (Test-SameProcessIdentity -Entry $entry -Snapshot $after)) {
                [void]$skipped.Add($id)
            }
            else {
                [void]$failed.Add($id)
            }
        }
        $code = Get-LastKnownExitCode -Entry $entry
        if ($null -ne $code) { $childExitCodes[([string]$id)] = $code }
    }

    $stoppedIds = @($stopped | Select-Object -Unique)
    $skippedIds = @($skipped | Select-Object -Unique)
    $failedIds = @($failed | Select-Object -Unique)
    if ($script:CleanupUnknown) {
        $script:ExitCode = 1
        Write-RuntimeEvent -Event "cleanup_unknown" -Code $script:ExitCode -Detail "root exited before a safe descendant identity was captured; the dead or reused root was excluded from numeric PID traversal" -StoppedPids $stoppedIds -SkippedPids $skippedIds -FailedPids $failedIds -UnknownPids @($script:UnknownRootPids) -ChildExitCodes $childExitCodes
        return
    }
    if ($failedIds.Count -gt 0) {
        $script:ExitCode = 1
        Write-RuntimeEvent -Event "cleanup_failed" -Code $script:ExitCode -Detail "one or more verified-owned processes could not be stopped" -StoppedPids $stoppedIds -SkippedPids $skippedIds -FailedPids $failedIds -UnknownPids @() -ChildExitCodes $childExitCodes
        return
    }
    $script:CleanupSucceeded = $true
    Write-RuntimeEvent -Event "cleanup_complete" -Detail "all verified-owned live processes stopped or already exited" -StoppedPids $stoppedIds -SkippedPids $skippedIds -FailedPids $failedIds -UnknownPids @() -ChildExitCodes $childExitCodes
}

function Start-Owned {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [string]$WorkingDirectory = $ProjectRoot
    )
    $process = $null
    try {
        $process = Start-Process -FilePath $FilePath -ArgumentList $ArgumentList `
            -WorkingDirectory $WorkingDirectory -NoNewWindow -PassThru
        try { $startTime = $process.StartTime.ToUniversalTime() }
        catch {
            Mark-CleanupUnknown -ProcessId $process.Id
            if ($script:RecoveryEnabled) { $script:RecoveryRoles[$Label].IdentityUnconfirmed = $true }
            throw 'Started process has no confirmed immutable identity.'
        }
        $entry = [pscustomobject]@{ Label = $Label; Pid = $process.Id; StartTime = $startTime; Process = $process; ExitCode = $null }
        $script:Owned.Add($entry)
        [void](Add-Identity -ProcessId $process.Id -StartTime $startTime -Label $Label -RootPid $process.Id -IsRoot $true -Process $process)
        # Discover descendants while the root is known, before a short-lived
        # wrapper can orphan them.
        Refresh-OwnedIdentityRegistry
        Write-RuntimeEvent -Event "started" -Label $Label -ProcessId $process.Id
        if ($script:CaptureRecoveryCommands) {
            $script:RecoveryRoles[$Label] = [pscustomobject]@{
                Label = $Label
                Command = @{ Label = $Label; FilePath = $FilePath; ArgumentList = $ArgumentList; WorkingDirectory = $WorkingDirectory }
                Status = 'ready'; Attempts = 0; StableSince = 0.0
                Due = 0.0; NextAttemptAt = $null; Reason = $null; IdentityUnconfirmed = $false
            }
        }
        return $entry
    }
    catch {
        Write-RuntimeEvent -Event "start_failed" -Label $Label -Detail $_.Exception.Message
        throw
    }
}

function Stop-OwnedReactContainer {
    if ([string]::IsNullOrWhiteSpace($script:ReactContainerName)) { return }
    $docker = Get-Command "docker.exe" -CommandType Application -ErrorAction SilentlyContinue
    if ($null -eq $docker) {
        $script:ExitCode = 1
        Write-RuntimeEvent -Event "cleanup_failed" -Label "React/Vite" -Code 1 -Detail "docker.exe is unavailable for owned Vite container cleanup"
        return
    }
    $previousErrorActionPreference = $ErrorActionPreference
    $ErrorActionPreference = "SilentlyContinue"
    try {
        & $docker.Source rm --force $script:ReactContainerName *> $null
        $removeExit = $LASTEXITCODE
        if ($removeExit -ne 0) {
            & $docker.Source inspect $script:ReactContainerName *> $null
            $inspectExit = $LASTEXITCODE
        }
        else {
            $inspectExit = 1
        }
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    if ($removeExit -ne 0 -and $inspectExit -eq 0) {
            $script:ExitCode = 1
            Write-RuntimeEvent -Event "cleanup_failed" -Label "React/Vite" -Code 1 -Detail "owned Vite container could not be removed"
            return
    }
    Write-RuntimeEvent -Event "container_cleanup_complete" -Label "React/Vite" -Detail $script:ReactContainerName
    $script:ReactContainerName = $null
}

function Test-OwnedAlive {
    param([Parameter(Mandatory = $true)]$Entry)
    $snapshot = Get-ProcessSnapshot -ProcessId $Entry.Pid
    if ($null -eq $snapshot -or $snapshot.State -ne "alive") {
        [void](Get-LastKnownExitCode -Entry $Entry)
        return $false
    }
    if (-not (Test-SameProcessIdentity -Entry $Entry -Snapshot $snapshot)) { return $false }
    $Entry.Process = $snapshot.Process
    if ($null -ne $snapshot.ExitCode) { $Entry.ExitCode = $snapshot.ExitCode }
    return $true
}

function Get-OwnedReactContainerPort {
    param([Parameter(Mandatory = $true)]$Docker, [Parameter(Mandatory = $true)]$Entry)
    for ($attempt = 1; $attempt -le 30; $attempt++) {
        if (-not (Test-OwnedAlive -Entry $Entry)) { throw "Docker React/Vite exited before publishing its local port" }
        $previousErrorActionPreference = $ErrorActionPreference
        $ErrorActionPreference = "SilentlyContinue"
        try {
            $binding = & $Docker.Source port $script:ReactContainerName "${ReactPort}/tcp" 2>$null
            $portExit = $LASTEXITCODE
        }
        finally { $ErrorActionPreference = $previousErrorActionPreference }
        if ($portExit -eq 0 -and [string]$binding -match '^127\.0\.0\.1:([0-9]+)$') {
            $port = [int]$Matches[1]
            if ($port -gt 0 -and $port -le 65535) { return $port }
        }
        Start-Sleep -Seconds 1
    }
    throw "Docker React/Vite did not publish a loopback-only port"
}

function Wait-HttpReady {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$Label,
        [int]$Attempts = 30,
        [switch]$RequireHtmlRoot,
        [switch]$ForRecovery,
        $OwnedEntry
    )
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        if ($ForRecovery) {
            Receive-FrontendControlRequest -StopOnly
            if ($script:StopRequested) { throw 'Runtime stop requested.' }
        }
        $isReady = $false
        try {
            $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
            $isReady = $response.StatusCode -eq 200
            if ($isReady -and $RequireHtmlRoot) {
                $body = [string]$response.Content
                # React's root marker distinguishes the HTML app from a
                # proxy's unrelated 200 response.
                $isReady = $body -match 'id\s*=\s*["'']root["'']'
            }
        }
        catch { }
        if ($isReady) {
            if ($null -ne $OwnedEntry) {
                Assert-OwnedTcpListener -Entry $OwnedEntry -Port ([uri]$Url).Port
            }
            Write-RuntimeEvent -Event "ready" -Label $Label -Detail $Url
            return
        }
        if ($null -ne $OwnedEntry -and -not (Test-OwnedAlive -Entry $OwnedEntry)) {
            throw "$Label exited before becoming ready."
        }
        Start-Sleep -Seconds 1
    }
    throw "$Label did not become ready: $Url"
}

function Test-EnabledFromDotEnv {
    param([string]$Name)
    $inherited = [Environment]::GetEnvironmentVariable($Name)
    if ($null -ne $inherited) { return $inherited.Trim().ToLowerInvariant() -eq "true" }
    $dotenv = Join-Path $ProjectRoot ".env"
    if (-not (Test-Path -LiteralPath $dotenv)) { return $false }
    foreach ($line in @(Get-Content -LiteralPath $dotenv -ErrorAction SilentlyContinue)) {
        if ($line -match '^\s*([^#=]+?)\s*=\s*(.*?)\s*$') {
            if ($Matches[1].Trim() -ceq $Name) {
                $value = $Matches[2].Trim().Trim('"').Trim("'")
                return $value.Trim().ToLowerInvariant() -eq "true"
            }
        }
    }
    return $false
}

function Assert-ChildrenAlive {
    Refresh-OwnedIdentityRegistry
    foreach ($entry in @($script:Owned)) {
        if (-not (Test-OwnedAlive -Entry $entry)) {
            if ($script:RemoteFrontendControlEnabled -and $entry.Label -eq 'Remote React') {
                # A frontend outage or failed maintenance must not stop API,
                # workers or Tunnel. Recovery remains an explicit update command.
                continue
            }
            $code = Get-LastKnownExitCode -Entry $entry
            Write-RuntimeEvent -Event "survival_failed" -Label $entry.Label -ProcessId $entry.Pid -Code $(if ($null -ne $code) { $code } else { 1 }) -ChildExitCodes @{}
            throw "$($entry.Label) exited; stopping owned local runtime."
        }
    }
}

function Set-OwnedRecoveryFailure {
    param([pscustomobject]$Role, [string]$Reason, [switch]$Blocked)
    $Role.Reason = $Reason
    $Role.NextAttemptAt = $null
    if ($Blocked) { $Role.Status = 'blocked' }
    elseif ($Role.Attempts -ge $script:RecoveryDelays.Count) { $Role.Status = 'exhausted' }
    else {
        $delay = $script:RecoveryDelays[$Role.Attempts]
        $Role.Status = 'pending'
        $Role.Due = $script:RecoveryClock.Elapsed.TotalSeconds + $delay
        $Role.NextAttemptAt = [datetime]::UtcNow.AddSeconds($delay).ToString('o')
    }
    $severity = if ($Role.Status -in @('blocked', 'exhausted')) { 'warning' } else { 'info' }
    Write-RuntimeEvent -Event "recovery_$($Role.Status)" -Label $Role.Label -Detail "$severity reason=$Reason attempts=$($Role.Attempts)"
    Publish-FrontendControlState
}

function Reset-OwnedRecovery {
    param([pscustomobject]$Role)
    $Role.Status = 'ready'
    $Role.Attempts = 0
    $Role.StableSince = $script:RecoveryClock.Elapsed.TotalSeconds
    $Role.NextAttemptAt = $null
    $Role.Reason = $null
}

function Remove-OwnedRecoveryChild {
    param([pscustomobject]$Role, [pscustomobject]$Entry)
    if ($Role.IdentityUnconfirmed) {
        Set-OwnedRecoveryFailure $Role 'identity_unconfirmed' -Blocked
        return $false
    }
    if ($null -ne $Entry) {
        try { Stop-OwnedRuntimeChild $Entry -ForRecovery }
        catch {
            Set-OwnedRecoveryFailure $Role 'old_tree_cleanup_unconfirmed' -Blocked
            return $false
        }
    }
    return $true
}

function Invoke-OwnedRecovery {
    Refresh-OwnedIdentityRegistry
    foreach ($role in $script:RecoveryRoles.Values) {
        Receive-FrontendControlRequest -StopOnly
        if ($script:StopRequested) { return }
        if ($role.Status -notin @('ready', 'pending')) { continue }
        $entry = $script:Owned | Where-Object Label -eq $role.Label
        if ($role.Status -eq 'ready') {
            if (Test-OwnedAlive $entry) {
                if (($script:RecoveryClock.Elapsed.TotalSeconds - $role.StableSince) -ge 300) { $role.Attempts = 0 }
                continue
            }
            $snapshot = Get-ProcessSnapshot $entry.Pid
            if ($snapshot.State -ne 'exited') {
                Set-OwnedRecoveryFailure $role 'identity_unconfirmed' -Blocked
                continue
            }
            if (Remove-OwnedRecoveryChild $role $entry) {
                Set-OwnedRecoveryFailure $role 'unexpected_exit'
            }
            continue
        }

        if ($script:RecoveryClock.Elapsed.TotalSeconds -lt $role.Due) { continue }
        if ($role.Label -notin @('FastAPI', 'Remote React', 'Cloudflare Tunnel')) {
            $apiEntry = $script:Owned | Where-Object Label -eq 'FastAPI'
            if ($script:RecoveryRoles['FastAPI'].Status -ne 'ready' -or -not (Test-OwnedAlive $apiEntry)) { continue }
        }
        Receive-FrontendControlRequest -StopOnly
        if ($script:StopRequested) { return }
        $role.Attempts++
        $role.Status = 'starting'
        $role.NextAttemptAt = $null
        Publish-FrontendControlState
        Write-RuntimeEvent -Event 'recovery_attempt' -Label $role.Label -Detail "attempt=$($role.Attempts)"

        $command = $role.Command
        try {
            if ($role.Label -eq 'FastAPI') { Assert-LocalPortAvailable $ApiPort }
            if ($role.Label -eq 'Remote React') { Assert-LocalPortAvailable $ReactPort }
            Receive-FrontendControlRequest -StopOnly
            if ($script:StopRequested) { return }
            $entry = Start-Owned @command
        }
        catch {
            $entry = $script:Owned | Where-Object Label -eq $role.Label
            if (Remove-OwnedRecoveryChild $role $entry) {
                Set-OwnedRecoveryFailure $role 'replacement_start_failed'
            }
            continue
        }
        Publish-FrontendControlState
        try {
            switch ($role.Label) {
                'FastAPI' {
                    Wait-HttpReady -Url "http://127.0.0.1:$ApiPort/health" -Label $role.Label -OwnedEntry $entry -ForRecovery -Attempts 15
                    Receive-FrontendControlRequest -StopOnly
                    if ($script:StopRequested) { return }
                    Assert-PrivateApiAuthentication -ForRecovery
                }
                'Remote React' { Assert-RemoteFrontendReady $entry -ForRecovery }
            }
            if (-not (Test-OwnedAlive $entry)) { throw 'Replacement is no longer alive.' }
        }
        catch {
            if ($script:StopRequested) { return }
            if (Remove-OwnedRecoveryChild $role $entry) {
                Set-OwnedRecoveryFailure $role 'replacement_readiness_failed'
            }
            continue
        }
        $role.Status = 'ready'
        $role.StableSince = $script:RecoveryClock.Elapsed.TotalSeconds
        $role.Reason = $null
        Publish-FrontendControlState
        Write-RuntimeEvent -Event 'recovery_succeeded' -Label $role.Label -ProcessId $entry.Pid -Detail "attempt=$($role.Attempts)"
    }
}

if (-not [string]::IsNullOrWhiteSpace($FrontendArtifact)) {
    try { Submit-FrontendUpdate $FrontendArtifact; exit 0 }
    catch { Write-Error $_ -ErrorAction Continue; exit 1 }
}
if ($StopRuntime) {
    try { Submit-RuntimeStop; exit 0 }
    catch { Write-Error $_ -ErrorAction Continue; exit 1 }
}

try {
    if (-not (Test-Path -LiteralPath $ProjectRoot -PathType Container)) { throw "Project root does not exist: $ProjectRoot" }
    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) { throw "Python executable does not exist: $PythonPath" }

    $schedulerEnabled = ($env:APP_ENV -ne 'production') -and [string]::IsNullOrWhiteSpace($env:WINDOWS_REMOTE_ARTIFACT_DIR)
    $schedulerLabel = "Order Auto-Completion Scheduler"
    $schedulerModule = "scripts.run_order_auto_completion_scheduler"
    if ($DryRun) {
        if ($schedulerEnabled) {
            Write-RuntimeEvent -Event "dry_run" -Label $schedulerLabel -Detail "no child process started. Would run python -m $schedulerModule"
        }
        else {
            Write-RuntimeEvent -Event "dry_run" -Detail "no child process started"
        }
        exit 0
    }

    if (-not [string]::IsNullOrWhiteSpace($AdoptFrontendState)) {
        Initialize-AdoptedRemoteRuntime $AdoptFrontendState
        $remoteMode = $true
    }
    else {
    Assert-LocalPortAvailable -Port $ApiPort
    Assert-LocalPortAvailable -Port $ReactPort
    Initialize-InternalServiceSharedKey
    $remoteMode = -not [string]::IsNullOrWhiteSpace($env:WINDOWS_REMOTE_ARTIFACT_DIR)
    $script:CaptureRecoveryCommands = $remoteMode -and $env:APP_ENV -eq 'production'
    if ($remoteMode) { Publish-FrontendControlState -RuntimeStatus 'starting' }
    Write-RuntimeEvent -Event "supervision_started" -Detail ("api_port=" + $ApiPort + ";react_port=" + $ReactPort)
    $api = Start-Owned -Label "FastAPI" -FilePath $PythonPath -ArgumentList @(
        "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", "$ApiPort", "--no-access-log"
    )
    Wait-HttpReady -Url "http://127.0.0.1:$ApiPort/health" -Label "FastAPI" -OwnedEntry $api
    Assert-PrivateApiAuthentication
    Refresh-OwnedIdentityRegistry

    if ($env:REACT_ADMIN_RUNTIME_PROFILE -eq "artifact-runtime") {
        & $PythonPath -m scripts.run_service_monitor --react-admin-health-check
        if ($LASTEXITCODE -ne 0) { throw "artifact-runtime health probe failed with exit code $LASTEXITCODE" }
        Write-RuntimeEvent -Event "artifact_probe_passed" -Label "Runtime Monitor"
    }

    $uiRoot = Join-Path $ProjectRoot "ui_react"
    $npm = Get-Command "npm.cmd" -CommandType Application -ErrorAction SilentlyContinue
    $remoteMode = -not [string]::IsNullOrWhiteSpace($env:WINDOWS_REMOTE_ARTIFACT_DIR)
    if ($remoteMode) {
        $env:WINDOWS_REMOTE_API_PORT = "$ApiPort"
        $react = Start-Owned -Label "Remote React" -FilePath $PythonPath -ArgumentList @(
            "-m", "uvicorn", "scripts.windows_remote_runtime:create_app", "--factory",
            "--host", "127.0.0.1", "--port", "$ReactPort", "--no-proxy-headers", "--no-access-log"
        )
    }
    elseif ($null -ne $npm) {
        $react = Start-Owned -Label "React/Vite" -FilePath $npm.Source -WorkingDirectory $uiRoot -ArgumentList @(
            "run", "dev", "--", "--host", "127.0.0.1", "--port", "$ReactPort", "--strictPort"
        )
    }
    else {
        $docker = Get-Command "docker.exe" -CommandType Application -ErrorAction SilentlyContinue
        if ($null -eq $docker) { throw "React/Vite requires host npm.cmd or docker.exe" }
        & $docker.Source run --rm -v "${uiRoot}:/app" -w "/app" "node:lts" `
            npm install --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw "Docker npm install failed with exit code $LASTEXITCODE" }
        $script:ReactContainerName = "labor-union-vite-$($script:RunId)"
        $localBypass = $env:ACCESS_CONTROL_PROFILE -eq "local_bypass"
        # Docker cannot reach the host loopback API. In bypass mode, a host
        # gateway owns 5173 and forwards API requests directly to loopback;
        # Docker's Vite port is separately published on loopback only.
        $publishPort = "127.0.0.1:${ReactPort}:${ReactPort}"
        if ($localBypass) { $publishPort = "127.0.0.1::${ReactPort}" }
        $dockerArguments = @(
            "run", "--rm", "--name", $script:ReactContainerName
        )
        if (-not $localBypass) { $dockerArguments += @("-e", "VITE_DEV_API_TARGET=http://host.docker.internal:$ApiPort") }
        if (-not [string]::IsNullOrWhiteSpace($env:VITE_ACCESS_CONTROL_PROFILE)) {
            $dockerArguments += @("-e", "VITE_ACCESS_CONTROL_PROFILE=$($env:VITE_ACCESS_CONTROL_PROFILE)")
        }
        $dockerArguments += @(
            "-v", "${uiRoot}:/app", "-w", "/app", "-p", $publishPort,
            "node:lts", "npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "$ReactPort", "--strictPort"
        )
        $react = Start-Owned -Label "React/Vite" -FilePath $docker.Source -ArgumentList $dockerArguments
        if ($localBypass) {
            $vitePort = Get-OwnedReactContainerPort -Docker $docker -Entry $react
            Wait-HttpReady -Url "http://127.0.0.1:$vitePort/admin/" -Label "Docker React/Vite" -RequireHtmlRoot
            $gateway = Start-Owned -Label "Local React Gateway" -FilePath $PythonPath -ArgumentList @(
                "-m", "scripts.launchers.local_react_gateway", "--listen-port", "$ReactPort",
                "--api-port", "$ApiPort", "--vite-port", "$vitePort"
            )
        }
    }
    if ($remoteMode) {
        $managementPrefix = Get-WindowsManagementPrefix
        Wait-HttpReady -Url "http://127.0.0.1:$ReactPort$managementPrefix/" -Label "Remote React" -RequireHtmlRoot -OwnedEntry $react
    }
    else {
        Wait-HttpReady -Url "http://127.0.0.1:$ReactPort/admin/" -Label "React/Vite" -RequireHtmlRoot
    }
    Refresh-OwnedIdentityRegistry

    if ($remoteMode -and -not [string]::IsNullOrWhiteSpace($env:WINDOWS_REMOTE_TUNNEL_TOKEN_FILE)) {
        if (-not (Test-Path -LiteralPath $env:WINDOWS_REMOTE_TUNNEL_TOKEN_FILE -PathType Leaf)) {
            throw "Remote Tunnel token file is missing"
        }
        $connector = Get-Command "cloudflared.exe" -CommandType Application -ErrorAction SilentlyContinue
        $connectorPath = if ($null -ne $connector) { $connector.Source } else {
            Join-Path ${env:ProgramFiles(x86)} "cloudflared\cloudflared.exe"
        }
        if (-not (Test-Path -LiteralPath $connectorPath -PathType Leaf)) { throw "cloudflared is not installed" }
        $tunnel = Start-Owned -Label "Cloudflare Tunnel" -FilePath $connectorPath -ArgumentList @(
            "tunnel", "--no-autoupdate", "run", "--token-file", ('"' + $env:WINDOWS_REMOTE_TUNNEL_TOKEN_FILE + '"')
        )
    }
    & $PythonPath -m scripts.launcher_preflight --profile line-worker *> $null
    $linePreflightExit = $LASTEXITCODE
    if ($linePreflightExit -eq 0) {
        $line = Start-Owned -Label "LINE Worker" -FilePath $PythonPath -ArgumentList @("-m", "scripts.run_line_worker")
    }
    else {
        Write-RuntimeEvent -Event "skipped" -Label "LINE Worker" -Detail "Skipping LINE Worker: local LINE credentials or runtime configuration are unavailable"
    }

    $monitor = Start-Owned -Label "Runtime Monitor" -FilePath $PythonPath -ArgumentList @("-m", "scripts.run_service_monitor")
    $durable = Start-Owned -Label "Durable Background Worker" -FilePath $PythonPath -ArgumentList @("-m", "scripts.run_durable_job_worker")
    if ($schedulerEnabled) {
        $scheduler = Start-Owned -Label $schedulerLabel -FilePath $PythonPath -ArgumentList @("-m", $schedulerModule)
    }
    $incident = Start-Owned -Label "Incident Maintenance Worker" -FilePath $PythonPath -ArgumentList @("-m", "scripts.run_incident_worker")
    if (Test-EnabledFromDotEnv -Name "KNOWLEDGE_RETRIEVAL_RUNTIME_ENABLED") {
        $knowledge = Start-Owned -Label "Knowledge Retrieval Worker" -FilePath $PythonPath -ArgumentList @("-m", "scripts.run_knowledge_worker")
    }
    else {
        Write-RuntimeEvent -Event "skipped" -Label "Knowledge Retrieval Worker" -Detail "runtime flag is not enabled"
    }

    Assert-ChildrenAlive
    $script:RecoveryEnabled = $script:CaptureRecoveryCommands
    $script:CaptureRecoveryCommands = $false
    foreach ($role in $script:RecoveryRoles.Values) { Reset-OwnedRecovery $role }
    }
    if ($remoteMode) {
        $script:RemoteFrontendControlEnabled = $true
        Publish-FrontendControlState
    }
    Write-RuntimeEvent -Event "runtime_ready" -Detail "required and configured optional processes are alive"
    while ($true) {
        Start-Sleep -Seconds 2
        if ($script:RemoteFrontendControlEnabled) { Receive-FrontendControlRequest }
        if ($script:StopRequested) { break }
        if ($script:RecoveryEnabled) { Invoke-OwnedRecovery }
        else { Assert-ChildrenAlive }
        if ($script:StopRequested) { break }
    }
}
catch {
    if ($script:ExitCode -eq 0) { $script:ExitCode = 1 }
    Write-RuntimeEvent -Event "supervision_failed" -Code $script:ExitCode -Detail $_.Exception.Message
}
finally {
    if (-not $script:SkipRuntimeCleanup) {
        Stop-OwnedReactContainer
        Stop-OwnedProcessTrees
        if ($remoteMode) {
            Publish-FrontendControlState -RuntimeStatus $(if ($script:ExitCode -eq 0) { 'stopped' } else { 'failed' })
        }
    }
}

exit $script:ExitCode
