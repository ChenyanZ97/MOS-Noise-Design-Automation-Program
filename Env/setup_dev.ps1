[CmdletBinding()]
param(
    [string]$Python,
    [string]$VenvPath,
    [string]$Ngspice,
    [string]$Wheelhouse,
    [switch]$CheckOnly,
    [switch]$Run
)
$ErrorActionPreference = 'Stop'
$arguments = @((Join-Path $PSScriptRoot 'setup_dev.py'))
if ($VenvPath) { $arguments += @('--venv', $VenvPath) }
if ($Ngspice) { $arguments += @('--ngspice', $Ngspice) }
if ($Wheelhouse) { $arguments += @('--wheelhouse', $Wheelhouse) }
if ($CheckOnly) { $arguments += '--check-only' }
if ($Run) { $arguments += '--run' }
if ($Python) {
    & $Python @arguments
} else {
    $target = if ($VenvPath) { $VenvPath } else { Join-Path (Split-Path $PSScriptRoot) '.venv' }
    $existing = Join-Path $target 'Scripts/python.exe'
    if (Test-Path -LiteralPath $existing) {
        & $existing @arguments
    } else {
        & py -3.14 @arguments
    }
}
if ($LASTEXITCODE -ne 0) { throw "Development setup failed (exit $LASTEXITCODE)." }
