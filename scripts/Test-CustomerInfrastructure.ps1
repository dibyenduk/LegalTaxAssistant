#requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateNotNullOrEmpty()]
    [string] $InfrastructureFile
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $InfrastructureFile -PathType Leaf)) {
    throw "Infrastructure handoff file not found: $InfrastructureFile"
}
$path = (Resolve-Path -LiteralPath $InfrastructureFile).ProviderPath
foreach ($tool in @('python', 'az')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "Install required tool: $tool. See README prerequisites."
    }
}
Write-Host 'Read-only infrastructure validation. No resources or deployment settings will be modified.'
& python (Join-Path $PSScriptRoot 'bootstrap.py') validate-infrastructure --infrastructure-file $path
if ($LASTEXITCODE -ne 0) {
    throw "Infrastructure validation failed (exit code $LASTEXITCODE). Resolve the reported error before deploying."
}
