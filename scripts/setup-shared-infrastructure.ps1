#requires -Version 7.0
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-fA-F-]{36}$')]
    [string] $SubscriptionId,
    [Parameter(Mandatory)]
    [string] $ResourceGroupName,
    [Parameter(Mandatory)]
    [string] $Location,
    [Parameter(Mandatory)]
    [ValidatePattern('^(?!.*--)[a-z][a-z0-9-]{1,28}[a-z0-9]$')]
    [string] $Name,
    [string] $VnetAddressPrefix = '10.97.0.0/16',
    [string] $ContainerAppsSubnetPrefix = '10.97.0.0/23',
    [string] $PrivateEndpointSubnetPrefix = '10.97.2.0/24',
    [string] $OutputPath = (Join-Path (Split-Path $PSScriptRoot -Parent) '.azure\shared-infrastructure.json')
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent

function Write-SetupStatus {
    param([string] $Message)
    Write-Host ('[{0:HH:mm:ss}] {1}' -f (Get-Date), $Message)
}

function Test-LocationMatch {
    param([string] $ActualLocation, [string] $ExpectedLocation)
    return $ActualLocation.Replace(' ', '') -ieq $ExpectedLocation.Replace(' ', '')
}

function Invoke-AzJson {
    param([string[]] $Arguments)
    $output = & az @Arguments --only-show-errors --output json
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed: $($Arguments[0]) $($Arguments[1]). Fix the reported error before retrying." }
    return ,(($output -join "`n") | ConvertFrom-Json -AsHashtable)
}

function Get-CidrRange {
    param([string] $Cidr)
    if ($Cidr -notmatch '^(\d{1,3}(?:\.\d{1,3}){3})/(\d{1,2})$') { throw "Invalid IPv4 CIDR: $Cidr" }
    $prefix = [int] $Matches[2]
    $address = $null
    if ($prefix -gt 32 -or -not [System.Net.IPAddress]::TryParse($Matches[1], [ref] $address) -or $address.ToString() -ne $Matches[1]) { throw "Invalid IPv4 CIDR: $Cidr" }
    $bytes = $address.GetAddressBytes()
    $start = [uint64] $bytes[0] * 16777216 + [uint64] $bytes[1] * 65536 + [uint64] $bytes[2] * 256 + $bytes[3]
    $size = [uint64] [Math]::Pow(2, 32 - $prefix)
    if ($start % $size) { throw "CIDR must not contain host bits: $Cidr" }
    $end = $start + $size - 1
    $private = ($start -ge 0x0A000000 -and $end -le 0x0AFFFFFF) -or
        ($start -ge 2886729728 -and $end -le 2887778303) -or
        ($start -ge 3232235520 -and $end -le 3232301055)
    if (-not $private) { throw "CIDR must use RFC1918 private IPv4 space: $Cidr" }
    return @{ Start = $start; End = $end; Prefix = $prefix }
}

function Assert-Owned {
    param([hashtable] $Resource)
    if ($Resource -and $Resource.tags.'legal-tax-shared-infrastructure' -ne 'true') {
        throw "Resource $($Resource.id) was not created by this shared setup. Pass its IDs directly to application deployment instead of adopting it."
    }
}

function Assert-Ready {
    param([hashtable] $Resource)
    if ($Resource.properties.provisioningState -ne 'Succeeded') { throw "Resource $($Resource.id) is not ready. Wait for provisioning or resolve its failure." }
}

function Get-ExistingResource {
    param([string] $Type, [string] $ResourceName)
    $matches = @($resources | Where-Object { $_.type -eq $Type -and $_.name -eq $ResourceName })
    if ($matches.Count -gt 1) { throw "Multiple matching resources: $Type/$ResourceName" }
    if ($matches.Count) { return $matches[0] }
    return $null
}

function Get-ArmResource {
    param([string] $Id, [string] $Api)
    return Invoke-AzJson -Arguments @('rest', '--method', 'get', '--url', "https://management.azure.com${Id}?api-version=$Api", '--subscription', $SubscriptionId)
}

$vnetRange = Get-CidrRange $VnetAddressPrefix
$appRange = Get-CidrRange $ContainerAppsSubnetPrefix
$endpointRange = Get-CidrRange $PrivateEndpointSubnetPrefix
foreach ($subnet in @($appRange, $endpointRange)) {
    if ($subnet.Start -lt $vnetRange.Start -or $subnet.End -gt $vnetRange.End) { throw 'Both subnets must be inside the VNet CIDR.' }
}
if ($appRange.Start -le $endpointRange.End -and $endpointRange.Start -le $appRange.End) { throw 'Subnet CIDRs must not overlap.' }
if ($appRange.Prefix -gt 27 -or $endpointRange.Prefix -gt 29) { throw 'Use /27 or larger for Container Apps and /29 or larger for private endpoints.' }
if ($appRange.Start -le 2887778303 -and $appRange.End -ge 2887647232) { throw 'The app subnet overlaps a reserved Container Apps range.' }

