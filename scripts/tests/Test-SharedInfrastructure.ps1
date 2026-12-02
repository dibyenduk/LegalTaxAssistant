$ErrorActionPreference = 'Stop'
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$setup = Join-Path $root 'scripts\setup-shared-infrastructure.ps1'
$checks = 0
$subscription = '22222222-2222-4222-8222-222222222222'
$baseId = "/subscriptions/$subscription/resourceGroups/rg-shared/providers"
$vnetId = "$baseId/Microsoft.Network/virtualNetworks/vnet-client"
$environmentId = "$baseId/Microsoft.App/managedEnvironments/cae-client"
$zoneId = "$baseId/Microsoft.Network/privateDnsZones/privatelink.documents.azure.com"
$ids = @{
    vnetResourceId = $vnetId
    containerAppsSubnetResourceId = "$vnetId/subnets/container-apps"
    privateEndpointSubnetResourceId = "$vnetId/subnets/private-endpoints"
    containerAppsEnvironmentResourceId = $environmentId
    cosmosPrivateDnsZoneResourceId = $zoneId
    location = 'westus3'
}
$ownedTags = @{ 'legal-tax-shared-infrastructure' = 'true' }
$vnet = @{
    id = $vnetId; type = 'Microsoft.Network/virtualNetworks'; name = 'vnet-client'
    tags = $ownedTags; location = 'westus3'
    properties = @{
        provisioningState = 'Succeeded'; addressSpace = @{ addressPrefixes = @('10.97.0.0/16') }
        subnets = @(
            @{ name = 'container-apps'; properties = @{
                addressPrefix = '10.97.0.0/23'; delegations = @(@{ properties = @{ serviceName = 'Microsoft.App/environments' } })
            } },
            @{ name = 'private-endpoints'; properties = @{
                addressPrefix = '10.97.2.0/24'; privateEndpointNetworkPolicies = 'Disabled'
            } }
        )
    }
}
$environment = @{
    id = $environmentId; type = 'Microsoft.App/managedEnvironments'; name = 'cae-client'
    tags = $ownedTags; location = 'westus3'
    properties = @{
        provisioningState = 'Succeeded'
        vnetConfiguration = @{ infrastructureSubnetId = $ids.containerAppsSubnetResourceId; internal = $false }
        workloadProfiles = @(@{ name = 'Consumption'; workloadProfileType = 'Consumption' })
    }
}
$zone = @{ id = $zoneId; type = 'Microsoft.Network/privateDnsZones'; name = 'privatelink.documents.azure.com'; tags = $ownedTags }
$workspace = @{ id = "$baseId/Microsoft.OperationalInsights/workspaces/log-client"; type = 'Microsoft.OperationalInsights/workspaces'; name = 'log-client'; tags = $ownedTags }
$global:SharedSetupTest = @{
    subscription = $subscription; vnet = $vnet; environment = $environment
    zone = $zone; workspace = $workspace; vnetId = $vnetId; ids = $ids
}

function Assert-Contract {
    param([bool] $Condition, [string] $Message)
    if (-not $Condition) { throw $Message }
    $script:checks++
}

function global:az {
    param([Parameter(ValueFromRemainingArguments)] [string[]] $Arguments)
    $state = $global:SharedSetupTest
    $state.calls.Add($Arguments)
    $global:LASTEXITCODE = 0
    $result = $null
    switch ($Arguments[0]) {
        'account' { $result = @{ id = $state.subscription } }
        'provider' { $result = @{ registrationState = 'Registered' } }
        'group' {
            $result = if ($Arguments[1] -eq 'exists') { $state.mode -ne 'create' } else { @{ name = 'rg-shared' } }
        }
        'resource' {
            $result = switch ($state.mode) {
                'repeat' { @($state.vnet, $state.environment, $state.zone, $state.workspace) }
                'partial' { @($state.vnet, $state.workspace) }
                'unowned' { @(@{ id = $state.vnetId; name = 'vnet-client'; type = 'Microsoft.Network/virtualNetworks'; tags = @{} }) }
                default { @() }
            }
        }
        'rest' {
            $url = $Arguments[[Array]::IndexOf($Arguments, '--url') + 1]
            $result = if ($url.Contains('/virtualNetworks/')) { $state.vnet } else { $state.environment }
        }
        'network' {
            $result = @(@{ name = 'link-client'; virtualNetwork = @{ id = $state.vnetId };
                provisioningState = 'Succeeded'; virtualNetworkLinkState = 'Completed' })
        }
        'deployment' {
            $path = $Arguments[[Array]::IndexOf($Arguments, '--parameters') + 1].Substring(1)
            $state.parameters = (Get-Content -LiteralPath $path -Raw | ConvertFrom-Json -AsHashtable).parameters
            if ($state.mode -eq 'failed') { $global:LASTEXITCODE = 1; return }
            $result = @{ properties = @{ provisioningState = 'Succeeded'; outputs = @{
                infrastructure = @{ value = $state.ids }
            } } }
            if ($state.mode -eq 'bad-output') { $result.properties.outputs.infrastructure.value = @{} }
        }
        default { throw "Unexpected Azure command: $($Arguments -join ' ')" }
    }
    ConvertTo-Json -InputObject $result -Depth 20 -Compress
}

