<#
.SYNOPSIS
    Publish the daily deployment backup using the policy saved in Data Collector.
#>
param(
    [string]$DataRoot = 'C:\ProgramData\DataCollector',
    [string]$MongoTools = 'C:\mongodb-database-tools-windows-x86_64-100.20.0\bin',
    [string]$MongoUri,
    [string]$Database,
    [int]$RetentionDays,
    [string]$SiteRoot = 'C:\Sites\DataCollector'
)
$ErrorActionPreference = 'Stop'
$env:DC_ENV_FILE = Join-Path $DataRoot 'secrets\datacollector.env'
$program = Join-Path $SiteRoot 'current\venv\Scripts\data-collector.exe'
if (-not (Test-Path -LiteralPath $program -PathType Leaf)) {
    throw "Data Collector CLI was not found at $program"
}
$logDir = Join-Path $DataRoot 'logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir 'backup.log.txt'
$arguments = @(
    'backup', '--mongodump', (Join-Path $MongoTools 'mongodump.exe'),
    '--fallback-directory', (Join-Path $DataRoot 'backups')
)
if ($PSBoundParameters.ContainsKey('MongoUri')) { $arguments += @('--mongo-uri', $MongoUri) }
if ($PSBoundParameters.ContainsKey('Database')) { $arguments += @('--database', $Database) }
if ($PSBoundParameters.ContainsKey('RetentionDays')) {
    $arguments += @('--retention-days', [string]$RetentionDays)
}
# Windows PowerShell 5.1 reports native stderr as non-terminating errors.
$previous = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    $result = & $program @arguments 2>&1
    $code = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $previous
}
if ($code -ne 0 -or -not $result) {
    Add-Content $log "$(Get-Date -Format s)  Backup failed (exit $code)"
    throw "Data Collector backup failed (exit $code)"
}
Add-Content $log "$(Get-Date -Format s)  OK $result"
