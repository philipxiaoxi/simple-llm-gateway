param(
    [string]$Server,
    [string]$Token,
    [int]$IntervalMinutes = 10,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$TaskName = "AgyUsageCollector"
$InstallDir = Join-Path $env:APPDATA "agy-usage"

if ($Uninstall) {
    try {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        Write-Host "Removed scheduled task $TaskName"
    } catch {
        Write-Host "Scheduled task $TaskName not found or already removed"
    }
    if (Test-Path -LiteralPath $InstallDir) {
        Remove-Item -LiteralPath $InstallDir -Recurse -Force
        Write-Host "Removed $InstallDir"
    } else {
        Write-Host "Install directory not found: $InstallDir"
    }
    exit 0
}

if (-not $Server) { throw "Missing -Server" }
if (-not $Token) { throw "Missing -Token" }
$Server = $Server.Trim().TrimEnd("/")
if ($IntervalMinutes -lt 1) { $IntervalMinutes = 1 }

function Find-Python {
    $candidates = @()
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) { $candidates += $pythonCmd.Source }
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        try {
            $pyPath = & $pyCmd.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $pyPath) {
                $candidates += ($pyPath | Select-Object -First 1).ToString().Trim()
            }
        } catch {}
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            try {
                $version = & $candidate -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
                if ($LASTEXITCODE -eq 0 -and $version) {
                    $parts = $version.ToString().Trim().Split(".")
                    if ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 9) { return $candidate }
                }
            } catch {}
        }
    }
    return $null
}

$PythonExe = Find-Python
if (-not $PythonExe) { throw "Python 3.9+ not found in PATH" }
$PythonwExe = Join-Path (Split-Path -Parent $PythonExe) "pythonw.exe"
if (-not (Test-Path -LiteralPath $PythonwExe)) { $PythonwExe = $PythonExe }

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$CollectorPath = Join-Path $InstallDir "antigravity_usage_collector.py"
$LocalCollector = Join-Path $PSScriptRoot "antigravity_usage_collector.py"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if ($LocalCollector -and (Test-Path -LiteralPath $LocalCollector)) {
    Copy-Item -LiteralPath $LocalCollector -Destination $CollectorPath -Force
} else {
    $DownloadUrl = "$Server/downloads/antigravity-usage-collector.py"
    Invoke-WebRequest -Uri $DownloadUrl -OutFile $CollectorPath -UseBasicParsing
}

$InstallerCopy = Join-Path $InstallDir "install-antigravity-collector.ps1"
if ($PSCommandPath -and (Test-Path -LiteralPath $PSCommandPath) -and ($PSCommandPath -ne $InstallerCopy)) {
    Copy-Item -LiteralPath $PSCommandPath -Destination $InstallerCopy -Force
}

$Config = @{ server = $Server; token = $Token } | ConvertTo-Json
$ConfigPath = Join-Path $InstallDir "config.json"
[System.IO.File]::WriteAllText($ConfigPath, $Config, (New-Object System.Text.UTF8Encoding($false)))

try {
    $Ping = Invoke-RestMethod -Uri "$Server/api/usage/ingest/ping" -Headers @{ Authorization = "Bearer $Token" } -UseBasicParsing -TimeoutSec 20
    Write-Host "Ping OK: account=$($Ping.account_name) source=$($Ping.source_name)"
} catch {
    throw "Ping failed: $($_.Exception.Message)"
}

Write-Host "Running first full backfill..."
& $PythonExe $CollectorPath --full
if ($LASTEXITCODE -ne 0) { throw "Initial collector run failed with exit code $LASTEXITCODE" }

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Arguments = "`"$CollectorPath`" --once"
$Action = New-ScheduledTaskAction -Execute $PythonwExe -Argument $Arguments
$LogonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$RepeatTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger @($LogonTrigger, $RepeatTrigger) -Principal $Principal -Settings $Settings -Description "Antigravity local usage collector" -Force | Out-Null
Write-Host "Installed scheduled task $TaskName (every $IntervalMinutes minutes)"