$OutputPath = [System.IO.Path]::GetFullPath($OutputPath)

$baseId = "/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroupName/providers"
$vnetId = "$baseId/Microsoft.Network/virtualNetworks/vnet-$Name"
$appSubnetId = "$vnetId/subnets/container-apps"
$endpointSubnetId = "$vnetId/subnets/private-endpoints"
$environmentId = "$baseId/Microsoft.App/managedEnvironments/cae-$Name"
$zoneId = "$baseId/Microsoft.Network/privateDnsZones/privatelink.documents.azure.com"

Push-Location $root
try {
    Write-SetupStatus "Shared setup: $ResourceGroupName in $Location (subscription $SubscriptionId)."
    Write-SetupStatus "CIDRs: VNet $VnetAddressPrefix; Container Apps $ContainerAppsSubnetPrefix; private endpoints $PrivateEndpointSubnetPrefix."
    Write-SetupStatus 'Checking Azure CLI access. Sign in with az login first if authentication fails.'
    Invoke-AzJson -Arguments @('account', 'show', '--subscription', $SubscriptionId) | Out-Null
    foreach ($provider in @('Microsoft.Network', 'Microsoft.App', 'Microsoft.OperationalInsights')) {
        Write-SetupStatus "Checking provider registration: $provider."
        $registration = Invoke-AzJson -Arguments @('provider', 'show', '--namespace', $provider, '--subscription', $SubscriptionId)
        if ($registration.registrationState -ne 'Registered') { throw "Register $provider before running shared setup." }
    }
    Write-SetupStatus "Checking existing shared resources in $ResourceGroupName."
    $groupExists = Invoke-AzJson -Arguments @('group', 'exists', '--name', $ResourceGroupName, '--subscription', $SubscriptionId)
    $resources = if ($groupExists) {
        Invoke-AzJson -Arguments @('resource', 'list', '--resource-group', $ResourceGroupName, '--subscription', $SubscriptionId)
    } else { @() }
    $vnet = Get-ExistingResource 'Microsoft.Network/virtualNetworks' "vnet-$Name"
    $zone = Get-ExistingResource 'Microsoft.Network/privateDnsZones' 'privatelink.documents.azure.com'
    $environment = Get-ExistingResource 'Microsoft.App/managedEnvironments' "cae-$Name"
    $workspace = Get-ExistingResource 'Microsoft.OperationalInsights/workspaces' "log-$Name"
    foreach ($resource in @($vnet, $zone, $environment, $workspace)) { Assert-Owned $resource }
    if ($vnet) {
        Write-SetupStatus "Validating existing VNet vnet-$Name and its subnets."
        $vnet = Get-ArmResource $vnetId '2024-05-01'
        Assert-Ready $vnet
        if (-not (Test-LocationMatch $vnet.location $Location)) {
            throw "Existing VNet location '$($vnet.location)' differs from requested '$Location'."
        }
        if ($VnetAddressPrefix -notin $vnet.properties.addressSpace.addressPrefixes) {
            throw 'Existing VNet CIDR differs. Shared setup never renumbers existing networks.'
        }
        $appSubnet = @($vnet.properties.subnets | Where-Object { $_.name -eq 'container-apps' })
        $endpointSubnet = @($vnet.properties.subnets | Where-Object { $_.name -eq 'private-endpoints' })
        if ($appSubnet.Count -ne 1 -or $endpointSubnet.Count -ne 1 -or
            $appSubnet[0].properties.addressPrefix -ne $ContainerAppsSubnetPrefix -or
            $endpointSubnet[0].properties.addressPrefix -ne $PrivateEndpointSubnetPrefix) {
            throw 'Existing shared subnets differ from requested names/CIDRs; prepare them separately or use their IDs directly.'
        }
        if ($appSubnet[0].properties.delegations.properties.serviceName -notcontains 'Microsoft.App/environments' -or
            $endpointSubnet[0].properties.delegations.Count -or
            $endpointSubnet[0].properties.privateEndpointNetworkPolicies -ne 'Disabled') {
            throw 'Existing shared subnet delegation/private endpoint policies are incompatible.'
        }
    }
    $linked = $false
    if ($zone) {
        Write-SetupStatus 'Validating the existing Cosmos private DNS VNet link.'
        $links = Invoke-AzJson -Arguments @('network', 'private-dns', 'link', 'vnet', 'list',
            '--resource-group', $ResourceGroupName, '--zone-name', 'privatelink.documents.azure.com', '--subscription', $SubscriptionId)
        foreach ($link in $links) {
            if ($link.name -eq "link-$Name" -and $link.virtualNetwork.id -ne $vnetId) { throw 'The shared DNS link name targets a different VNet.' }
            if ($link.virtualNetwork.id -eq $vnetId) {
                if ($link.provisioningState -ne 'Succeeded' -or $link.virtualNetworkLinkState -ne 'Completed') { throw 'Existing DNS link is not ready.' }
                $linked = $true
            }
        }
    }
    if ($environment) {
        Write-SetupStatus "Validating existing Container Apps environment cae-$Name."
        $environment = Get-ArmResource $environmentId '2024-03-01'
        Assert-Ready $environment
        if (-not (Test-LocationMatch $environment.location $Location)) {
            throw "Existing environment location '$($environment.location)' differs from requested '$Location'."
        }
        if ($environment.properties.vnetConfiguration.infrastructureSubnetId -ne $appSubnetId) {
            throw "Existing environment subnet '$($environment.properties.vnetConfiguration.infrastructureSubnetId)' differs from required '$appSubnetId'."
        }
        if ($environment.properties.vnetConfiguration.internal) {
            throw 'Existing environment is internal; Foundry requires public ingress.'
        }
        if ($environment.properties.publicNetworkAccess -eq 'Disabled') {
            throw 'Existing environment publicNetworkAccess is Disabled; Foundry requires public ingress.'
        }
        if (-not @($environment.properties.workloadProfiles | Where-Object { $_.name -eq 'Consumption' -and $_.workloadProfileType -eq 'Consumption' }).Count) {
            throw 'Existing environment needs a Consumption workload profile named Consumption.'
        }
    }
    if (-not $environment -and $vnet -and
        ($appSubnet[0].properties.serviceAssociationLinks.Count -or $appSubnet[0].properties.ipConfigurations.Count -or
         $appSubnet[0].properties.privateEndpoints.Count -or $appSubnet[0].properties.resourceNavigationLinks.Count)) {
        throw 'The app subnet is occupied; supply its existing environment ID to application deployment or use a dedicated empty subnet.'
    }
    if (-not $PSCmdlet.ShouldProcess("$ResourceGroupName in $SubscriptionId", 'Create missing shared infrastructure and write application resource IDs')) { return }
    if (-not $groupExists) {
        Write-SetupStatus "Creating resource group $ResourceGroupName."
        Invoke-AzJson -Arguments @('group', 'create', '--name', $ResourceGroupName, '--location', $Location, '--subscription', $SubscriptionId) | Out-Null
    }
    $parameters = @{
        location = @{ value = $Location }; name = @{ value = $Name }
        vnetAddressPrefix = @{ value = $VnetAddressPrefix }
        containerAppsSubnetPrefix = @{ value = $ContainerAppsSubnetPrefix }
        privateEndpointSubnetPrefix = @{ value = $PrivateEndpointSubnetPrefix }
        createVnet = @{ value = -not [bool] $vnet }; createDnsZone = @{ value = -not [bool] $zone }
        createDnsLink = @{ value = -not $linked }; createEnvironment = @{ value = -not [bool] $environment }
        createLogAnalytics = @{ value = -not [bool] $workspace }
    }
    $parameterPath = [System.IO.Path]::GetTempFileName()
    try {
        @{ parameters = $parameters } | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $parameterPath -Encoding utf8
        Write-SetupStatus "Submitting shared infrastructure deployment shared-$Name. Missing components are created; existing components are reused."
        Write-SetupStatus "Waiting for Azure; this can take several minutes. Monitor in Azure portal: $ResourceGroupName -> Deployments -> shared-$Name."
        $deployment = Invoke-AzJson -Arguments @('deployment', 'group', 'create', '--resource-group', $ResourceGroupName,
            '--name', "shared-$Name", '--template-file', (Join-Path $root 'infra\shared.bicep'),
            '--parameters', "@$parameterPath", '--subscription', $SubscriptionId)
    } finally { Remove-Item -LiteralPath $parameterPath -Force }
    if ($deployment.properties.provisioningState -ne 'Succeeded') { throw 'Shared infrastructure deployment did not succeed.' }
    Write-SetupStatus 'Deployment succeeded. Validating returned infrastructure IDs.'
    $ids = $deployment.properties.outputs.infrastructure.value
    $expectedIds = @{
        vnetResourceId = $vnetId; containerAppsSubnetResourceId = $appSubnetId
        privateEndpointSubnetResourceId = $endpointSubnetId
        containerAppsEnvironmentResourceId = $environmentId; cosmosPrivateDnsZoneResourceId = $zoneId
    }
    foreach ($key in $expectedIds.Keys) {
        if ($ids[$key] -ne $expectedIds[$key]) { throw "Shared deployment returned an unexpected or missing $key." }
    }
    if (-not (Test-LocationMatch $ids.location $Location)) { throw 'Shared deployment returned an unexpected or missing location.' }
    Write-SetupStatus "Writing infrastructure handoff to $OutputPath."
    $directory = Split-Path $OutputPath -Parent
    if (-not (Test-Path -LiteralPath $directory)) { New-Item -ItemType Directory -Path $directory | Out-Null }
    $ids | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $OutputPath -Encoding utf8
    Write-SetupStatus "Shared infrastructure is ready. Handoff saved to $OutputPath."
    return $ids
} finally { Pop-Location }
