targetScope = 'subscription'

@minLength(1)
@maxLength(64)
@description('Name of the environment used to generate resource names.')
param environmentName string

@description('Primary location for all resources.')
param location string

@description('Principal ID of the current deployer (for Cosmos RBAC). Set via azd or leave empty.')
param deployerPrincipalId string = ''

@description('Container registry in the application resource group; created only when absent.')
param containerRegistryName string

@allowed(['true', 'false'])
param createRegistry string = 'false'
@allowed(['true', 'false'])
param createFoundryAccount string = 'false'
@allowed(['true', 'false'])
param createFoundryProject string = 'false'
@allowed(['true', 'false'])
param createModelDeployment string = 'false'
param foundryResourceGroup string
param foundryAccountName string
param foundryProjectName string
param foundryLocation string
param foundryProjectEndpoint string
param modelDeploymentName string
param modelName string
param modelVersion string
param modelSku string = 'GlobalStandard'
@minValue(1)
param modelCapacity int = 10

@allowed(['Standard', 'Demo'])
@description('Standard consumes a complete shared foundation. Demo explicitly enables public Cosmos access.')
param deploymentMode string = 'Standard'

param existingVnetResourceId string = ''
param existingContainerAppsSubnetResourceId string = ''
param existingPrivateEndpointSubnetResourceId string = ''
param existingCosmosPrivateDnsZoneResourceId string = ''
param existingContainerAppsEnvironmentResourceId string = ''

var tags = {
  'azd-env-name': environmentName
}
var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var resourceGroupName = 'rg-${environmentName}'

resource rg 'Microsoft.Resources/resourceGroups@2022-09-01' = {
  name: resourceGroupName
  location: location
  tags: tags
}

module registry 'registry.bicep' = {
  name: 'registry'
  scope: rg
  params: {
    name: containerRegistryName
    location: location
    tags: tags
    create: createRegistry == 'true'
  }
}

module foundry 'foundry.bicep' = {
  name: 'foundry'
  scope: resourceGroup(foundryResourceGroup)
  params: {
    name: foundryAccountName
    projectName: foundryProjectName
    location: foundryLocation
    tags: tags
    createAccount: createFoundryAccount == 'true'
    createProject: createFoundryProject == 'true'
    createModel: createModelDeployment == 'true'
    modelDeploymentName: modelDeploymentName
    modelName: modelName
    modelVersion: modelVersion
    modelSku: modelSku
    modelCapacity: modelCapacity
  }
  dependsOn: [
    rg
  ]
}

module cosmos 'cosmos.bicep' = {
  name: 'cosmos'
  scope: rg
  params: {
    location: location
    resourceToken: resourceToken
    tags: tags
    deploymentMode: deploymentMode
  }
}

module network 'network.bicep' = if (deploymentMode == 'Standard') {
  name: 'privateCosmosNetwork'
  scope: rg
  params: {
    location: location
    resourceToken: resourceToken
    tags: tags
    cosmosAccountName: cosmos.outputs.accountName
    existingPrivateEndpointSubnetResourceId: existingPrivateEndpointSubnetResourceId
    existingCosmosPrivateDnsZoneResourceId: existingCosmosPrivateDnsZoneResourceId
  }
}

module containerApps 'containerapp.bicep' = {
  name: 'containerApps'
  scope: rg
  params: {
    location: location
    resourceToken: resourceToken
    tags: tags
    cosmosAccountEndpoint: cosmos.outputs.accountEndpoint
    cosmosAccountName: cosmos.outputs.accountName
    deploymentMode: deploymentMode
    existingEnvironmentResourceId: existingContainerAppsEnvironmentResourceId
  }
}

module registryAccess 'acr-pull.bicep' = {
  name: 'mcpRegistryAccess'
  scope: rg
  params: {
    registryName: containerRegistryName
    principalId: containerApps.outputs.containerAppPrincipalId
  }
  dependsOn: [
    registry
  ]
}

module seedRegistryAccess 'acr-pull.bicep' = {
  name: 'seedRegistryAccess'
  scope: rg
  params: {
    registryName: containerRegistryName
    principalId: containerApps.outputs.seedJobPrincipalId
  }
  dependsOn: [
    registry
  ]
}

// Standard-mode developer access still requires a private-network route.
module deployerCosmos 'deployer-cosmos-rbac.bicep' = if (!empty(deployerPrincipalId)) {
  name: 'deployerCosmosRbac'
  scope: rg
  params: {
    cosmosAccountName: cosmos.outputs.accountName
    principalId: deployerPrincipalId
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_DEPLOYMENT_MODE string = deploymentMode
output AZURE_COSMOS_ENDPOINT string = cosmos.outputs.accountEndpoint
output AZURE_COSMOS_ACCOUNT_NAME string = cosmos.outputs.accountName
output AZURE_CONTAINER_APP_NAME string = containerApps.outputs.containerAppName
output AZURE_CONTAINER_APPS_ENVIRONMENT_NAME string = containerApps.outputs.environmentName
output AZURE_CONTAINER_APPS_ENVIRONMENT_RESOURCE_ID string = containerApps.outputs.environmentResourceId
output AZURE_CONTAINER_APP_FQDN string = containerApps.outputs.containerAppFqdn
output AZURE_CONTAINER_APP_PRINCIPAL_ID string = containerApps.outputs.containerAppPrincipalId
output AZURE_SEED_JOB_NAME string = containerApps.outputs.seedJobName
output AZURE_CONTAINER_REGISTRY_NAME string = containerRegistryName
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = registryAccess.outputs.loginServer
output AZURE_CONTAINER_REGISTRY_RESOURCE_ID string = registry.outputs.id
output AZURE_AI_PROJECT_ID string = foundry.outputs.projectId
output AZURE_AI_PROJECT_ENDPOINT string = foundryProjectEndpoint
output FOUNDRY_PROJECT_ENDPOINT string = foundryProjectEndpoint
output AZURE_AI_MODEL_DEPLOYMENT_NAME string = modelDeploymentName
output AZURE_VNET_RESOURCE_ID string = existingVnetResourceId
output AZURE_CONTAINER_APPS_SUBNET_ID string = existingContainerAppsSubnetResourceId
output AZURE_PRIVATE_ENDPOINT_SUBNET_ID string = existingPrivateEndpointSubnetResourceId
output AZURE_COSMOS_PRIVATE_ENDPOINT_NAME string = deploymentMode == 'Standard' ? network!.outputs.privateEndpointName : ''
output AZURE_COSMOS_PRIVATE_DNS_ZONE_RESOURCE_ID string = existingCosmosPrivateDnsZoneResourceId
