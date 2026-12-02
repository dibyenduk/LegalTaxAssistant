#requires -Version 7.0
$ErrorActionPreference = 'Stop'
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$checks = 0
$temporary = Join-Path ([System.IO.Path]::GetTempPath()) "legal-tax-deploy-$([guid]::NewGuid())"
$scriptDirectory = Join-Path $temporary 'scripts'
$configDirectory = Join-Path $temporary 'config'
New-Item $scriptDirectory, $configDirectory -ItemType Directory | Out-Null
$deployment = Join-Path $scriptDirectory 'Deploy-LegalTaxAssistant.ps1'
$bootstrap = Join-Path $scriptDirectory 'bootstrap.ps1'
$example = Join-Path $configDirectory 'deployment.example.json'
$settingsPath = Join-Path $configDirectory 'deployment.json'
$handoffPath = Join-Path $configDirectory 'customer infrastructure.json'
Copy-Item (Join-Path $root 'scripts\Deploy-LegalTaxAssistant.ps1') $deployment
Copy-Item (Join-Path $root 'config\deployment.example.json') $example
'{}' | Set-Content -LiteralPath $handoffPath
@'
param([string] $Phase)
$global:DeploymentTest.calls.Add("bootstrap $Phase")
$global:LASTEXITCODE = if (
    ($global:DeploymentTest.failure -eq 'bootstrap' -and $Phase -eq 'validate-config') -or
    ($global:DeploymentTest.failure -eq 'preprovision' -and $Phase -eq 'preprovision')
) { 1 } else { 0 }
if ($Phase -eq 'preprovision' -and $LASTEXITCODE -eq 0) {
    foreach ($entry in $global:DeploymentTest.generatedValues.GetEnumerator()) {
        $global:DeploymentTest.values[$entry.Key] = $entry.Value
    }
}
'@ | Set-Content -LiteralPath $bootstrap

function Assert-Contract {
    param([bool] $Condition, [string] $Message)
    if (-not $Condition) { throw $Message }
    $script:checks++
}

function global:az {
    param([Parameter(ValueFromRemainingArguments)] [string[]] $Arguments)
    $state = $global:DeploymentTest
    $command = $Arguments -join ' '
    $state.calls.Add("az $command")
    $global:LASTEXITCODE = if ($state.failure -eq 'az-login' -and $Arguments[0] -eq 'login') { 1 } else { 0 }
}

function global:azd {
    param([Parameter(ValueFromRemainingArguments)] [string[]] $Arguments)
    $state = $global:DeploymentTest
    $command = $Arguments -join ' '
    $state.calls.Add("azd $command")
    $global:LASTEXITCODE = 0
    if ($Arguments[0] -eq 'up') {
        $missing = @($state.generatedValues.Keys | Where-Object { -not $state.values[$_] })
        if ($missing.Count) { throw "missing required inputs: $($missing -join ', ')" }
    }
    if (($state.failure -eq 'azd-list' -and $Arguments[1] -eq 'list') -or
        ($state.failure -eq 'up' -and $Arguments[0] -eq 'up')) {
        $global:LASTEXITCODE = 1
        return
    }
    if ($command -eq 'env list --output json') {
        if ($state.existing) { '[{"Name":"client"}]' } else { '[]' }
    } elseif ($command -eq 'env get-values --output json') {
        ConvertTo-Json -InputObject $state.values -Compress
    }
}

