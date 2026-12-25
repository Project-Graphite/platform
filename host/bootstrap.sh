#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ] || { [ ! -f /etc/graphite/agent.env ] && { [ -z "${DEPLOY_TOKEN:-}" ] || [ -z "${CF_DNS_API_TOKEN:-}" ]; }; }; then
  echo "usage: sudo DEPLOY_TOKEN=<token> CF_DNS_API_TOKEN=<token> sh bootstrap.sh" >&2
  echo "The tokens are only needed the first time." >&2
  exit 1
fi

docker compose version
python3 --version
docker network inspect edge >/dev/null 2>&1 || docker network create edge

if [ ! -f /etc/graphite/agent.env ]; then
  install -d -m 700 /etc/graphite
  umask 077
  printf 'CF_DNS_API_TOKEN=%s\n' "$CF_DNS_API_TOKEN" > /etc/graphite/edge.env
  printf 'DEPLOY_TOKEN=%s\nBIND=%s\n' "$DEPLOY_TOKEN" "$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')" > /etc/graphite/agent.env
  umask 022
fi

echo 'vm.swappiness = 10' > /etc/sysctl.d/90-graphite.conf
sysctl -q -p /etc/sysctl.d/90-graphite.conf
systemctl mask --now ModemManager multipathd.socket multipathd udisks2 fwupd-refresh.timer fwupd

source=$(mktemp -d)
trap 'rm -rf "$source"' EXIT
curl -fsSL "https://github.com/Project-Graphite/platform/archive/main.tar.gz" | tar -xz -C "$source" --strip-components=1

mkdir -p /srv/graphite/bin
install -m 755 "$source/host/agent.py" /srv/graphite/bin/agent.py
ln -sf agent.py /srv/graphite/bin/graphite-up
install -m 644 "$source/host/graphite-agent.service" /etc/systemd/system/graphite-agent.service
cp -r "$source/edge" /srv/graphite/

systemctl daemon-reload
systemctl enable graphite-agent
systemctl restart graphite-agent
/srv/graphite/bin/graphite-up edge
echo "The edge and the deploy agent are running."
