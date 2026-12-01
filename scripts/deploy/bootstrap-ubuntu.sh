#!/usr/bin/env bash
# CashCompass host bootstrap — idempotent, run once as root on the SWAS instance.
# PRD D15 (revised 2026-11-02): single Ubuntu 24.04 host, compose stack on :8000.
# Usage: bash /opt/cashcompass/scripts/deploy/bootstrap-ubuntu.sh
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then echo "run as root" >&2; exit 1; fi

# 1. Docker CE + compose plugin from the Aliyun apt mirror. get.docker.com is
#    unreliable from the mainland (connection resets); the apt route is
#    deterministic and idempotent.
if ! command -v docker >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://mirrors.aliyun.com/docker-ce/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://mirrors.aliyun.com/docker-ce/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" > /etc/apt/sources.list.d/docker.list
  apt-get update -y
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker

# 2. Registry mirrors for the mainland network. DOCKER_MIRROR, when set, is the
#    account's own Aliyun accelerator (cr.console.aliyun.com -> image accelerator);
#    the public mirrors are fallbacks; Docker Hub is always last.
MIRROR_JSON='["https://docker.m.daocloud.io", "https://docker.1ms.run"]'
if [[ -n "${DOCKER_MIRROR:-}" ]]; then
  MIRROR_JSON="[\"${DOCKER_MIRROR}\", \"https://docker.m.daocloud.io\", \"https://docker.1ms.run\"]"
fi
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<EOF
{
  "registry-mirrors": ${MIRROR_JSON},
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" }
}
EOF
systemctl restart docker

# 3. Swap: 2 GiB hosts OOM during image builds and PostgreSQL warm-up.
if [[ $(free -g | awk '/^Mem:/{print $2}') -lt 3 ]] && ! swapon --show | grep -q .; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 4. Report.
docker --version
docker compose version
free -h | head -2
echo "bootstrap OK"
