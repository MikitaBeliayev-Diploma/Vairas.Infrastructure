# Vairas — cloud deployment (Azure)

Public URL: **https://vairas-diploma.austriaeast.cloudapp.azure.com**
Source code: https://github.com/MikitaBeliayev-Diploma (11 service repositories, Frontend, this repository)
Environment: `ASPNETCORE_ENVIRONMENT=Production` — the same production checks as in a real installation; no demo mode.

## 1. Architecture

```
                 Internet (443/80 only)
                          │
          ┌───────────────▼────────────────────────────── vm-vairas (Ubuntu 24.04, B2as_v2, Austria East)
          │  Caddy  — Let's Encrypt TLS for the Azure DNS name
          │    ├─ /api/*  → Gateway https://localhost:7000 (internal CA)
          │    └─ /*      → Frontend (Angular, nginx)
          │  Gateway → Authentication · UserManagement · SchoolManagement · Scheduling · VehicleManagement
          │            LearningTracking · Notifications · DocumentManagement · Chat · MCP   (HTTPS on localhost)
          │  ClamAV (document scanning) · OpenTelemetry Collector
          └───┬──────────┬──────────────┬──────────────┬───────────────┬──────────────┬─────────
              │ TLS      │ SAS (AMQP)   │ Entra ID (MI)│ Entra ID (MI) │ Entra ID (MI)│ OTLP→HTTPS
              ▼          ▼              ▼              ▼               ▼              ▼
   PostgreSQL Flexible  Service Bus   Blob Storage   Key Vault       Azure OpenAI   Application Insights
   psql-vairas-pl       sb-vairas     stvairas2026   kv-vairas       oai-vairas     appi-vairas → log-vairas
   (Poland Central,     (Standard,    (VNet rule,    (RBAC, secrets) (gpt-4.1-mini, (30 days, 1 GB/day cap)
    9 databases,        5 topics,      no keys,                       keys disabled)
    least-privilege     8 filtered     no public
    roles per service)  subscriptions) access)
```

Every service has its own database and its own PostgreSQL roles (migration owner, runtime, and where needed worker /
delivery / outbox). Services exchange integration events only through Service Bus topics with SQL filters per consumer.
Container images are built by GitHub Actions in each repository and published to GHCR
(`ghcr.io/mikitabeliayev-diploma/vairas-<service>:latest`).

## 2. Managed cloud services

| Service | Resource | Used for |
|---|---|---|
| Azure Database for PostgreSQL Flexible Server 17 | `psql-vairas-pl` | 9 service databases; SSL required; backups 7 days |
| Azure Service Bus (Standard) | `sb-vairas` | Integration events between services (outbox/inbox) |
| Azure Blob Storage | `stvairas2026` | Generated documents (journals, certificates, uploads) |
| Azure Key Vault | `kv-vairas` | All secrets of the deployment |
| Azure OpenAI | `oai-vairas` / `gpt-4.1-mini` | AI assistant (Chat service, MCP tools) |
| Application Insights + Log Analytics | `appi-vairas`, `log-vairas` | Traces, metrics and logs of all services |
| Azure Cost Management budget | `vairas-budget` | 80/month, alerts at 50/80/100 % and forecast |

## 3. Secrets

No secret is stored in Git, in images or in the template. The VM reads them from Key Vault at deployment time with its
**system-assigned managed identity** (role *Key Vault Secrets User*) through the instance metadata endpoint.

| Key Vault secret | Content |
|---|---|
| `postgres-admin-password` | PostgreSQL server administrator (used only to create roles and databases) |
| `servicebus-connection-string` | SAS rule `vairas-apps` — Send + Listen, no Manage |
| `appinsights-connection-string` | Telemetry ingestion |
| `smtp-password` | Gmail app password of the system mailbox (registration and password reset codes) |
| `vairas-generated-credentials` | Generated: 25 database role passwords, 9 workload client secrets, internal TLS and token-signing certificates |

Blob Storage and Azure OpenAI have **key access disabled**; the VM identity has *Storage Blob Data Contributor* and
*Cognitive Services OpenAI User* on exactly those resources. Workload client secrets are stored in Authentication only as
Argon2id hashes.

## 4. Network

| Control | Setting |
|---|---|
| NSG `nsg-vm-vairas` | Inbound only 443 (HTTPS) and 80 (ACME challenge + redirect). **SSH closed** — administration via `az vm run-command` |
| Public TLS | Let's Encrypt certificate, HSTS; HTTP redirects to HTTPS |
| Internal traffic | All services listen on HTTPS on the loopback of a shared network namespace; ports are not published on the VM |
| PostgreSQL | Firewall allows only the VM public IP; `sslmode` VerifyFull |
| Blob Storage | Default **Deny**; allowed only from subnet `snet-austriaeast-1` (service endpoint); no public containers |
| Gateway | Trusts forwarded headers only from Caddy (127.0.0.1); CORS limited to the public origin; rate limits per client |

## 5. Deployment steps

Prerequisites: Azure CLI (logged in), Docker, the repositories made public on GitHub, images published to GHCR.

