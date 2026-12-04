// Vairas production environment on Azure, as built in rg-vairas (December 2026).
// Deploy:  az deployment group create -g rg-vairas -f infra/main.bicep -p postgresAdminPassword=<secret> sshPublicKey=<key> adminObjectId=<id>
// The resources were first created with the Azure CLI step by step; this template records the same configuration so the
// environment can be reproduced. Secret VALUES are never part of the template: they live only in Key Vault.

targetScope = 'resourceGroup'

@description('Region of the compute, storage, messaging and monitoring resources.')
param location string = 'austriaeast'
@description('Region of PostgreSQL and Azure OpenAI (B1ms PostgreSQL and GlobalStandard OpenAI capacity were available there).')
param dataLocation string = 'polandcentral'
param vmName string = 'vm-vairas'
param vmSize string = 'Standard_B2as_v2'
param adminUsername string = 'azureuser'
@secure()
param sshPublicKey string
param dnsLabel string = 'vairas-diploma'
param keyVaultName string = 'kv-vairas'
param storageName string = 'stvairas2026'
param serviceBusName string = 'sb-vairas'
param postgresName string = 'psql-vairas-pl'
param postgresAdmin string = 'vairasadmin'
@secure()
param postgresAdminPassword string
param openAiName string = 'oai-vairas'
@description('Object id of the administrator who manages Key Vault secrets.')
param adminObjectId string
param tags object = {
  project: 'vairas'
  purpose: 'diploma'
  'delete-after': '2026-12-24'
}

// ------------------------------------------------------------------ network
resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-austriaeast-1'
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [ '172.16.0.0/16' ] }
    subnets: [ {
      name: 'snet-austriaeast-1'
      properties: {
        addressPrefix: '172.16.0.0/24'
        serviceEndpoints: [ { service: 'Microsoft.Storage' } ]   // Blob is reachable only from this subnet
      }
    } ]
  }
}

resource nsg 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-${vmName}'
  location: location
  tags: tags
  properties: {
    // Only HTTPS and the ACME/redirect port are public. SSH (22) is closed; administration uses "az vm run-command".
    securityRules: [
      { name: 'Allow-HTTPS', properties: { priority: 100, direction: 'Inbound', access: 'Allow', protocol: '*', sourceAddressPrefix: 'Internet', sourcePortRange: '*', destinationAddressPrefix: '*', destinationPortRange: '443' } }
      { name: 'Allow-HTTP-ACME', properties: { priority: 110, direction: 'Inbound', access: 'Allow', protocol: 'Tcp', sourceAddressPrefix: 'Internet', sourcePortRange: '*', destinationAddressPrefix: '*', destinationPortRange: '80' } }
    ]
  }
}

resource publicIp 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: '${vmName}-ip'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    publicIPAllocationMethod: 'Static'
    dnsSettings: { domainNameLabel: dnsLabel }   // <label>.<region>.cloudapp.azure.com, used for Let's Encrypt
  }
}

resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: '${vmName}861'
  location: location
  tags: tags
  properties: {
    networkSecurityGroup: { id: nsg.id }
    ipConfigurations: [ {
      name: 'ipconfig1'
      properties: {
        subnet: { id: vnet.properties.subnets[0].id }
        publicIPAddress: { id: publicIp.id }
        privateIPAllocationMethod: 'Dynamic'
      }
    } ]
  }
}

// ------------------------------------------------------------------ compute
resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: vmName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }   // used for Key Vault, Blob and Azure OpenAI; no keys in configuration
  properties: {
    hardwareProfile: { vmSize: vmSize }
    osProfile: {
      computerName: vmName
      adminUsername: adminUsername
      linuxConfiguration: {
        disablePasswordAuthentication: true
        ssh: { publicKeys: [ { path: '/home/${adminUsername}/.ssh/authorized_keys', keyData: sshPublicKey } ] }
      }
    }
    storageProfile: {
      imageReference: { publisher: 'Canonical', offer: 'ubuntu-24_04-lts', sku: 'server', version: 'latest' }
      osDisk: { createOption: 'FromImage', managedDisk: { storageAccountType: 'StandardSSD_LRS' }, deleteOption: 'Delete' }
    }
    networkProfile: { networkInterfaces: [ { id: nic.id, properties: { deleteOption: 'Delete' } } ] }
  }
}

