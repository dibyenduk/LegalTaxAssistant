param location string
param tags object
param vnetName string
param vnetAddressPrefix string
param containerAppsSubnetPrefix string
param privateEndpointSubnetPrefix string
param dnsVnetLinkName string = 'mcp-vnet'
param createVnet bool = true
param createDnsZone bool = true
param createDnsLink bool = true

var vnetId = resourceId('Microsoft.Network/virtualNetworks', vnetName)
var dnsZoneId = resourceId('Microsoft.Network/privateDnsZones', 'privatelink.documents.azure.com')

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = if (createVnet) {
  name: vnetName
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        vnetAddressPrefix
      ]
    }
    subnets: [
      {
        name: 'container-apps'
        properties: {
          addressPrefix: containerAppsSubnetPrefix
          delegations: [
            {
              name: 'container-apps'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
      {
        name: 'private-endpoints'
        properties: {
          addressPrefix: privateEndpointSubnetPrefix
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
    ]
  }
}

resource dnsZone 'Microsoft.Network/privateDnsZones@2024-06-01' = if (createDnsZone) {
  name: 'privatelink.documents.azure.com'
  location: 'global'
  tags: tags
}

resource existingDnsZone 'Microsoft.Network/privateDnsZones@2024-06-01' existing = {
  name: 'privatelink.documents.azure.com'
}

resource dnsVnetLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = if (createDnsLink) {
  parent: existingDnsZone
  name: dnsVnetLinkName
  location: 'global'
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnetId
    }
  }
  dependsOn: [
    vnet
    dnsZone
  ]
}

output vnetResourceId string = vnetId
output containerAppsSubnetResourceId string = '${vnetId}/subnets/container-apps'
output privateEndpointSubnetResourceId string = '${vnetId}/subnets/private-endpoints'
output cosmosPrivateDnsZoneResourceId string = dnsZoneId
