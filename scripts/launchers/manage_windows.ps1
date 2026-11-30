#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('menu','start','stop','restart','update','frontend','status','prepare','check','setup','package','database-backup','database-upgrade','database-restore','root-maintenance','root-maintenance-check')]
    [string]$Action = 'menu',
    [switch]$LocalOnly
)
$ErrorActionPreference = 'Stop'
if (-not $PSScriptRoot) {
    $PSScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Definition
    if (-not $PSScriptRoot) {
        $PSScriptRoot = Join-Path (Get-Location) 'scripts\launchers'
    }
}
$ProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$PythonPath = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$runtimeDirectory = Join-Path $ProjectRoot 'scratch\windows-remote'
$statePath = Join-Path $runtimeDirectory 'frontend-control\state.json'
$supervisorPath = Join-Path $PSScriptRoot 'supervise_local_runtime.ps1'
. (Join-Path $PSScriptRoot 'windows_frontend_control.ps1')
$tokenPath = Join-Path $runtimeDirectory 'cloudflare-state\tunnel-token'
Set-Location -LiteralPath $ProjectRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$appEnvironmentOverride = $env:APP_ENV
$toolsMysqlDir = Join-Path $ProjectRoot 'tools\mysql'
if (Test-Path -LiteralPath $toolsMysqlDir) {
    if ($env:PATH -notlike "*$toolsMysqlDir*") {
        $env:PATH = "$toolsMysqlDir;$env:PATH"
    }
}

