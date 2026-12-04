// Subscription budget with e-mail alerts (Azure for Students credit protection).
// az deployment sub create -l austriaeast -f infra/budget.bicep -p contactEmail=<address> startDate=2026-12-01
targetScope = 'subscription'

param amount int = 80
param startDate string
@description('Recipient of the budget alerts. Passed at deployment time; not stored in the repository.')
param contactEmail string

resource budget 'Microsoft.Consumption/budgets@2023-11-01' = {
  name: 'vairas-budget'
  properties: {
    category: 'Cost'
    amount: amount
    timeGrain: 'Monthly'
    timePeriod: { startDate: startDate }
    notifications: {
      actual50: { enabled: true, operator: 'GreaterThanOrEqualTo', threshold: 50, thresholdType: 'Actual', contactEmails: [ contactEmail ] }
      actual80: { enabled: true, operator: 'GreaterThanOrEqualTo', threshold: 80, thresholdType: 'Actual', contactEmails: [ contactEmail ] }
      actual100: { enabled: true, operator: 'GreaterThanOrEqualTo', threshold: 100, thresholdType: 'Actual', contactEmails: [ contactEmail ] }
      forecast100: { enabled: true, operator: 'GreaterThanOrEqualTo', threshold: 100, thresholdType: 'Forecasted', contactEmails: [ contactEmail ] }
    }
  }
}
