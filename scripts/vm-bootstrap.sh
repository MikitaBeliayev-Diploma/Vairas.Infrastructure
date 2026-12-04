#!/usr/bin/env bash
# Prepares the Ubuntu 24.04 VM and runs the deployment. Idempotent; safe to run again for every release.
# Executed through "az vm run-command invoke" (port 22 stays closed) or over SSH as root.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

if ! command -v docker >/dev/null; then
  apt-get update -q
  apt-get install -yq ca-certificates curl git python3
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -yq docker-ce docker-ce-cli containerd.io docker-compose-plugin
  systemctl enable --now docker
fi

# Small swap file: EF migration scripts are generated in an SDK container next to the running stack.
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

mkdir -p /opt/vairas
if [ -d /opt/vairas/infrastructure/.git ]; then
  git -C /opt/vairas/infrastructure fetch -q --depth 1 origin main
  git -C /opt/vairas/infrastructure reset -q --hard FETCH_HEAD
else
  git clone -q --depth 1 https://github.com/MikitaBeliayev-Diploma/Vairas.Infrastructure.git /opt/vairas/infrastructure
fi

python3 /opt/vairas/infrastructure/deploy/vairas_deploy.py "${1:-up}" ${2:+"$2"} 2>&1 | tee -a /opt/vairas/deploy.log
