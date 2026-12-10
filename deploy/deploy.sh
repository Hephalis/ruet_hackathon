#!/usr/bin/env bash
# Usage: deploy/deploy.sh <ssh-target> <ssh-key>
set -euo pipefail
T=$1; K=$2
cd "$(dirname "$0")/.."
rsync -az --delete -e "ssh -i $K" --exclude .git --exclude __pycache__ --exclude .venv --exclude "*.key" ./ "$T":/tmp/nightwatch-src/
ssh -i "$K" "$T" 'set -e
id nightwatch >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin nightwatch
sudo mkdir -p /opt/nightwatch
sudo rsync -a --delete --exclude .venv /tmp/nightwatch-src/ /opt/nightwatch/
[ -x /opt/nightwatch/.venv/bin/uvicorn ] || sudo python3 -m venv /opt/nightwatch/.venv
sudo /opt/nightwatch/.venv/bin/pip install -q -r /opt/nightwatch/requirements.txt
sudo chown -R nightwatch:nightwatch /opt/nightwatch
sudo install -d -m 700 -o root -g root /etc/nightwatch
sudo test -f /etc/nightwatch/anthropic_api_key || sudo install -m 600 -o root -g root /dev/null /etc/nightwatch/anthropic_api_key
sudo cp /opt/nightwatch/deploy/nightwatch.service /etc/systemd/system/nightwatch.service
sudo systemctl daemon-reload
sudo systemctl enable --now nightwatch >/dev/null 2>&1
sudo systemctl restart nightwatch
for i in $(seq 1 30); do curl -sf http://127.0.0.1:8000/health && break; sleep 0.5; done
echo; systemctl is-active nightwatch'
