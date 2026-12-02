targetScope = 'resourceGroup'

param location string
@minLength(3)
@maxLength(30)
param name string
param vnetAddressPrefix string = '10.97.0.0/16'
param containerAppsSubnetPrefix string = '10.97.0.0/23'
param privateEndpointSubnetPrefix string = '10.97.2.0/24'
param createVnet bool = true
param createDnsZone bool = true
param createDnsLink bool = true
param createEnvironment bool = true
param createLogAnalytics bool = true

var tags = {
  'legal-tax-shared-infrastructure': 'true'
}
var vnetId = resourceId('Microsoft.Network/virtualNetworks', 'vnet-${name}')
var environmentId = resourceId('Microsoft.App/managedEnvironments', 'cae-${name}')

module network 'network-foundation.bicep' = {
  name: 'sharedNetwork'
  params: {
    location: location
    tags: tags
    vnetName: 'vnet-${name}'
    vnetAddressPrefix: vnetAddressPrefix
    containerAppsSubnetPrefix: containerAppsSubnetPrefix
    privateEndpointSubnetPrefix: privateEndpointSubnetPrefix
    dnsVnetLinkName: 'link-${name}'
    createVnet: createVnet
    createDnsZone: createDnsZone
    createDnsLink: createDnsLink
  }
}

module environment 'containerapps-environment.bicep' = if (createEnvironment) {
  name: 'sharedEnvironment'
  params: {
    location: location
    tags: tags
    environmentName: 'cae-${name}'
    logAnalyticsName: 'log-${name}'
    infrastructureSubnetId: '${vnetId}/subnets/container-apps'
    createLogAnalytics: createLogAnalytics
  }
  dependsOn: [
    network
  ]
}

output infrastructure object = {
  vnetResourceId: vnetId
  containerAppsSubnetResourceId: '${vnetId}/subnets/container-apps'
  privateEndpointSubnetResourceId: '${vnetId}/subnets/private-endpoints'
  containerAppsEnvironmentResourceId: environmentId
  cosmosPrivateDnsZoneResourceId: resourceId('Microsoft.Network/privateDnsZones', 'privatelink.documents.azure.com')
  location: location
}
