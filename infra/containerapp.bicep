@description('Location for all resources.')
param location string

@description('Unique token for resource naming.')
param resourceToken string

@description('Tags for all resources.')
param tags object

@description('Cosmos DB account endpoint.')
param cosmosAccountEndpoint string

@description('Cosmos DB account name.')
param cosmosAccountName string

@allowed(['Standard', 'Demo'])
param deploymentMode string = 'Standard'

@description('Required shared environment in Standard; ignored in Demo.')
param existingEnvironmentResourceId string = ''

var containerAppsEnvName = 'cae-mcp-private-${resourceToken}'
var containerAppName = 'ca-mcp-private-${resourceToken}'
var logAnalyticsName = 'log-${resourceToken}'

var selectedEnvironmentId = deploymentMode == 'Demo' ? resourceId('Microsoft.App/managedEnvironments', containerAppsEnvName) : existingEnvironmentResourceId

module environment 'containerapps-environment.bicep' = if (deploymentMode == 'Demo') {
  name: 'environmentInfrastructure'
  params: {
    location: location
    tags: tags
    environmentName: containerAppsEnvName
    logAnalyticsName: logAnalyticsName
    infrastructureSubnetId: ''
  }
}

resource cosmosAccount 'Microsoft.DocumentDB/databaseAccounts@2024-05-15' existing = {
  name: cosmosAccountName
}

resource containerApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: containerAppName
  location: location
  tags: union(tags, {
    'azd-service-name': 'mcp-server'
  })
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: selectedEnvironmentId
    configuration: {
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 8080
        transport: 'http'
      }
    }
    workloadProfileName: 'Consumption'
    template: {
      containers: [
        {
          name: 'mcp-server'
          image: 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
          env: [
            {
              name: 'DEPLOYMENT_MODE'
              value: deploymentMode
            }
            {
              name: 'COSMOS_ENDPOINT'
              value: cosmosAccountEndpoint
            }
            {
              name: 'COSMOS_DATABASE'
              value: 'LegalTaxAssistantDB'
            }
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          probes: [
            {
              type: 'Readiness'
              httpGet: {
                path: '/health'
                port: 8080
              }
              initialDelaySeconds: 10
              periodSeconds: 15
            }
            {
              type: 'Liveness'
              httpGet: {
                path: '/health'
                port: 8080
              }
              initialDelaySeconds: 15
              periodSeconds: 30
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 3
        rules: [
          {
            name: 'http-scale'
            http: {
              metadata: {
                concurrentRequests: '20'
              }
            }
          }
        ]
      }
    }
  }
  dependsOn: [
    environment
  ]
}

// Grant the Container App's managed identity access to Cosmos DB
var cosmosDataContributorRoleId = '00000000-0000-0000-0000-000000000002'

resource cosmosRoleAssignment 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-05-15' = {
  parent: cosmosAccount
  name: guid(cosmosAccount.id, containerApp.id, cosmosDataContributorRoleId)
  properties: {
    roleDefinitionId: '${cosmosAccount.id}/sqlRoleDefinitions/${cosmosDataContributorRoleId}'
    principalId: containerApp.identity.principalId
    scope: cosmosAccount.id
  }
}

resource seedJob 'Microsoft.App/jobs@2024-03-01' = {
  name: 'job-seed-users-${resourceToken}'
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    environmentId: selectedEnvironmentId
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: 600
      replicaRetryLimit: 0
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
    }
    template: {
      containers: [
        {
          name: 'seed-users'
          image: 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
        }
      ]
    }
  }
  dependsOn: [
    environment
  ]
}

resource seedCosmosRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-05-15' = {
  parent: cosmosAccount
  name: guid(cosmosAccount.id, seedJob.id, cosmosDataContributorRoleId)
  properties: {
    roleDefinitionId: '${cosmosAccount.id}/sqlRoleDefinitions/${cosmosDataContributorRoleId}'
    principalId: seedJob.identity.principalId
    scope: '${cosmosAccount.id}/dbs/LegalTaxAssistantDB/colls/Users'
  }
}

output containerAppFqdn string = containerApp.properties.configuration.ingress.fqdn
output containerAppPrincipalId string = containerApp.identity.principalId
output containerAppName string = containerApp.name
output environmentName string = last(split(selectedEnvironmentId, '/'))
output environmentResourceId string = selectedEnvironmentId
output seedJobName string = seedJob.name
output seedJobPrincipalId string = seedJob.identity.principalId
