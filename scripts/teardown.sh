#!/usr/bin/env bash
# Removes every Azure resource of the Vairas diploma deployment. Run after the review period (tag delete-after=2026-12-24).
# Irreversible: databases, documents and secrets are deleted and purged.
set -euo pipefail
RG=rg-vairas
export MSYS_NO_PATHCONV=1

read -r -p "Delete resource group $RG and purge Key Vault kv-vairas and OpenAI oai-vairas? Type DELETE: " answer
[ "$answer" = "DELETE" ] || { echo "Cancelled."; exit 1; }

az group delete -n "$RG" --yes
# Soft-deleted resources would otherwise be retained (and keep their names reserved).
az keyvault purge -n kv-vairas --location austriaeast || true
az cognitiveservices account purge -g "$RG" -n oai-vairas -l polandcentral || true
az consumption budget delete --budget-name vairas-budget || true

echo "Remaining resources tagged project=vairas (expected: none):"
az resource list --tag project=vairas --query "[].{name:name,type:type}" -o table
