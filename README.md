# Vairas.Infrastructure

Azure infrastructure, production deployment and verified reference data of the Vairas driving-school platform
(diploma project). See **[DEPLOYMENT.md](DEPLOYMENT.md)** for the architecture, deployment steps, secrets, network and
the removal plan.

| Path | Content |
|---|---|
| `infra/main.bicep` | All Azure resources of `rg-vairas` (network, VM, PostgreSQL, Service Bus, Blob, Key Vault, OpenAI, monitoring, RBAC) |
| `infra/budget.bicep` | Subscription budget with alerts |
| `deploy/vairas_deploy.py` | Production deployment on the VM: Key Vault secrets → configuration → databases → Docker Compose |
| `deploy/Caddyfile` | Public TLS (Let's Encrypt) and routing to Gateway / Frontend |
| `deploy/otel-collector.yaml` | Telemetry export to Application Insights |
| `deploy/settings.json` | Non-secret environment settings |
| `reference-data/` | Lithuanian legal reference data with sources (categories, scheduling rules, category B programme, journal checklist) |
| `seed/seed.py` | Demonstration data through the public API |
| `scripts/` | VM bootstrap, credential generation, teardown |

Nothing in this repository is secret: every credential is in Azure Key Vault.
