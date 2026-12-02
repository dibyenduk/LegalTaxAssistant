$ErrorActionPreference = 'Stop'
$checks = 0

function Assert-Contract {
    param([bool] $Condition, [string] $Message)
    if (-not $Condition) {
        throw $Message
    }
    $script:checks++
}

$infraRoot = Split-Path $PSScriptRoot -Parent
$repoRoot = Split-Path $infraRoot -Parent
function Build-Template {
    param([string] $File)
    $compiled = & az bicep build --file (Join-Path $infraRoot $File) --stdout 2>&1
    $code = $LASTEXITCODE
    $notice = '^WARNING: A new Bicep release is available:'
    $compiled | Where-Object { "$_" -match $notice } | ForEach-Object { Write-Host "$_" }
    $compiled = @($compiled | Where-Object { "$_" -notmatch $notice })
    $diagnostics = @($compiled | Where-Object { "$_" -match '\b(Warning|Error)\b|BCP[0-9]+' })
    if ($code -ne 0 -or $diagnostics.Count) {
        throw "Bicep compilation/diagnostics failed for ${File}: $($compiled -join "`n")"
    }
    return ($compiled -join "`n") | ConvertFrom-Json -AsHashtable
}
$template = Build-Template 'main.bicep'
$shared = Build-Template 'shared.bicep'

function Get-ModuleTemplate {
    param([string] $Name, [hashtable] $ParentTemplate = $script:template)
    $modules = @($ParentTemplate.resources | Where-Object { $_.type -eq 'Microsoft.Resources/deployments' -and $_.name -eq $Name })
    Assert-Contract ($modules.Count -eq 1) "Expected exactly one module named $Name."
    return $modules[0].properties.template
}

function Get-Resource {
    param([hashtable] $Template, [string] $Type)
    $resources = @($Template.resources | Where-Object { $_.type -eq $Type })
    Assert-Contract ($resources.Count -eq 1) "Expected exactly one $Type resource."
    return $resources[0]
}

$cosmos = Get-ModuleTemplate 'cosmos'
$account = Get-Resource $cosmos 'Microsoft.DocumentDB/databaseAccounts'
Assert-Contract ($account.properties.publicNetworkAccess -eq "[if(equals(parameters('deploymentMode'), 'Demo'), 'Enabled', 'Disabled')]") 'Only explicit Demo mode may enable public Cosmos networking.'
Assert-Contract ($cosmos.parameters.deploymentMode.defaultValue -eq 'Standard') 'Cosmos must default to private networking.'
Assert-Contract ($template.parameters.deploymentMode.defaultValue -eq 'Standard') 'Application mode must default to Standard.'
Assert-Contract (($template.parameters.deploymentMode.allowedValues -join ',') -eq 'Standard,Demo') 'Only the two documented modes are supported.'
Assert-Contract ($account.properties.disableLocalAuth -eq $true) 'Cosmos local authentication must remain disabled.'
Assert-Contract ($account.properties.enableAutomaticFailover -eq $true) 'Preserve existing Cosmos automatic failover.'
Assert-Contract ($account.properties.minimalTlsVersion -eq 'Tls12') 'Preserve the Cosmos TLS 1.2 minimum.'
Assert-Contract ($account.properties.defaultIdentity -eq 'FirstPartyIdentity') 'Preserve the Cosmos default identity.'
Assert-Contract ($account.properties.analyticalStorageConfiguration.schemaType -eq 'WellDefined') 'Preserve the Cosmos analytical schema configuration.'
Assert-Contract ($cosmos.variables.cosmosAccountName.Contains('cosmos-')) 'The existing Cosmos naming convention must be preserved.'
$containers = @($cosmos.resources | Where-Object { $_.type -eq 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers' })
Assert-Contract ($containers.Count -eq 5) 'All five Cosmos containers must be preserved.'
foreach ($container in $containers) {
    $expectedKeys = @{
        Users = '/email'
        Requests = '/requestorEmail'
        Questions = '/requestId'
        Answers = '/questionId'
        AuditLog = '/requestId'
    }
    $name = $container.properties.resource.id
    Assert-Contract ($expectedKeys.ContainsKey($name)) "Unexpected Cosmos container: $name."
    Assert-Contract ($container.properties.resource.partitionKey.paths[0] -eq $expectedKeys[$name]) "Partition key changed for $name."
}

$network = Get-ModuleTemplate 'privateCosmosNetwork'
$foundation = Get-ModuleTemplate 'sharedNetwork' $shared
$vnet = Get-Resource $foundation 'Microsoft.Network/virtualNetworks'
Assert-Contract ($shared.parameters.vnetAddressPrefix.defaultValue -eq '10.97.0.0/16') 'The approved VNet range must be the default.'
Assert-Contract ($shared.parameters.containerAppsSubnetPrefix.defaultValue -eq '10.97.0.0/23') 'The approved ACA subnet must be the default.'
Assert-Contract ($shared.parameters.privateEndpointSubnetPrefix.defaultValue -eq '10.97.2.0/24') 'The approved private endpoint subnet must be the default.'
Assert-Contract ($vnet.properties.subnets.Count -eq 2) 'Use separate ACA and private endpoint subnets.'
$acaSubnet = @($vnet.properties.subnets | Where-Object { $_.name -eq 'container-apps' })
$peSubnet = @($vnet.properties.subnets | Where-Object { $_.name -eq 'private-endpoints' })
Assert-Contract ($acaSubnet.Count -eq 1 -and $peSubnet.Count -eq 1) 'Both dedicated subnets must exist.'
Assert-Contract ($acaSubnet[0].properties.delegations[0].properties.serviceName -eq 'Microsoft.App/environments') 'ACA subnet delegation is required.'
Assert-Contract (-not $peSubnet[0].properties.ContainsKey('delegations')) 'The private endpoint subnet must not be delegated.'
Assert-Contract ($peSubnet[0].properties.privateEndpointNetworkPolicies -eq 'Disabled') 'Private endpoint subnet policies must be explicitly configured.'
$zone = Get-Resource $foundation 'Microsoft.Network/privateDnsZones'
Assert-Contract ($zone.name -eq 'privatelink.documents.azure.com') 'Create the Cosmos NoSQL private DNS zone.'
Assert-Contract ($zone.location -eq 'global') 'Private DNS zones must use global location.'
$link = Get-Resource $foundation 'Microsoft.Network/privateDnsZones/virtualNetworkLinks'
Assert-Contract ($link.properties.registrationEnabled -eq $false) 'Private endpoint DNS does not use VM auto-registration.'
Assert-Contract ($link.properties.virtualNetwork.id -eq "[variables('vnetId')]") 'The DNS link must target the created VNet.'
$endpoint = Get-Resource $network 'Microsoft.Network/privateEndpoints'
Assert-Contract ($endpoint.properties.subnet.id -eq "[parameters('existingPrivateEndpointSubnetResourceId')]") 'The Cosmos endpoint must use the supplied endpoint subnet.'
Assert-Contract ($endpoint.properties.privateLinkServiceConnections[0].properties.groupIds[0] -eq 'Sql') 'Cosmos NoSQL requires the Sql group.'
Assert-Contract ($endpoint.properties.privateLinkServiceConnections[0].properties.privateLinkServiceId.Contains("resourceId('Microsoft.DocumentDB/databaseAccounts'")) 'The endpoint must target the in-group Cosmos account.'
$zoneGroup = Get-Resource $network 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups'
Assert-Contract ($zoneGroup.properties.privateDnsZoneConfigs[0].properties.privateDnsZoneId -eq "[parameters('existingCosmosPrivateDnsZoneResourceId')]") 'The endpoint must use the supplied shared Cosmos DNS zone.'
$networkModule = @($template.resources | Where-Object { $_.name -eq 'privateCosmosNetwork' })[0]
Assert-Contract ($networkModule.resourceGroup -eq "[variables('resourceGroupName')]") 'Networking must be deployed into the application resource group.'
Assert-Contract ($networkModule.condition -eq "[equals(parameters('deploymentMode'), 'Standard')]") 'Demo must skip the complete private-endpoint/DNS-association module.'
Assert-Contract ($network.resources.Count -eq 2) 'The application network module creates only an endpoint and DNS zone group.'
foreach ($entry in @{ createVnet = $vnet; createDnsZone = $zone; createDnsLink = $link }.GetEnumerator()) {
    Assert-Contract ($entry.Value.condition -eq "[parameters('$($entry.Key)')]") "Shared setup must support skipping existing $($entry.Key) resources."
    Assert-Contract ($foundation.parameters[$entry.Key].defaultValue -eq $true) "Shared creation must default $($entry.Key) to true."
}
Assert-Contract (-not $endpoint.ContainsKey('condition')) 'Standard always creates its application-owned Cosmos private endpoint.'
Assert-Contract (-not $zoneGroup.ContainsKey('condition')) 'Always associate the Cosmos private endpoint with the selected DNS zone.'
Assert-Contract (@($network.resources | Where-Object { $_.type -eq 'Microsoft.Network/virtualNetworks/subnets' }).Count -eq 0) 'Never separately write existing subnet resources.'
foreach ($key in @('existingPrivateEndpointSubnetResourceId', 'existingCosmosPrivateDnsZoneResourceId')) {
    Assert-Contract ($networkModule.properties.parameters[$key].value -eq "[parameters('$key')]") "Main must forward $key."
    Assert-Contract ($network.parameters[$key].minLength -eq 1) "Standard must require $key."
}
foreach ($resource in $template.resources) {
    Assert-Contract ($resource.name -ne 'sharedNetwork') 'Application provisioning must never create a shared VNet/DNS foundation.'
}
foreach ($output in @('AZURE_VNET_RESOURCE_ID', 'AZURE_CONTAINER_APPS_SUBNET_ID', 'AZURE_PRIVATE_ENDPOINT_SUBNET_ID', 'AZURE_COSMOS_PRIVATE_DNS_ZONE_RESOURCE_ID')) {
    Assert-Contract ($template.outputs.ContainsKey($output)) "Export the actual selected network resource: $output."
}

$aca = Get-ModuleTemplate 'containerApps'
$environmentTemplate = Get-ModuleTemplate 'environmentInfrastructure' $aca
$environmentModule = @($aca.resources | Where-Object { $_.name -eq 'environmentInfrastructure' })[0]
$environment = Get-Resource $environmentTemplate 'Microsoft.App/managedEnvironments'
$app = Get-Resource $aca 'Microsoft.App/containerApps'
Assert-Contract ($aca.variables.containerAppsEnvName.Contains('cae-mcp-private-')) 'Create a new environment rather than modifying the legacy environment.'
Assert-Contract ($aca.variables.containerAppName.Contains('ca-mcp-private-')) 'Create a new MCP app rather than modifying the legacy app.'
Assert-Contract ($environment.properties.vnetConfiguration -eq "[if(empty(parameters('infrastructureSubnetId')), null(), createObject('infrastructureSubnetId', parameters('infrastructureSubnetId'), 'internal', false()))]") 'Demo uses Azure-managed networking; shared setup injects its subnet.'
Assert-Contract ($environmentModule.condition -eq "[equals(parameters('deploymentMode'), 'Demo')]") 'Only Demo creates an environment in the application group.'
Assert-Contract ($environmentModule.properties.parameters.infrastructureSubnetId.value -eq '') 'Demo must not inject a customer subnet.'
Assert-Contract (@($aca.resources | Where-Object { $_.type -in @('Microsoft.App/managedEnvironments', 'Microsoft.OperationalInsights/workspaces') }).Count -eq 0) 'Environment/logging creation must be isolated in the conditional module.'
Assert-Contract ($aca.variables.selectedEnvironmentId.Contains("parameters('existingEnvironmentResourceId')")) 'Select the supplied environment resource ID.'
Assert-Contract ($aca.variables.selectedEnvironmentId.StartsWith("[if(equals(parameters('deploymentMode'), 'Demo'),")) 'Mode alone determines the selected environment; Demo never reuses a supplied private environment.'
Assert-Contract ($app.properties.managedEnvironmentId -eq "[variables('selectedEnvironmentId')]") 'The MCP app must use the selected shared or application-owned environment.'
foreach ($resource in @($app, (Get-Resource $aca 'Microsoft.App/jobs'))) {
    Assert-Contract ($resource.dependsOn -contains "[resourceId('Microsoft.Resources/deployments', 'environmentInfrastructure')]") 'Wait for environment creation before deploying workloads.'
}
Assert-Contract ($template.outputs.ContainsKey('AZURE_CONTAINER_APPS_ENVIRONMENT_RESOURCE_ID')) 'Export the selected environment ID.'
Assert-Contract ($environment.properties.workloadProfiles[0].workloadProfileType -eq 'Consumption') 'Use a workload-profiles Consumption environment.'
Assert-Contract ($app.properties.workloadProfileName -eq 'Consumption') 'The app must select the Consumption profile.'
Assert-Contract ($app.properties.configuration.ingress.external -eq $true) 'Foundry must still reach MCP through public ingress.'
Assert-Contract ($app.properties.configuration.ingress.allowInsecure -eq $false) 'MCP ingress must require HTTPS.'
Assert-Contract ($app.properties.configuration.ingress.targetPort -eq 8080) 'Preserve the MCP server port.'
Assert-Contract ($app.identity.type -eq 'SystemAssigned') 'MCP must use managed identity.'
Assert-Contract (-not $app.properties.configuration.ContainsKey('registries')) 'Initial provisioning must not depend on registry pull before RBAC propagation.'
$cosmosRoles = @($aca.resources | Where-Object { $_.type -eq 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments' })
Assert-Contract ($cosmosRoles.Count -eq 2) 'The app and private-network seed job need separate Cosmos identities.'
$cosmosRole = @($cosmosRoles | Where-Object { $_.properties.scope -eq "[resourceId('Microsoft.DocumentDB/databaseAccounts', parameters('cosmosAccountName'))]" })[0]
Assert-Contract ($cosmosRole.properties.principalId.Contains('identity.principalId')) 'Grant Cosmos access to the new app identity.'
$seedJob = Get-Resource $aca 'Microsoft.App/jobs'
Assert-Contract ($seedJob.properties.configuration.triggerType -eq 'Manual') 'Seeding must never run on a schedule.'
Assert-Contract ($seedJob.identity.type -eq 'SystemAssigned') 'Seeding must use managed identity, not Cosmos keys.'
Assert-Contract ($seedJob.properties.environmentId -eq "[variables('selectedEnvironmentId')]") 'Seeding must use the selected private-network environment.'
$seedRole = @($cosmosRoles | Where-Object { $_.properties.scope.Contains('/dbs/LegalTaxAssistantDB/colls/Users') })
Assert-Contract ($seedRole.Count -eq 1) 'Limit the seeding identity to the Users container.'
$registry = Get-ModuleTemplate 'mcpRegistryAccess'
$acrRole = Get-Resource $registry 'Microsoft.Authorization/roleAssignments'
Assert-Contract ($registry.variables.acrPullRoleId -eq '7f951dda-4ed3-4680-a7ca-43fe172d538d') 'The new identity needs AcrPull.'
Assert-Contract ($acrRole.properties.principalType -eq 'ServicePrincipal') 'Managed identity role assignment must specify principal type.'
Assert-Contract (@($registry.resources | Where-Object { $_.type -eq 'Microsoft.ContainerRegistry/registries' }).Count -eq 0) 'Reuse the existing in-group registry rather than creating one.'
Assert-Contract ($template.outputs.ContainsKey('AZURE_CONTAINER_APP_NAME')) 'Export the explicit new azd deployment target.'
Assert-Contract ($template.outputs.ContainsKey('AZURE_CONTAINER_APP_PRINCIPAL_ID')) 'Export the new managed identity for verification.'
$azdConfig = Get-Content (Join-Path $repoRoot 'azure.yaml') -Raw
Assert-Contract ($azdConfig -match 'resourceName:\s*\$\{AZURE_CONTAINER_APP_NAME\}') 'azd must explicitly select the new app despite legacy tags.'
$workflowSteps = @([regex]::Matches($azdConfig, '(?m)^\s+- azd: (.+)\r?$') | ForEach-Object { $_.Groups[1].Value.Trim() })
Assert-Contract (($workflowSteps -join '|') -eq 'exec -- azd provision --no-prompt|exec -- azd deploy mcp-server --no-prompt|exec -- azd deploy orchestrator --no-prompt') 'azd up must run provisioning, MCP and orchestrator in order in fresh processes so extension hosts activate.'
Assert-Contract ($azdConfig -match 'bootstrap.ps1 mcp-ready') 'MCP deployment must run private seeding and prompt provisioning before the orchestrator.'
$bootstrap = Get-Content (Join-Path $repoRoot 'scripts/bootstrap.py') -Raw
Assert-Contract ($bootstrap -match '(?s)seed_users\(env, settings\)\s+prompt_agents\(env, verify_only=False\)') 'Private-network verification and seeding must precede prompt provisioning.'
$registryCreation = Get-ModuleTemplate 'registry'
$newRegistry = Get-Resource $registryCreation 'Microsoft.ContainerRegistry/registries'
Assert-Contract ($newRegistry.condition -eq "[parameters('create')]") 'Create the registry only when absent.'
Assert-Contract ($newRegistry.properties.adminUserEnabled -eq $false) 'Registry admin credentials must stay disabled.'
$foundry = Get-ModuleTemplate 'foundry'
$newAccount = Get-Resource $foundry 'Microsoft.CognitiveServices/accounts'
$newProject = Get-Resource $foundry 'Microsoft.CognitiveServices/accounts/projects'
$newModel = Get-Resource $foundry 'Microsoft.CognitiveServices/accounts/deployments'
Assert-Contract ($newAccount.condition -eq "[parameters('createAccount')]") 'Only create a missing Foundry account.'
Assert-Contract ($newProject.condition -eq "[parameters('createProject')]") 'Only create a missing Foundry project.'
Assert-Contract ($newModel.condition -eq "[parameters('createModel')]") 'Do not overwrite existing model deployments.'
Assert-Contract ($newModel.dependsOn -contains "[resourceId('Microsoft.CognitiveServices/accounts/projects', parameters('name'), parameters('projectName'))]") 'Create the Foundry project before the model to avoid concurrent writes to their shared account.'
Assert-Contract ($newAccount.properties.disableLocalAuth -eq $true) 'New Foundry accounts must use Entra authentication.'
$orchestratorConfig = ($azdConfig -split '    orchestrator:', 2)[1]
Assert-Contract ($orchestratorConfig -match 'kind:\s*hosted') 'The orchestrator runtime must be declared directly in azure.yaml.'
Assert-Contract ($orchestratorConfig -match 'language:\s*docker') 'Preserve container-based orchestrator deployment.'
Assert-Contract ($orchestratorConfig -match 'name:\s*LegalTaxOrchestrator-3') 'Preserve the deployed orchestrator name.'
Assert-Contract ($orchestratorConfig -match 'container:\s+resources:\s+cpu:\s*"1"\s+memory:\s*2Gi') 'Use the approved 1 CPU / 2 GiB orchestrator tier.'
Assert-Contract ($orchestratorConfig -match 'environmentVariables:') 'Preserve the orchestrator environment configuration.'
Assert-Contract ($orchestratorConfig -notmatch 'name:\s*(FOUNDRY_|AGENT_)') 'Hosted platform-reserved environment variables must not be declared.'
Assert-Contract ($orchestratorConfig -match 'protocol:\s*responses\s+version:\s*2\.0\.0') 'Current Foundry hosting requires Responses protocol 2.0.0 for trusted request context.'
$parameters = Get-Content (Join-Path $infraRoot 'main.parameters.json') -Raw | ConvertFrom-Json -AsHashtable
Assert-Contract ($parameters.parameters.containerRegistryName.value -eq '${AZURE_CONTAINER_REGISTRY_NAME}') 'Resolve the approved registry name from the local azd environment.'
$networkParameters = @{
    deploymentMode = 'BOOTSTRAP_DEPLOYMENT_MODE'
    existingVnetResourceId = 'BOOTSTRAP_EXISTING_VNET_ID'
    existingContainerAppsSubnetResourceId = 'BOOTSTRAP_EXISTING_ACA_SUBNET_ID'
    existingPrivateEndpointSubnetResourceId = 'BOOTSTRAP_EXISTING_PE_SUBNET_ID'
    existingCosmosPrivateDnsZoneResourceId = 'BOOTSTRAP_EXISTING_COSMOS_DNS_ZONE_ID'
    existingContainerAppsEnvironmentResourceId = 'BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID'
}
foreach ($entry in $networkParameters.GetEnumerator()) {
    Assert-Contract ($parameters.parameters[$entry.Key].value -eq ('${' + $entry.Value + '}')) "azd must receive the resolved $($entry.Key) setting."
}

$sharedNetwork = Get-ModuleTemplate 'sharedNetwork' $shared
$sharedEnvironment = Get-ModuleTemplate 'sharedEnvironment' $shared
foreach ($type in @('Microsoft.Network/virtualNetworks', 'Microsoft.Network/privateDnsZones', 'Microsoft.Network/privateDnsZones/virtualNetworkLinks')) {
    Get-Resource $sharedNetwork $type | Out-Null
}
Get-Resource $sharedEnvironment 'Microsoft.App/managedEnvironments' | Out-Null
Assert-Contract ($shared.outputs.infrastructure.value.ContainsKey('containerAppsEnvironmentResourceId')) 'Shared setup must export its environment ID.'
foreach ($key in @('vnetResourceId', 'containerAppsSubnetResourceId', 'privateEndpointSubnetResourceId', 'cosmosPrivateDnsZoneResourceId')) {
    Assert-Contract ($shared.outputs.infrastructure.value.ContainsKey($key)) "Shared setup must export $key."
}
Assert-Contract (@($shared.resources | Where-Object { $_.type -ne 'Microsoft.Resources/deployments' }).Count -eq 0) 'Shared setup must not deploy application resources.'
Assert-Contract ((Get-Resource $sharedEnvironment 'Microsoft.OperationalInsights/workspaces').condition -eq "[parameters('createLogAnalytics')]") 'Partial shared setup must not rewrite an existing workspace.'

Write-Host "Passed $checks Standard/Demo and shared infrastructure contract checks."
