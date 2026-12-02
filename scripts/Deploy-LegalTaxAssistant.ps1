#requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [guid] $TenantId,
    [Parameter(Mandatory)]
    [guid] $SubscriptionId,
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,62}[a-zA-Z0-9])?$')]
    [string] $EnvironmentName,
    [Parameter(Mandatory)]
    [ValidateNotNullOrEmpty()]
    [string] $Location,
    [ValidateSet('Standard', 'Demo')]
    [string] $Mode,
    [AllowEmptyString()]
    [string] $InfrastructureFile
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent

function Invoke-Checked {
    param([string] $File, [string[]] $Arguments)
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$File $($Arguments[0]) failed. Fix the reported error, then rerun the same deployment command." }
}

function Get-AzdJson {
    param([string[]] $Arguments)
    $text = Invoke-Checked -File 'azd' -Arguments $Arguments
    return ,(($text -join "`n") | ConvertFrom-Json -AsHashtable)
}

Push-Location $root
try {
    foreach ($tool in @('az', 'azd', 'python', 'pwsh')) {
        if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "Install required tool: $tool. See README prerequisites." }
    }
    $path = Join-Path $root 'config\deployment.json'
    if (-not (Test-Path -LiteralPath $path)) {
        Copy-Item (Join-Path $root 'config\deployment.example.json') $path
        Write-Host 'Created default deployment settings. Review config\deployment.json before using client data.'
    }
    $settings = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json -AsHashtable
    if ($settings -isnot [hashtable]) { throw 'Deployment settings must be a JSON object.' }
    if ($Mode) { $settings.mode = $Mode }
    if ($PSBoundParameters.ContainsKey('InfrastructureFile')) {
        if ($InfrastructureFile -and -not (Test-Path -LiteralPath $InfrastructureFile -PathType Leaf)) {
            throw "Infrastructure handoff file not found: $InfrastructureFile"
        }
        $settings.infrastructureFile = $InfrastructureFile
    }
    if ($settings.mode -notin @('Standard', 'Demo')) { throw 'mode must be Standard or Demo.' }
    if ($settings.mode -eq 'Demo' -and $settings.infrastructureFile) { throw 'Demo mode cannot use a shared infrastructure handoff.' }

    $environments = Get-AzdJson @('env', 'list', '--output', 'json')
    $existing = @($environments | Where-Object { $_.Name -eq $EnvironmentName })
    if ($existing.Count) {
        Invoke-Checked 'azd' @('env', 'select', $EnvironmentName)
        $values = Get-AzdJson @('env', 'get-values', '--output', 'json')
        foreach ($entry in @{ AZURE_SUBSCRIPTION_ID = "$SubscriptionId"; AZURE_LOCATION = $Location }.GetEnumerator()) {
            if ($values[$entry.Key] -and $values[$entry.Key] -ne $entry.Value) { throw "Existing environment $($entry.Key) differs. Use its original values or a new environment." }
        }
        $previousModes = @($values.AZURE_DEPLOYMENT_MODE, $values.BOOTSTRAP_DEPLOYMENT_MODE | Where-Object { $_ })
        if (@($previousModes | Where-Object { $_ -ne $settings.mode }).Count -or
            (-not $previousModes.Count -and $values.AZURE_COSMOS_ENDPOINT)) {
            throw 'Cannot change modes or automatically adopt a legacy deployment. Use a new environment name.'
        }
    }
    $settings | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $path -Encoding utf8
    Invoke-Checked (Join-Path $PSScriptRoot 'bootstrap.ps1') @('validate-config')
    if ($settings.mode -eq 'Demo') {
        Write-Warning 'DEMO: Cosmos accepts public network connections from all networks (Entra/RBAC authentication remains required). MCP has no caller authorization. Use non-sensitive test data only.'
    }
    Invoke-Checked 'az' @('login', '--tenant', "$TenantId", '--output', 'none')
    Invoke-Checked 'az' @('account', 'set', '--subscription', "$SubscriptionId")
    Invoke-Checked 'azd' @('auth', 'login', '--tenant-id', "$TenantId")
    if (-not $existing.Count) {
        Invoke-Checked 'azd' @('env', 'new', $EnvironmentName, '--subscription', "$SubscriptionId", '--location', $Location, '--no-prompt')
    }
    Invoke-Checked 'azd' @('env', 'set', 'AZURE_TENANT_ID', "$TenantId")
    Invoke-Checked 'azd' @('env', 'set', 'AZURE_SUBSCRIPTION_ID', "$SubscriptionId")
    Invoke-Checked 'azd' @('env', 'set', 'AZURE_LOCATION', $Location)
    Invoke-Checked 'azd' @('env', 'set', 'BOOTSTRAP_DEPLOYMENT_MODE', $settings.mode)
    foreach ($provider in @('Microsoft.App', 'Microsoft.CognitiveServices', 'Microsoft.ContainerRegistry',
        'Microsoft.DocumentDB', 'Microsoft.Network', 'Microsoft.OperationalInsights')) {
        Invoke-Checked 'az' @('provider', 'register', '--namespace', $provider, '--wait', '--output', 'none')
    }
    Write-Host 'Preparing shared infrastructure and required registry/Foundry/model inputs before azd starts.'
    Invoke-Checked (Join-Path $PSScriptRoot 'bootstrap.ps1') @('preprovision')
    Invoke-Checked 'azd' @('up', '--no-prompt')
    Write-Host 'Deployment steps completed. Test real Requestor/Legal/Tax user flows and delegated WorkIQ access as described in README.'
} finally { Pop-Location }