function Test-IsSamePath {
    param([string]$Path1, [string]$Path2)
    if (-not $Path1 -or -not $Path2) { return $false }
    $clean1 = $Path1.Trim().Trim('"', "'").TrimEnd('\', '/')
    $clean2 = $Path2.Trim().Trim('"', "'").TrimEnd('\', '/')
    if ([string]::Equals($clean1, $clean2, [StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    try {
        $full1 = [IO.Path]::GetFullPath($clean1).TrimEnd('\', '/')
        $full2 = [IO.Path]::GetFullPath($clean2).TrimEnd('\', '/')
        if ([string]::Equals($full1, $full2, [StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
        if ((Test-Path -LiteralPath $full1) -and (Test-Path -LiteralPath $full2)) {
            $item1 = (Get-Item -LiteralPath $full1).FullName.TrimEnd('\', '/')
            $item2 = (Get-Item -LiteralPath $full2).FullName.TrimEnd('\', '/')
            return [string]::Equals($item1, $item2, [StringComparison]::OrdinalIgnoreCase)
        }
    } catch {
        return $false
    }
    return $false
}

function Test-ProcessMatchesStartTime {
    param($Process, $ExpectedStartTime)
    if (-not $Process -or -not $ExpectedStartTime) { return $false }
    try {
        $pTime = $Process.StartTime
        if (-not $pTime) { return $false }
        $expected = [datetime]$ExpectedStartTime
        return ($pTime.ToUniversalTime().Ticks -eq $expected.ToUniversalTime().Ticks)
    } catch {
        return $false
    }
}

function Assert-NoRemainingRuntime {
    param($State)
    if ($State -and $State.roots) {
        foreach ($root in $State.roots) {
            if (-not $root -or -not $root.pid) { continue }
            $child = Get-Process -Id ([int]$root.pid) -ErrorAction SilentlyContinue
            if (Test-ProcessMatchesStartTime $child $root.start_time) {
                throw 'A registered runtime child is still alive; no process was stopped.'
            }
        }
    }
    # A dead launcher can leave an orphaned Python child. Do not infer that a
    # dead supervisor means its workers stopped. Inspect only native runtime
    # candidates; unknown command lines also prevent recovery. Never kill them.
    $candidates = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='cloudflared.exe'" -ErrorAction Stop)
    foreach ($candidate in $candidates) {
        if ($candidate.Name -eq 'cloudflared.exe') {
            $isService = $candidate.CommandLine -match 'service run'
            if (-not $isService) {
                $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($candidate.ParentProcessId)" -ErrorAction SilentlyContinue
                if ($parent -and $parent.Name -eq 'services.exe') { $isService = $true }
            }
            if ($isService) { continue }
        }
        if (-not $candidate.CommandLine -or $candidate.Name -eq 'cloudflared.exe' -or
            $candidate.CommandLine -match 'uvicorn (api.main:app|scripts.windows_remote_runtime)|-m scripts.run_(line_worker|service_monitor|durable_job_worker|incident_worker|knowledge_worker)') {
            throw 'An unconfirmed runtime or connector may still be running. Close the old installation first; no process was stopped.'
        }
    }
    foreach ($port in @(8000,5173)) {
        $probe = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $port)
        $probe.Server.ExclusiveAddressUse = $true
        try { $probe.Start() }
        finally { $probe.Stop() }
    }
}

function Get-ManagedState {
    if (-not (Test-Path -LiteralPath $statePath)) { return $null }
    $state = Read-FrontendControlJson $statePath
    if (-not $state) {
        Remove-Item -LiteralPath $statePath -Force -ErrorAction SilentlyContinue
        return $null
    }
    $owner = $null
    if ($state.supervisor_pid) {
        $owner = Get-Process -Id ([int]$state.supervisor_pid) -ErrorAction SilentlyContinue
    }
    $alive = Test-ProcessMatchesStartTime $owner $state.supervisor_start_time

    # 1. If supervisor is dead, this state is stale regardless of path; clean up immediately.
    if (-not $alive) {
        Remove-Item -LiteralPath $statePath -Force -ErrorAction SilentlyContinue
        return $null
    }

    # 2. Check if this state belongs to current project installation.
    $isSameProject = Test-IsSamePath $state.project_root $ProjectRoot
    if ($state.contract -ne 'windows-frontend-control/v1' -or (-not $isSameProject) -or
        $state.api_port -ne 8000 -or $state.react_port -ne 5173) {
        throw 'Runtime state belongs to another installation.'
    }
    return $state
}

function Get-ManagedStopState {
    if (-not (Test-Path -LiteralPath $statePath)) { return $null }
    $state = Read-FrontendControlJson $statePath
    if (-not $state -or $state.contract -ne 'windows-frontend-control/v1' -or
        -not (Test-IsSamePath $state.project_root $ProjectRoot) -or
        $state.api_port -ne 8000 -or $state.react_port -ne 5173) {
        throw 'Cannot verify that the runtime state belongs to this installation.'
    }
    $ownerPid = 0
    if (-not [int]::TryParse([string]$state.supervisor_pid, [ref]$ownerPid) -or
        $ownerPid -le 4 -or $ownerPid -eq $PID -or -not $state.supervisor_start_time) {
        throw 'Cannot verify the recorded supervisor identity.'
    }
    $expectedStart = ([datetime]$state.supervisor_start_time).ToUniversalTime()
    try { $owner = Get-Process -Id $ownerPid -ErrorAction Stop }
    catch {
        if ($_.FullyQualifiedErrorId -ne 'NoProcessFoundForGivenId,Microsoft.PowerShell.Commands.GetProcessCommand') { throw }
        $owner = $null
    }
    if ($owner) {
        try {
            $ownerStart = $owner.StartTime.ToUniversalTime()
            if ($ownerStart -eq $expectedStart) { return $state }
        }
        finally { $owner.Dispose() }
        if ($ownerStart -lt $expectedStart) { throw 'Cannot verify the recorded supervisor start time.' }
    }
    if ($state.runtime_status -in @('stopping', 'failed') -and $state.cleanup_confirmed -ne $true) {
        throw 'Previous managed runtime cleanup was not confirmed.'
    }
    return $null
}

function Assert-ProgramEnvironment {
    if (-not (Test-Path -LiteralPath $PythonPath)) { throw 'Run setup first: the project Python environment is missing.' }
    if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot 'ui_react\node_modules\vite\bin\vite.js'))) {
        throw 'Run setup first: frontend build dependencies are missing.'
    }
}

function Set-RuntimeEnvironment {
    $appEnvironment = $appEnvironmentOverride
    $envPath = Join-Path $ProjectRoot '.env'
    if ([string]::IsNullOrWhiteSpace($appEnvironment) -and (Test-Path -LiteralPath $envPath -PathType Leaf)) {
        Assert-ProgramEnvironment
        $appEnvironment = & $PythonPath -c "import sys; from dotenv import dotenv_values; print(dotenv_values(sys.argv[1]).get('APP_ENV') or 'development')" $envPath
        if ($LASTEXITCODE -ne 0) { throw 'Could not read APP_ENV from .env.' }
    }
    if ([string]::IsNullOrWhiteSpace($appEnvironment)) { $appEnvironment = 'development' }
    $appEnvironment = $appEnvironment.Trim().ToLowerInvariant()
    if ($appEnvironment -notin @('development', 'production')) {
        throw 'Windows management APP_ENV must be development or production.'
    }
    $env:APP_ENV = $appEnvironment
    $env:ACCESS_CONTROL_PROFILE = 'production'
    $env:ENABLE_ADMIN_AUTH = 'true'
    $env:REACT_ADMIN_RUNTIME_PROFILE = if ($appEnvironment -eq 'production') { 'windows-remote-gateway' } else { 'source' }
    $env:REACT_ADMIN_CURRENT_ARTIFACT_DIR = ''
    $env:REACT_ADMIN_PREVIOUS_ARTIFACT_DIR = ''
    $env:REACT_ADMIN_ACTIVE_SELECTOR = ''
    $env:UI_HEALTH_URL = 'http://127.0.0.1:5173/admin/'
    $cfService = Get-Service -Name 'cloudflared' -ErrorAction SilentlyContinue
    $isServiceRunning = ($null -ne $cfService -and $cfService.Status -eq 'Running')
    $env:WINDOWS_REMOTE_TUNNEL_TOKEN_FILE = if ($LocalOnly -or $isServiceRunning) { '' } else { $tokenPath }
}

function New-ManagedArtifact {
    Assert-ProgramEnvironment
    [void][IO.Directory]::CreateDirectory($runtimeDirectory)
    $pointer = Join-Path $runtimeDirectory ('prepared-' + [guid]::NewGuid().ToString('N') + '.txt')
    $previousDotenvSetting = $env:PYTHON_DOTENV_DISABLED
    try {
        $env:PYTHON_DOTENV_DISABLED = '1'
        & $PythonPath -m scripts.windows_remote_runtime --prepare --output-file $pointer | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed; the running version was preserved.' }
    }
    finally { $env:PYTHON_DOTENV_DISABLED = $previousDotenvSetting }
    return [IO.File]::ReadAllText($pointer).Trim()
}

function Stop-ManagedRuntime {
    param([switch]$RequireConfirmedState)
    $state = if ($RequireConfirmedState) { Get-ManagedStopState } else { Get-ManagedState }
    if (-not $state) { Write-Host '[Stopped] No managed runtime is running.'; return }
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $supervisorPath `
        -ProjectRoot $ProjectRoot -PythonPath $PythonPath -StopRuntime
    if ($LASTEXITCODE -ne 0) { throw 'Stop failed; do not start another host.' }
}

function Get-ReservedPortListeners {
    # State 2 is TCP Listen. An empty CIM query result means neither port is listening.
    Get-CimInstance -Namespace root/StandardCimv2 `
        -Query 'SELECT LocalPort, OwningProcess FROM MSFT_NetTCPConnection WHERE State = 2 AND (LocalPort = 8000 OR LocalPort = 5173)' `
        -OperationTimeoutSec 5 -ErrorAction Stop
}

function Open-ReservedPortProcess {
    param([int]$ProcessId)
    if (-not ('LaborUnion.ReservedPortProcess' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace LaborUnion
{
    public sealed class ReservedPortProcess : IDisposable
    {
        private const uint TerminateAccess = 0x0001;
        private const uint QueryLimitedInformation = 0x1000;
        private const uint Synchronize = 0x00100000;
        private const uint WaitTimeout = 258;
        private readonly SafeProcessHandle handle;

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern SafeProcessHandle OpenProcess(uint access, bool inheritHandle, int processId);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetProcessTimes(SafeProcessHandle process, out long creation, out long exit, out long kernel, out long user);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool IsProcessCritical(SafeProcessHandle process, out bool critical);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool TerminateProcess(SafeProcessHandle process, uint exitCode);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint WaitForSingleObject(SafeProcessHandle process, uint milliseconds);

        public ReservedPortProcess(int processId)
        {
            handle = OpenProcess(TerminateAccess | QueryLimitedInformation | Synchronize, false, processId);
            if (handle.IsInvalid)
            {
                var error = new Win32Exception();
                handle.Dispose();
                throw error;
            }
        }

        public DateTime StartTime
        {
            get
            {
                long creation, exit, kernel, user;
                if (!GetProcessTimes(handle, out creation, out exit, out kernel, out user)) throw new Win32Exception();
                return DateTime.FromFileTimeUtc(creation);
            }
        }

        public bool IsCritical
        {
            get
            {
                bool critical;
                if (!IsProcessCritical(handle, out critical)) throw new Win32Exception();
                return critical;
            }
        }

        public bool HasExited { get { return WaitForExit(0); } }

        public void Terminate()
        {
            if (TerminateProcess(handle, 1)) return;
            var error = new Win32Exception();
            if (!HasExited) throw error;
        }

        public bool WaitForExit(uint milliseconds)
        {
            uint result = WaitForSingleObject(handle, milliseconds);
            if (result == 0) return true;
            if (result == WaitTimeout) return false;
            throw new Win32Exception();
        }

        public void Dispose() { handle.Dispose(); }
    }
}
'@
    }
    return [LaborUnion.ReservedPortProcess]::new($ProcessId)
}

function Stop-ReservedPortListeners {
    $ports = @(8000, 5173)
    $targets = [System.Collections.Generic.List[object]]::new()
    $cleanupError = $null
    $listenerPid = $null
    try {
        $snapshotStarted = [datetime]::UtcNow
        $listeners = @(Get-ReservedPortListeners | Where-Object { $_.LocalPort -in $ports })
        foreach ($listener in ($listeners | Group-Object OwningProcess)) {
            $listenerPid = [int]$listener.Name
            if ($listenerPid -le 4 -or $listenerPid -eq $PID) { throw '系統程序或管理器受到保護。' }
            $target = [pscustomobject]@{
                Pid = $listenerPid; Ports = @($listener.Group.LocalPort | Sort-Object -Unique)
                StartTime = $null; Process = (Open-ReservedPortProcess $listenerPid)
            }
            $targets.Add($target)
            $target.StartTime = $target.Process.StartTime
            # A process created after the listener snapshot began may have reused its PID.
            if ($target.StartTime -gt $snapshotStarted) { throw '程序於查詢開始後建立，無法確認監聽身分。' }
            if ($target.Process.IsCritical) { throw 'Windows 關鍵程序受到保護。' }
        }
        foreach ($target in $targets) {
            $listenerPid = $target.Pid
            $process = $target.Process
            if ($process.HasExited) { continue }
            if ($process.StartTime -ne $target.StartTime -or $process.IsCritical) {
                throw '無法確認程序身分或程序受到保護。'
            }
            $current = @(Get-ReservedPortListeners | Where-Object {
                $_.OwningProcess -eq $target.Pid -and $_.LocalPort -in $target.Ports
            })
            if ($current.Count -eq 0 -or $process.HasExited) { continue }
            $process.Terminate()
            if (-not $process.WaitForExit(2000)) { throw '等待程序停止逾時。' }
        }
    }
    catch {
        $cleanupError = $_.Exception.Message
        if ($null -ne $listenerPid) { $cleanupError = "PID $listenerPid $cleanupError" }
    }
    finally {
        foreach ($target in $targets) { $target.Process.Dispose() }
    }

    try { $remaining = @(Get-ReservedPortListeners) }
    catch {
        foreach ($port in $ports) { Write-Host "TCP $port 無法驗證" }
        throw "無法重新查詢 TCP 監聽狀態。$($_.Exception.Message)"
    }
    $occupied = $false
    foreach ($port in $ports) {
        $owners = @($remaining | Where-Object LocalPort -eq $port | Select-Object -ExpandProperty OwningProcess | Sort-Object -Unique)
        if ($owners.Count -eq 0) { Write-Host "TCP $port 已釋放" }
        else {
            Write-Host "TCP $port 仍被占用（PID $($owners -join ', ')）"
            $occupied = $true
        }
    }
    if ($cleanupError) { throw "保留連接埠清理失敗。$cleanupError" }
    if ($occupied) { throw '仍有保留連接埠被占用。' }
}

function Start-ManagedRuntime {
    param([string]$Artifact)
    if (Get-ManagedState) { throw 'This installation is already running. Use update or stop.' }
    Assert-ProgramEnvironment
    if (-not $Artifact) { Set-RuntimeEnvironment }
    $cfService = Get-Service -Name 'cloudflared' -ErrorAction SilentlyContinue
    $isServiceRunning = ($null -ne $cfService -and $cfService.Status -eq 'Running')
    if (-not $LocalOnly -and -not $isServiceRunning) {
        if (-not (Test-Path -LiteralPath $tokenPath -PathType Leaf)) {
            throw '未偵測到運作中的 cloudflared 系統服務，亦無本機 tunnel-token 檔案。請先確認 Windows 服務已啟動，或手動放置 token。'
        }
        $connector = Get-Command cloudflared.exe -ErrorAction SilentlyContinue
        $installedConnector = Join-Path ${env:ProgramFiles(x86)} 'cloudflared\cloudflared.exe'
        if (-not $connector -and -not (Test-Path -LiteralPath $installedConnector)) { throw 'Install cloudflared first.' }
    }
    if (-not $Artifact) { $Artifact = New-ManagedArtifact }
    $registrationEnabled = & $PythonPath -c "import os; from dotenv import load_dotenv; load_dotenv('.env'); print('1' if (os.getenv('REGISTRATION_REDIS_ADMIN_PASSWORD_FILE') or os.getenv('REGISTRATION_ADMIN_PASSWORD_FILE')) and (os.getenv('REGISTRATION_REDIS_INTAKE_PASSWORD_FILE') or os.getenv('REGISTRATION_INTAKE_PASSWORD_FILE')) else '0')"
    if ($LASTEXITCODE -ne 0) { throw 'Could not read registration Redis configuration; no runtime was started.' }
    if ($registrationEnabled -eq '1') {
        & docker.exe compose --profile registration up -d --wait db redis registration-redis registration-intake registration-token-verifier registration-loopback
    } else {
        & docker.exe compose up -d --wait db redis
    }
    if ($LASTEXITCODE -ne 0) { throw 'Database/Redis container startup failed; no runtime was started.' }
    if ($registrationEnabled -eq '1') {
        $probeScript = @'
import os, time, urllib.request
from dotenv import load_dotenv
from infrastructure.redis.registration_connection import registration_redis_client
load_dotenv('.env')
port = os.getenv('REGISTRATION_INTAKE_PORT') or '8080'
deadline = time.monotonic() + 5.0
last_err = None
while time.monotonic() <= deadline:
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=2) as res:
            if res.status != 200:
                raise RuntimeError(f'health status {res.status}')
        if not registration_redis_client(role='admin').ping():
            raise RuntimeError('registration redis ping failed')
        raise SystemExit(0)
    except Exception as exc:
        last_err = exc
        time.sleep(0.5)
raise SystemExit(f'registration readiness failed: {last_err}')
'@
        & $PythonPath -c $probeScript
        if ($LASTEXITCODE -ne 0) { throw 'Registration loopback or dedicated Redis failed readiness check; no runtime was started.' }
    }
    # Database maintenance is a separate explicit action.
    $readinessArguments = @('-m', 'scripts.check_runtime_database')
    if ($env:APP_ENV -eq 'production') { $readinessArguments += '--windows-production' }
    & $PythonPath @readinessArguments
    if ($LASTEXITCODE -ne 0) { throw 'Database readiness failed; no runtime was started.' }
    $env:WINDOWS_REMOTE_ARTIFACT_DIR = $Artifact
    $runLabel = [guid]::NewGuid().ToString('N')
    $logPath = Join-Path $runtimeDirectory ("runtime-$runLabel.log")
    $errorPath = Join-Path $runtimeDirectory ("runtime-$runLabel.stderr.log")
    # Start-Process joins arguments as text on Windows; quote fixed path values.
    $arguments = @('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',('"'+$supervisorPath+'"'),
        '-ProjectRoot',('"'+$ProjectRoot+'"'),'-PythonPath',('"'+$PythonPath+'"'))
    $owner = Start-Process powershell.exe -ArgumentList $arguments -WorkingDirectory $ProjectRoot `
        -WindowStyle Hidden -RedirectStandardOutput $logPath -RedirectStandardError $errorPath -PassThru
    for ($attempt = 0; $attempt -lt 180; $attempt++) {
        if ($owner.HasExited) { throw "Startup failed. See $logPath and $errorPath" }
        if (Test-Path -LiteralPath $statePath) {
            $state = Read-FrontendControlJson $statePath
            if ($state.supervisor_pid -eq $owner.Id -and $state.runtime_status -eq 'ready') {
                $remoteUrl = Get-RemoteDisplayUrl
                Write-Host "[Ready] Local: http://localhost:5173/admin/ | Remote: $remoteUrl"
                if ($isServiceRunning) {
                    Write-Host '[Tunnel] Cloudflare Tunnel 透過 Windows 系統服務連線中'
                } elseif (-not $LocalOnly) {
                    Write-Host '[Tunnel started] Check Cloudflare status'
                }
                Write-Host '[Workers] Normal configured background work and push are enabled.'
                return
            }
        }
        Start-Sleep -Seconds 1
    }
    throw "Startup is still pending. Inspect status and $logPath; do not start a second host."
}

function Get-RemoteDisplayUrl {
    if ($env:WINDOWS_REMOTE_PREFIX -eq '/admin') { return 'https://chrishzc.com/admin/' }
    $envPath = Join-Path $ProjectRoot '.env'
    if (Test-Path -LiteralPath $envPath) {
        $lines = Get-Content -LiteralPath $envPath -Encoding UTF8 -ErrorAction SilentlyContinue
        foreach ($line in $lines) {
            if ($line -match '^\s*ALLOWED_ORIGINS\s*=\s*(.+)$') {
                $candidates = $matches[1].Trim() -split ','
                $custom = $candidates | Where-Object { $_ -and $_ -notmatch 'localhost|127\.0\.0\.1' } | Select-Object -First 1
                if ($custom) { return ($custom.Trim().TrimEnd('/') + '/') }
            }
            if ($line -match '^\s*PUBLIC_ORIGIN\s*=\s*(.+)$') {
                $val = $matches[1].Trim()
                if ($val) { return ($val.TrimEnd('/') + '/') }
            }
        }
    }
    return 'https://chrishzc.com/test/'
}

function Show-ManagedStatus {
    $state = Get-ManagedState
    if (-not $state) { Write-Host '[Stopped]'; return }
    $phase = if ($state.runtime_status) { $state.runtime_status } else { 'legacy-ready' }
    Write-Host "Runtime: $phase"
    if ($state.roots) {
        foreach ($root in $state.roots) {
            if (-not $root -or -not $root.pid) { continue }
            $process = Get-Process -Id ([int]$root.pid) -ErrorAction SilentlyContinue
            $alive = Test-ProcessMatchesStartTime $process $root.start_time
            Write-Host ('{0}: {1}' -f $root.label, $(if ($alive) {'running'} else {'unavailable'}))
        }
    }
    foreach ($role in $state.recovery) {
        $status = switch ($role.status) {
            'pending' { '等待自動重啟' }
            'starting' { '正在重啟並確認服務' }
            'exhausted' { '自動重啟已達三次上限，請查看本機執行日誌' }
            'blocked' { '無法確認程序身分或清理結果，已停止自動重啟，請查看本機執行日誌' }
            'disabled' { '前端還原失敗，已停止自動重啟，請查看本機執行日誌' }
        }
        if ($status) { Write-Host ('{0}: {1} ({2}/3)' -f $role.label, $status, $role.attempts) }
    }
    if ($state.artifact_path) {
        $manifest = Join-Path $state.artifact_path 'artifact-manifest.json'
        if (Test-Path -LiteralPath $manifest) {
            $version = Get-Content -Raw -LiteralPath $manifest -Encoding UTF8 | ConvertFrom-Json
            if ($version -and $version.artifact_version) {
                Write-Host "Frontend: $($version.artifact_version)"
            }
        }
    }
    $remoteUrl = Get-RemoteDisplayUrl
    Write-Host "Local: http://localhost:5173/admin/ | Remote: $remoteUrl"
    Write-Host 'Tunnel process status does not prove external connectivity; check the Cloudflare dashboard.'
}

function Invoke-DatabaseMaintenance {
    param([ValidateSet('backup','upgrade','restore')][string]$Mode)
    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
        throw '找不到系統執行環境，請先安裝程式依賴。'
    }
    if ($Mode -ne 'backup' -and (Get-ManagedState)) {
        throw '請先選擇「2 停止全部」，再執行資料庫升級或復原。'
    }
    if ($Mode -eq 'restore') {
        Assert-NoRemainingRuntime $null
        $previousOwner = $env:LABOR_UNION_RESTORE_MANAGER_PID
        $env:LABOR_UNION_RESTORE_MANAGER_PID = [string]$PID
        try { & $PythonPath -m scripts.nas_database_maintenance $Mode }
        finally { $env:LABOR_UNION_RESTORE_MANAGER_PID = $previousOwner }
    } else {
        & $PythonPath -m scripts.nas_database_maintenance $Mode
    }
    if ($LASTEXITCODE -ne 0) {
        throw "資料庫維護 ($Mode) 未成功，請依上方顯示的問題診斷排查。"
    }
}

function Assert-RootMaintenanceRuntimeStopped {
    $runtime = Get-ManagedState
    if ($runtime) {
        throw '請先選擇「2 停止全部」，再管理 root 帳號。'
    }
    Assert-NoRemainingRuntime $runtime
}

function Invoke-ManagerAction {
    param([string]$Selected)
    if ($Selected -eq 'status') { Show-ManagedStatus; return }
    if ($Selected -eq 'root-maintenance-check') { Assert-RootMaintenanceRuntimeStopped; return }
    if ($Selected -eq 'check') {
        Assert-ProgramEnvironment
        if (-not (Get-Command 'docker.exe' -ErrorAction SilentlyContinue)) { throw "docker.exe is missing. 請確認已安裝並啟動 Docker Desktop。" }
        if (-not (Get-Command 'npm.cmd' -ErrorAction SilentlyContinue) -and -not (Get-Command 'npm' -ErrorAction SilentlyContinue)) {
            throw "npm is missing. 請確認已安裝 Node.js (含 npm)。"
        }
        $cf = Get-Service -Name 'cloudflared' -ErrorAction SilentlyContinue
        if ($cf) {
            Write-Host "[PASS] Cloudflare Tunnel 系統服務存在 (狀態: $($cf.Status))"
        }
        $mysqlTool = if (Test-Path (Join-Path $toolsMysqlDir 'mysql.exe')) { Join-Path $toolsMysqlDir 'mysql.exe' } else { (Get-Command 'mysql.exe' -ErrorAction SilentlyContinue).Source }
        $mysqldumpTool = if (Test-Path (Join-Path $toolsMysqlDir 'mysqldump.exe')) { Join-Path $toolsMysqlDir 'mysqldump.exe' } else { (Get-Command 'mysqldump.exe' -ErrorAction SilentlyContinue).Source }
        if ($mysqlTool -and $mysqldumpTool) {
            Write-Host "[PASS] MySQL 維護工具存在: $toolsMysqlDir"
        } else {
            Write-Host "[WARN] MySQL 維護工具尚未就緒 (未找到 mysql.exe / mysqldump.exe)。若需執行「6 備份資料庫」或「8 復原資料庫備份」，請將工具放置於 tools\mysql\ 目錄。"
        }
        Write-Host '[PASS] Program paths present. No configuration, database, provider or Cloudflare access performed.'
        return
    }
    [void][IO.Directory]::CreateDirectory($runtimeDirectory)
    $lockPath = Join-Path $runtimeDirectory 'manager.lock'
    $lock = $null
    try {
        $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        $lock.SetLength(0)
        $writer = [IO.StreamWriter]::new($lock, [Text.Encoding]::UTF8)
        $writer.Write($PID)
        $writer.Flush()
    } catch [System.IO.IOException] {
        $lockingPid = $null
        try {
            $lockingPid = [IO.File]::ReadAllText($lockPath).Trim()
        } catch {}
        $procDesc = ""
        if ($lockingPid -and ($lockingPid -as [int])) {
            $p = Get-Process -Id ([int]$lockingPid) -ErrorAction SilentlyContinue
            if ($p) {
                $procDesc = " (占用程序 PID: $lockingPid - $($p.Name))"
            }
        }
        throw "管理鎖定檔 ($lockPath) 正在被另一個處理程序使用$procDesc。若為先前殘留的視窗或背景工作，請開啟工作管理員結束 powershell.exe 或 python.exe，或重開機後再試。"
    }
    try {
        switch ($Selected) {
            'database-backup' { Invoke-DatabaseMaintenance 'backup' }
            'database-upgrade' { Invoke-DatabaseMaintenance 'upgrade' }
            'database-restore' { Invoke-DatabaseMaintenance 'restore' }
            'root-maintenance' {
                Assert-RootMaintenanceRuntimeStopped
                if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
                    throw '找不到系統執行環境，請先安裝程式依賴。'
                }
                & $PythonPath -m scripts.root_account_maintenance
                if ($LASTEXITCODE -ne 0) { throw 'root 維護已停止，請依上方訊息確認。' }
            }
            'start' { Start-ManagedRuntime }
            'stop' {
                Stop-ManagedRuntime -RequireConfirmedState
                Stop-ReservedPortListeners
            }
            {$_ -in 'restart','update'} {
                Set-RuntimeEnvironment
                $artifact = New-ManagedArtifact
                Stop-ManagedRuntime
                Start-ManagedRuntime $artifact
            }
            'frontend' {
                $artifact = New-ManagedArtifact
                [void](Get-ManagedState)
                & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $supervisorPath `
                    -ProjectRoot $ProjectRoot -PythonPath $PythonPath -FrontendArtifact $artifact
                if ($LASTEXITCODE -ne 0) { throw 'Frontend update did not succeed.' }
            }
            'prepare' { [void](New-ManagedArtifact) }
            'setup' {
                if (Get-ManagedState) { throw 'Stop this installation before installing dependencies.' }
                if (-not (Test-Path -LiteralPath $PythonPath)) {
                    $created = $false
                    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
                        foreach ($pyVer in @('-3.14', '-3.13', '-3.12', '-3.11', '-3')) {
                            & py.exe $pyVer -m venv .venv 2>$null
                            if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $PythonPath)) {
                                $created = $true
                                break
                            }
                        }
                    }
                    if (-not $created -and (Get-Command python.exe -ErrorAction SilentlyContinue)) {
                        & python.exe -m venv .venv
                        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $PythonPath)) {
                            $created = $true
                        }
                    }
                    if (-not $created) {
                        throw '未找到合適的 Python 執行檔建立 .venv。請確認系統已安裝 Python 3.11+ 並加入 PATH。'
                    }
                }
                Write-Host '正在透過 .venv 安裝 Python 依賴套件 (pip install)...'
                & $PythonPath -m pip install -r requirements.txt
                if ($LASTEXITCODE -ne 0) { throw 'Python dependency installation failed.' }
                Push-Location ui_react
                try {
                    Write-Host '正在安裝前端依賴套件 (npm ci)...'
                    if (Get-Command npm.cmd -ErrorAction SilentlyContinue) {
                        & npm.cmd ci
                        if ($LASTEXITCODE -ne 0) {
                            Write-Host 'npm ci 失敗，嘗試 npm install...'
                            & npm.cmd install
                            if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' }
                        }
                    }
                    elseif (Get-Command npm -ErrorAction SilentlyContinue) {
                        & npm ci
                        if ($LASTEXITCODE -ne 0) {
                            Write-Host 'npm ci 失敗，嘗試 npm install...'
                            & npm install
                            if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' }
                        }
                    }
                    else {
                        throw '未找到 npm。請確認該主機已安裝 Node.js (含 npm) 並加入 PATH。'
                    }
                }
                finally { Pop-Location }
                Write-Host '正在安裝 Playwright Chromium...'
                & $PythonPath -m playwright install chromium
                if ($LASTEXITCODE -ne 0) { throw 'Browser dependency installation failed.' }
                Write-Host '[Ready] Program dependencies installed. Prepare this host database, files and configuration separately.'
            }
            'package' {
                if (-not (Test-Path -LiteralPath $PythonPath)) { throw 'Run setup first.' }
                & $PythonPath -m scripts.package_windows_runtime
                if ($LASTEXITCODE -ne 0) { throw 'Deployment packaging failed.' }
            }
        }
    }
    finally {
        if ($null -ne $lock) {
            $lock.Dispose()
        }
    }
}

if ($Action -ne 'menu') {
    try { Invoke-ManagerAction $Action; exit 0 }
    catch { Write-Host ('[Error] ' + $_.Exception.Message); exit 1 }
}
while ($true) {
    Write-Host "`nWindows 管理（切換主機前，請先整組停止舊主機）"
    Write-Host '1 啟動全部  2 停止全部  3 套用更新／整組重啟  4 只更新前端'
    Write-Host '5 狀態／版本  6 備份資料庫  7 安全升級資料庫  8 復原資料庫備份'
    Write-Host '9 首次安裝程式依賴  10 檢查程式環境  11 管理 root 帳號  0 離開'
    $choice = Read-Host '請選擇'
    if ($null -eq $choice -or $choice.Trim() -eq '0') { break }
    $actions = @{'1'='start';'2'='stop';'3'='update';'4'='frontend';'5'='status';'6'='database-backup';'7'='database-upgrade';'8'='database-restore';'9'='setup';'10'='check';'11'='root-maintenance'}
    $trimmed = $choice.Trim()
    if (-not $actions.ContainsKey($trimmed)) { continue }
    try { Invoke-ManagerAction $actions[$trimmed] }
    catch { Write-Host ('[Error] ' + $_.Exception.Message) }
}
