param name string
param projectName string
param location string
param tags object
param createAccount bool
param createProject bool
param createModel bool
param modelDeploymentName string
param modelName string
param modelVersion string
param modelSku string
param modelCapacity int

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = if (createAccount) {
  name: name
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    allowProjectManagement: true
    customSubDomainName: name
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource accountRef 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: name
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = if (createProject) {
  parent: accountRef
  name: projectName
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: projectName
    description: 'Legal and Tax Assistant'
  }
  dependsOn: [
    account
  ]
}

resource model 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = if (createModel) {
  parent: accountRef
  name: modelDeploymentName
  sku: {
    name: modelSku
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: modelName
      version: modelVersion
    }
  }
  dependsOn: [
    account
    project
  ]
}

output projectId string = resourceId('Microsoft.CognitiveServices/accounts/projects', name, projectName)