```bash
# 1. Infrastructure (once). Secret values are passed on the command line, never committed.
az group create -n rg-vairas -l austriaeast --tags project=vairas purpose=diploma delete-after=2027-02-28
az deployment group create -g rg-vairas -f infra/main.bicep \
   -p sshPublicKey="$(cat ~/.ssh/id_ed25519.pub)" postgresAdminPassword="<generated>" adminObjectId="$(az ad signed-in-user show --query id -o tsv)"
az deployment sub create -l austriaeast -f infra/budget.bicep -p startDate=2026-12-01 contactEmail=<address>

# 2. Remaining secrets (once)
az keyvault secret set --vault-name kv-vairas -n smtp-password --file <file-with-app-password>
python scripts/generate_credentials.py --backend <path to cloned service repositories>

# 3. Application (every release) — runs on the VM without SSH
az vm run-command invoke -g rg-vairas -n vm-vairas --command-id RunShellScript --scripts @scripts/vm-bootstrap.sh
```

`vm-bootstrap.sh` installs Docker, clones this repository and runs `deploy/vairas_deploy.py up`, which:

1. reads the secrets from Key Vault (managed identity);
2. clones the public service repositories (for SQL grant files and EF migrations);
3. renders `appsettings.Production.json` for every service and the Compose file;
4. creates the PostgreSQL roles and databases, applies migrations (idempotent EF scripts, Chat/Notifications migrators)
   and the least-privilege grant files, provisions the school tenant and the AI model deployment record;
5. pulls the GHCR images and starts the stack; waits until every service reports `/health/ready`.

```bash
# 4. Demonstration data (once) — through the public API, as real users would
az vm run-command invoke -g rg-vairas -n vm-vairas --command-id RunShellScript --scripts "python3 /opt/vairas/infrastructure/seed/seed.py"
```

The seed registers and binds the platform operator, imports the **verified Lithuanian reference data**
(`reference-data/`, with legal sources: SEAKI Art. 23, VMTA order 2B-84 as amended from 2026-11-01) and fills the
**20 schools** of `deploy/settings.json` (Vilnius plus 19 "Vairas demo – <city>" tenants). Each school gets an
Administrator invited by the operator, two Teachers with the Assessor permission, four Students in two groups, a
branch, two vehicles, the published category B programme, daily practical lessons for eight working days, group
theory lessons and an active document template for the practical journal and for the completion report. The first
school also has a planning demonstration learner (Tomas Urbonas) with all practical lessons but three booked, so the
schedule planner returns a feasible proposal for one window of a day. In total 142 accounts and about 800 lessons
after the first run; every further run adds the lessons of the next eight working days. Every account verifies its e-mail address with a real
message (plus-addresses of the system mailbox, read over IMAP). The seed is resumable (`/opt/vairas/state/seed-state.json`).

The demonstration accounts are kept in Key Vault, not on disk:

```bash
az keyvault secret show --vault-name kv-vairas -n demo-accounts --query value -o tsv
```

### Verified on the deployed environment (2026-12-04)

| Check | Result |
|---|---|
| Public HTTPS, Let's Encrypt certificate, HTTP → HTTPS redirect | OK |
| All 11 services `/health/ready` in `Production` | Healthy |
| AI assistant answers a student's question with MCP tool data (Azure OpenAI, managed identity) | OK |
| Document upload → ClamAV scan → Blob Storage (managed identity, VNet-restricted) | `Clean`, stored |
| Integration events over Service Bus (lesson → notifications) | OK |
| Traces, metrics and logs in Application Insights (via OpenTelemetry Collector) | Received from all services |

## 6. Removing every resource after the review

All resources are in one resource group and carry the tag `delete-after=2027-02-28`.

```bash
bash scripts/teardown.sh
```

The script deletes the resource group (VM, disk, network, PostgreSQL, Service Bus, Storage, Key Vault, OpenAI,
monitoring), purges the soft-deleted Key Vault and the Azure OpenAI account so nothing is retained, deletes the budget,
and lists anything still tagged `project=vairas`. Images on GHCR and the GitHub repositories are not Azure resources and
stay as the submitted source.

## 7. Mapping to the "Cloud" criterion

| Requirement | Where |
|---|---|
| Publicly accessible URL | https://vairas-diploma.austriaeast.cloudapp.azure.com (§1) |
| Repository | https://github.com/MikitaBeliayev-Diploma/Vairas.Infrastructure and the service repositories |
| Deployment steps | §5, `scripts/vm-bootstrap.sh`, `deploy/vairas_deploy.py` |
| Architecture | §1, `infra/main.bicep` |
| At least one managed service | §2 — PostgreSQL, Service Bus, Blob, Key Vault, Azure OpenAI, Application Insights |
| Secrets in a secret store | §3 — Azure Key Vault + managed identity, keys disabled on Blob/OpenAI |
| Network configuration | §4 — NSG, firewall, VNet service endpoint, TLS |
| Plan to remove all resources | §6, `scripts/teardown.sh` |