// ------------------------------------------------------------------ secrets
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: keyVaultName
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    softDeleteRetentionInDays: 7
    publicNetworkAccess: 'Enabled'
  }
}

// ------------------------------------------------------------------ storage (documents)
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  tags: tags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    allowSharedKeyAccess: false            // Entra ID (managed identity) only
    defaultToOAuthAuthentication: true
    allowBlobPublicAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'AzureServices'
      virtualNetworkRules: [ { id: vnet.properties.subnets[0].id, action: 'Allow' } ]
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    deleteRetentionPolicy: { enabled: true, days: 7 }
    containerDeleteRetentionPolicy: { enabled: true, days: 7 }
  }
}

// ------------------------------------------------------------------ messaging
var topics = {
  'vairas.scheduling.events.v1': {
    'learning-tracking': 'producer = \'scheduling\' AND eventType IN (\'LessonCompleted\',\'LessonParticipantsChanged\')'
    notifications: 'producer = \'scheduling\' AND eventType IN (\'LessonScheduled\',\'LessonRescheduled\',\'LessonCancelled\',\'LessonCompleted\',\'LessonNoShow\',\'LessonParticipantsChanged\')'
  }
  'vairas.school.events.v1': {
    'learning-tracking': 'producer = \'school\' AND eventType IN (\'StudentEnrollmentStarted\',\'StudentEnrollmentCompleted\',\'StudentEnrollmentEnded\',\'SchoolLearningAuthorityChanged\')'
    'document-management': 'producer = \'school\' AND eventType IN (\'StudentEnrollmentStarted\',\'StudentEnrollmentCompleted\',\'StudentEnrollmentEnded\')'
  }
  'vairas.learning.events.v1': {
    notifications: 'producer = \'learning\' AND eventType IN (\'AssessmentPassed\',\'AssessmentFailed\',\'AssessmentResultRevised\')'
    'document-management': 'producer = \'learning\' AND eventType IN (\'TrainingEvidenceInvalidated\',\'PracticalRecordConfirmed\',\'PracticalRecordRevised\')'
  }
  'vairas.user.deactivated.v1': {
    scheduling: 'eventType = \'UserDeactivated\''
    'school-management': 'eventType = \'UserDeactivated\''
  }
  'vairas-vehicle': {}
}
var subscriptions = flatten(map(items(topics), t => map(items(t.value), s => { topic: t.key, name: s.key, filter: s.value })))

resource bus 'Microsoft.ServiceBus/namespaces@2022-10-01-preview' = {
  name: serviceBusName
  location: location
  tags: tags
  sku: { name: 'Standard', tier: 'Standard' }   // topics need Standard
  properties: { minimumTlsVersion: '1.2' }
}

resource busTopics 'Microsoft.ServiceBus/namespaces/topics@2022-10-01-preview' = [for t in items(topics): {
  parent: bus
  name: t.key
}]

resource busSubscriptions 'Microsoft.ServiceBus/namespaces/topics/subscriptions@2022-10-01-preview' = [for s in subscriptions: {
  name: '${serviceBusName}/${s.topic}/${s.name}'
  properties: { maxDeliveryCount: 10, deadLetteringOnMessageExpiration: true }
  dependsOn: [ busTopics ]
}]

resource busFilters 'Microsoft.ServiceBus/namespaces/topics/subscriptions/rules@2022-10-01-preview' = [for (s, i) in subscriptions: {
  name: '${serviceBusName}/${s.topic}/${s.name}/vairas-filter'
  properties: { filterType: 'SqlFilter', sqlFilter: { sqlExpression: s.filter } }
  dependsOn: [ busSubscriptions[i] ]
}]