try {
    $subscription = '22222222-2222-4222-8222-222222222222'
    $parameters = @{
        TenantId = '11111111-1111-4111-8111-111111111111'
        SubscriptionId = $subscription; EnvironmentName = 'client'; Location = 'westus3'
    }
    foreach ($case in @('default', 'explicit-demo', 'saved-demo', 'saved-settings', 'repeat',
        'infrastructure-relative', 'infrastructure-absolute', 'infrastructure-saved', 'infrastructure-reset',
        'infrastructure-missing', 'infrastructure-directory', 'infrastructure-demo',
        'mode-change', 'conflicting-markers', 'legacy', 'subscription-change', 'location-change',
        'bootstrap-failure', 'preprovision-failure', 'login-failure', 'list-failure', 'up-failure')) {
        if (Test-Path -LiteralPath $settingsPath) { Remove-Item -LiteralPath $settingsPath }
        $global:DeploymentTest = @{
            calls = [System.Collections.Generic.List[string]]::new()
            existing = $false; failure = ''
            values = @{ AZURE_SUBSCRIPTION_ID = $subscription; AZURE_LOCATION = 'westus3'; AZURE_DEPLOYMENT_MODE = 'Standard' }
            generatedValues = @{
                AZURE_CONTAINER_REGISTRY_NAME = 'acrclient'
                BOOTSTRAP_FOUNDRY_ACCOUNT_NAME = 'aif-client'
                BOOTSTRAP_FOUNDRY_LOCATION = 'northcentralus'
                AZURE_AI_PROJECT_ENDPOINT = 'https://aif-client.services.ai.azure.com/api/projects/legal-tax'
                BOOTSTRAP_FOUNDRY_PROJECT_NAME = 'legal-tax'
                BOOTSTRAP_FOUNDRY_RESOURCE_GROUP = 'rg-client'
                AZURE_AI_MODEL_DEPLOYMENT_NAME = 'gpt-5.1'
                BOOTSTRAP_MODEL_NAME = 'gpt-5.1'
                BOOTSTRAP_MODEL_VERSION = '2025-11-13'
            }
        }
        $state = $global:DeploymentTest
        $arguments = $parameters.Clone()
        $settings = Get-Content -LiteralPath $example -Raw | ConvertFrom-Json -AsHashtable
        if ($case -eq 'explicit-demo') { $arguments.Mode = 'Demo' }
        if ($case -eq 'saved-demo') { $settings.mode = 'Demo' }
        if ($case -eq 'saved-settings') {
            $settings.modelName = 'client-model'
            $settings.usersFile = 'config\client-users.json'
        }
        switch ($case) {
            'infrastructure-relative' { $arguments.InfrastructureFile = 'config\customer infrastructure.json' }
            'infrastructure-absolute' {
                $settings.infrastructureFile = 'previous-handoff.json'
                $arguments.InfrastructureFile = $handoffPath
            }
            'infrastructure-saved' { $settings.infrastructureFile = $handoffPath }
            'infrastructure-reset' {
                $settings.infrastructureFile = $handoffPath
                $arguments.InfrastructureFile = ''
            }
            'infrastructure-missing' { $arguments.InfrastructureFile = 'missing-handoff.json' }
            'infrastructure-directory' { $arguments.InfrastructureFile = $configDirectory }
            'infrastructure-demo' {
                $arguments.Mode = 'Demo'
                $arguments.InfrastructureFile = $handoffPath
            }
        }
        if ($case -ne 'default') { $settings | ConvertTo-Json | Set-Content -LiteralPath $settingsPath }
        if ($case -in @('repeat', 'mode-change', 'conflicting-markers', 'legacy', 'subscription-change', 'location-change')) {
            $state.existing = $true
        }
        switch ($case) {
            'mode-change' { $arguments.Mode = 'Demo' }
            'conflicting-markers' { $state.values.BOOTSTRAP_DEPLOYMENT_MODE = 'Demo' }
            'legacy' {
                $state.values.Remove('AZURE_DEPLOYMENT_MODE')
                $state.values.AZURE_COSMOS_ENDPOINT = 'https://legacy.documents.azure.com'
            }
            'subscription-change' { $state.values.AZURE_SUBSCRIPTION_ID = 'other' }
            'location-change' { $state.values.AZURE_LOCATION = 'eastus' }
            'bootstrap-failure' { $state.failure = 'bootstrap' }
            'preprovision-failure' { $state.failure = 'preprovision' }
            'login-failure' { $state.failure = 'az-login' }
            'list-failure' { $state.failure = 'azd-list' }
            'up-failure' { $state.failure = 'up' }
        }
        $failed = $false
        $failure = ''
        try { & $deployment @arguments | Out-Null } catch { $failed = $true; $failure = $_.Exception.Message }
        $shouldFail = $case -notin @('default', 'explicit-demo', 'saved-demo', 'saved-settings', 'repeat',
            'infrastructure-relative', 'infrastructure-absolute', 'infrastructure-saved', 'infrastructure-reset')
        Assert-Contract ($failed -eq $shouldFail) "Unexpected result for ${case}: $failure"
        $calls = $state.calls
        if ($shouldFail) {
            if ($case -ne 'up-failure') {
                Assert-Contract (-not $calls.Contains('azd up --no-prompt')) "$case must stop before deployment."
            }
            if ($case -in @('mode-change', 'conflicting-markers', 'legacy', 'subscription-change', 'location-change', 'bootstrap-failure', 'list-failure',
                'infrastructure-missing', 'infrastructure-directory', 'infrastructure-demo')) {
                Assert-Contract (@($calls | Where-Object { $_ -like 'az login*' -or $_ -like 'az provider*' }).Count -eq 0) "$case must fail before Azure login/provider writes."
            }
            continue
        }
        $saved = Get-Content -LiteralPath $settingsPath -Raw | ConvertFrom-Json -AsHashtable
        $expectedMode = if ($case -in @('explicit-demo', 'saved-demo')) { 'Demo' } else { 'Standard' }
        Assert-Contract ($saved.mode -eq $expectedMode) "$case must persist its selected mode."
        $expectedFile = switch ($case) {
            'infrastructure-relative' { 'config\customer infrastructure.json' }
            'infrastructure-absolute' { $handoffPath }
            'infrastructure-saved' { $handoffPath }
            default { '' }
        }
        Assert-Contract ($saved.infrastructureFile -eq $expectedFile) "$case must persist the supplied, saved or default infrastructure setting."
        Assert-Contract ($calls.Contains("azd env set BOOTSTRAP_DEPLOYMENT_MODE $expectedMode")) 'Persist mode before the first Azure deployment.'
        Assert-Contract (@($calls | Where-Object { $_ -eq 'azd up --no-prompt' }).Count -eq 1) 'Exactly one azd up implements the whole deployment.'
        Assert-Contract ($calls.IndexOf('bootstrap validate-config') -lt $calls.IndexOf("az login --tenant $($parameters.TenantId) --output none")) 'Validate local inputs before login.'
        Assert-Contract (@($calls | Where-Object { $_ -like 'az provider register*' }).Count -eq 6) 'The wrapper registers every required provider.'
        Assert-Contract ($calls.IndexOf("azd env set BOOTSTRAP_DEPLOYMENT_MODE $expectedMode") -lt $calls.IndexOf('azd up --no-prompt')) 'Lock the mode before azd up.'
        Assert-Contract (@($calls | Where-Object { $_ -eq 'bootstrap preprovision' }).Count -eq 1) 'Prepare all required Bicep inputs once before starting azd.'
        Assert-Contract ($calls.IndexOf('bootstrap preprovision') -lt $calls.IndexOf('azd up --no-prompt')) 'Bootstrap must run before azd resolves required inputs.'
        Assert-Contract ($calls.IndexOf("azd env set AZURE_LOCATION westus3") -lt $calls.IndexOf('bootstrap preprovision')) 'Prepare inputs for the selected environment and location.'
        foreach ($provider in @('Microsoft.App', 'Microsoft.CognitiveServices', 'Microsoft.ContainerRegistry',
            'Microsoft.DocumentDB', 'Microsoft.Network', 'Microsoft.OperationalInsights')) {
            Assert-Contract ($calls.IndexOf("az provider register --namespace $provider --wait --output none") -lt $calls.IndexOf('bootstrap preprovision')) 'Providers must be registered before bootstrap resource discovery/setup.'
        }
        if ($case -eq 'repeat') {
            Assert-Contract (@($calls | Where-Object { $_ -like 'azd env new*' }).Count -eq 0) 'Repeat deploy selects the existing environment.'
        } else {
            Assert-Contract ($calls.Contains("azd env new client --subscription $subscription --location westus3 --no-prompt")) 'Environment creation must receive location/subscription without more prompts.'
        }
        if ($case -eq 'saved-settings') {
            Assert-Contract ($saved.modelName -eq 'client-model' -and $saved.usersFile -eq 'config\client-users.json') 'Preserve customer settings.'
        }
    }
    Write-Host "Passed $checks single-command deployment checks with mocked CLI/bootstrap; no Azure resources were modified."
} finally {
    foreach ($path in @($settingsPath, $example, $handoffPath, $bootstrap, $deployment)) {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
    Remove-Item -LiteralPath $scriptDirectory, $configDirectory, $temporary
    Remove-Item Function:\az, Function:\azd
    Remove-Variable -Name DeploymentTest -Scope Global
}