$configPath = [System.IO.Path]::GetTempFileName()
try {
    foreach ($scenario in @('create', 'repeat', 'partial', 'repeat-display-environment', 'repeat-display-vnet')) {
        $mode = if ($scenario.StartsWith('repeat-')) { 'repeat' } else { $scenario }
        $environment.location = if ($scenario -eq 'repeat-display-environment') { 'West US 3' } else { 'westus3' }
        $vnet.location = if ($scenario -eq 'repeat-display-vnet') { 'West US 3' } else { 'westus3' }
        $calls = [System.Collections.Generic.List[object]]::new()
        $global:SharedSetupTest.mode = $mode
        $global:SharedSetupTest.calls = $calls
        $messages = @()
        $result = & $setup -SubscriptionId $subscription -ResourceGroupName 'rg-shared' -Location 'westus3' -Name 'client' -OutputPath $configPath -InformationVariable messages
        $progress = ($messages | ForEach-Object { $_.MessageData.ToString() }) -join "`n"
        Assert-Contract ($progress -match '\[\d{2}:\d{2}:\d{2}\] Checking Azure CLI access') 'Report the first Azure operation before waiting for it.'
        Assert-Contract ($progress.Contains('10.97.0.0/16') -and $progress.Contains('10.97.0.0/23') -and $progress.Contains('10.97.2.0/24')) 'Show the selected network ranges.'
        Assert-Contract ($progress.Contains("Deployments -> shared-client")) 'Provide the deployment monitoring location.'
        Assert-Contract ($progress.Contains('Writing infrastructure handoff')) 'Report the handoff-writing phase.'
        Assert-Contract ($result -is [hashtable]) 'Progress messages must not pollute the returned infrastructure object.'
        $parameters = $global:SharedSetupTest.parameters
        $saved = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json -AsHashtable
        Assert-Contract ($saved.Count -eq 6) 'Handoff contains only five IDs and location, never deployment settings.'
        foreach ($key in $ids.Keys) {
            Assert-Contract ($saved[$key] -eq $ids[$key]) "Export the actual $key value."
        }
        Assert-Contract ($result.containerAppsEnvironmentResourceId -eq $environmentId) 'Return reusable IDs.'
        if ($mode -eq 'create') {
            Assert-Contract ($parameters.createVnet.value -and $parameters.createEnvironment.value -and $parameters.createDnsZone.value -and $parameters.createDnsLink.value) 'Create all absent infrastructure.'
        } elseif ($mode -eq 'repeat') {
            foreach ($flag in @('createVnet', 'createEnvironment', 'createDnsZone', 'createDnsLink', 'createLogAnalytics')) {
                Assert-Contract ($parameters[$flag].value -eq $false) "Repeat setup must skip existing $flag resources."
            }
        } else {
            Assert-Contract (-not $parameters.createVnet.value -and -not $parameters.createLogAnalytics.value -and $parameters.createEnvironment.value -and $parameters.createDnsZone.value) 'Partial recovery must create only missing components.'
        }
    }
    $environment.location = 'westus3'
    $vnet.location = 'westus3'
    $environmentCases = @(
        @{ Target = $environment; Key = 'location'; Value = 'eastus'; Error = "location 'eastus'.*'westus3'" },
        @{ Target = $environment.properties.vnetConfiguration; Key = 'infrastructureSubnetId'; Value = '/other/subnet'; Error = "subnet '/other/subnet'" },
        @{ Target = $environment.properties.vnetConfiguration; Key = 'internal'; Value = $true; Error = 'internal.*public ingress' },
        @{ Target = $environment.properties; Key = 'publicNetworkAccess'; Value = 'Disabled'; Error = 'publicNetworkAccess.*Disabled' },
        @{ Target = $environment.properties; Key = 'workloadProfiles'; Value = @(); Error = 'Consumption workload profile' }
    )
    foreach ($case in $environmentCases) {
        $target = $case.Target
        $hadKey = $target.ContainsKey($case.Key)
        $original = $target[$case.Key]
        try {
            $target[$case.Key] = $case.Value
            $global:SharedSetupTest.mode = 'repeat'
            $calls = [System.Collections.Generic.List[object]]::new()
            $global:SharedSetupTest.calls = $calls
            $before = Get-Content -LiteralPath $configPath -Raw
            $failure = ''
            try { & $setup -SubscriptionId $subscription -ResourceGroupName 'rg-shared' -Location 'westus3' -Name 'client' -OutputPath $configPath | Out-Null }
            catch { $failure = $_.Exception.Message }
            Assert-Contract ($failure -match $case.Error) "Report the precise incompatible environment field: $($case.Key). Actual: $failure"
            Assert-Contract (@($calls | Where-Object { $_[0] -eq 'deployment' }).Count -eq 0) 'Incompatible environments must fail before deployment.'
            Assert-Contract ((Get-Content -LiteralPath $configPath -Raw) -eq $before) 'Incompatible environments must not change the handoff.'
        } finally {
            if ($hadKey) { $target[$case.Key] = $original } else { $target.Remove($case.Key) }
        }
    }
    foreach ($mode in @('failed', 'bad-output', 'unowned')) {
        $calls = [System.Collections.Generic.List[object]]::new()
        $global:SharedSetupTest.mode = $mode
        $global:SharedSetupTest.calls = $calls
        $before = Get-Content -LiteralPath $configPath -Raw
        $failed = $false
        try { & $setup -SubscriptionId $subscription -ResourceGroupName 'rg-shared' -Location 'westus3' -Name 'client' -OutputPath $configPath | Out-Null }
        catch { $failed = $true }
        Assert-Contract $failed "Mode $mode must fail explicitly."
        Assert-Contract ((Get-Content -LiteralPath $configPath -Raw) -eq $before) 'Failure must not change handoff configuration.'
    }
    $mode = 'create'
    $calls = [System.Collections.Generic.List[object]]::new()
    $global:SharedSetupTest.mode = $mode
    $global:SharedSetupTest.calls = $calls
    $before = Get-Content -LiteralPath $configPath -Raw
    & $setup -SubscriptionId $subscription -ResourceGroupName 'rg-shared' -Location 'westus3' -Name 'client' -OutputPath $configPath -WhatIf | Out-Null
    Assert-Contract (@($calls | Where-Object { $_[0] -eq 'deployment' -or ($_[0] -eq 'group' -and $_[1] -eq 'create') }).Count -eq 0) 'WhatIf must not write Azure.'
    Assert-Contract ((Get-Content -LiteralPath $configPath -Raw) -eq $before) 'WhatIf must not change application configuration.'
    foreach ($cidr in @('bad-cidr', '10.97.1.0/16', '20.0.0.0/8')) {
        $calls = [System.Collections.Generic.List[object]]::new()
        $global:SharedSetupTest.calls = $calls
        $failed = $false
        try { & $setup -SubscriptionId $subscription -ResourceGroupName 'rg-shared' -Location 'westus3' -Name 'client' -VnetAddressPrefix $cidr -OutputPath $configPath | Out-Null }
        catch { $failed = $true }
        Assert-Contract ($failed -and $calls.Count -eq 0) 'Invalid CIDRs must fail before Azure calls.'
    }
    foreach ($cidrs in @(@('172.16.0.0/16', '172.16.0.0/27', '172.16.1.0/29'), @('192.168.0.0/16', '192.168.0.0/27', '192.168.1.0/29'))) {
        $calls = [System.Collections.Generic.List[object]]::new()
        $global:SharedSetupTest.calls = $calls
        & $setup -SubscriptionId $subscription -ResourceGroupName 'rg-shared' -Location 'westus3' -Name 'client' -OutputPath $configPath -VnetAddressPrefix $cidrs[0] -ContainerAppsSubnetPrefix $cidrs[1] -PrivateEndpointSubnetPrefix $cidrs[2] -WhatIf | Out-Null
        Assert-Contract ($calls.Count -gt 0) 'All RFC1918 families must pass local CIDR validation.'
    }
    Write-Host "Passed $checks shared setup/handoff checks with mocked Azure CLI; no Azure resources were modified."
} finally {
    Remove-Item -LiteralPath $configPath -Force
    Remove-Item Function:\az
    Remove-Variable -Name SharedSetupTest -Scope Global
}