resource busRule 'Microsoft.ServiceBus/namespaces/authorizationRules@2022-10-01-preview' = {
  parent: bus
  name: 'vairas-apps'
  properties: { rights: [ 'Send', 'Listen' ] }   // no Manage: the applications cannot change the topology
}

// ------------------------------------------------------------------ database
resource postgres 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: postgresName
  location: dataLocation
  tags: tags
  sku: { name: 'Standard_B1ms', tier: 'Burstable' }
  properties: {
    version: '17'
    administratorLogin: postgresAdmin
    administratorLoginPassword: postgresAdminPassword
    storage: { storageSizeGB: 32 }
    backup: { backupRetentionDays: 7, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
    network: { publicNetworkAccess: 'Enabled' }
  }
}

resource postgresFirewall 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2024-08-01' = {
  parent: postgres
  name: 'vm-vairas'
  properties: { startIpAddress: publicIp.properties.ipAddress, endIpAddress: publicIp.properties.ipAddress }   // only the VM
}

resource postgresExtensions 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2024-08-01' = {
  parent: postgres
  name: 'azure.extensions'
  properties: { value: 'BTREE_GIST', source: 'user-override' }   // Scheduling exclusion constraints
}

// ------------------------------------------------------------------ AI
resource openAi 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: openAiName
  location: dataLocation
  tags: tags
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: openAiName
    disableLocalAuth: true   // keys disabled: managed identity only
    publicNetworkAccess: 'Enabled'
  }
}

resource model 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: openAi
  name: 'gpt-4.1-mini'
  sku: { name: 'GlobalStandard', capacity: 200 } // raised from 50 on 2026-12-04: 10 parallel assistant users were throttled (429)
  properties: { model: { format: 'OpenAI', name: 'gpt-4.1-mini', version: '2025-04-14' } }
}

// ------------------------------------------------------------------ monitoring
resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-vairas'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    workspaceCapping: { dailyQuotaGb: 1 }
  }
}

resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-vairas'
  location: location
  tags: tags
  kind: 'web'
  properties: { Application_Type: 'web', WorkspaceResourceId: logs.id }
}

// ------------------------------------------------------------------ secrets stored in Key Vault (values only from deployment)
resource secretPostgres 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: vault
  name: 'postgres-admin-password'
  properties: { value: postgresAdminPassword }
}

resource secretBus 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: vault
  name: 'servicebus-connection-string'
  properties: { value: busRule.listKeys().primaryConnectionString }
}

resource secretInsights 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: vault
  name: 'appinsights-connection-string'
  properties: { value: insights.properties.ConnectionString }
}
// smtp-password and vairas-generated-credentials are added by the administrator (scripts/generate_credentials.py).

// ------------------------------------------------------------------ access (RBAC, least privilege)
var roles = {
  keyVaultSecretsUser: '4633458b-17de-408a-b874-0445c86b69e6'
  keyVaultSecretsOfficer: 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7'
  storageBlobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  cognitiveServicesOpenAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
}

resource vmSecrets 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, vm.id, roles.keyVaultSecretsUser)
  properties: { principalId: vm.identity.principalId, principalType: 'ServicePrincipal', roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.keyVaultSecretsUser) }
}

resource adminSecrets 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, adminObjectId, roles.keyVaultSecretsOfficer)
  properties: { principalId: adminObjectId, principalType: 'User', roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.keyVaultSecretsOfficer) }
}

resource vmBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, vm.id, roles.storageBlobDataContributor)
  properties: { principalId: vm.identity.principalId, principalType: 'ServicePrincipal', roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageBlobDataContributor) }
}

resource vmOpenAi 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: openAi
  name: guid(openAi.id, vm.id, roles.cognitiveServicesOpenAiUser)
  properties: { principalId: vm.identity.principalId, principalType: 'ServicePrincipal', roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.cognitiveServicesOpenAiUser) }
}

output publicUrl string = 'https://${publicIp.properties.dnsSettings.fqdn}'
output vmPrincipalId string = vm.identity.principalId
