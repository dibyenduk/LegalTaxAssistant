param location string
param resourceToken string
param tags object
param cosmosAccountName string
@minLength(1)
param existingPrivateEndpointSubnetResourceId string
@minLength(1)
param existingCosmosPrivateDnsZoneResourceId string

resource cosmosAccount 'Microsoft.DocumentDB/databaseAccounts@2024-05-15' existing = {
  name: cosmosAccountName
}

resource cosmosPrivateEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-cosmos-${resourceToken}'
  location: location
  tags: tags
  properties: {
    subnet: {
      id: existingPrivateEndpointSubnetResourceId
    }
    privateLinkServiceConnections: [
      {
        name: 'cosmos-sql'
        properties: {
          privateLinkServiceId: cosmosAccount.id
          groupIds: [
            'Sql'
          ]
        }
      }
    ]
  }
}

resource cosmosDnsZoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: cosmosPrivateEndpoint
  name: 'cosmos'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'cosmos-sql'
        properties: {
          privateDnsZoneId: existingCosmosPrivateDnsZoneResourceId
        }
      }
    ]
  }
}

output privateEndpointName string = cosmosPrivateEndpoint.name
