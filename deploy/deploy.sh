#!/usr/bin/env bash
# Deploy Casatron to a Pi: rsync the orchestrator + deploy/ files, ensure a
# venv with an editable install, install/refresh the systemd unit, restart
# the service, and print a smoke check. Idempotent — safe to re-run.
#
# Usage:
#   deploy/deploy.sh pi@raspberrypi.local
#   PI_HOST=pi@raspberrypi.local deploy/deploy.sh
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: deploy/deploy.sh <user@host>
       PI_HOST=<user@host> deploy/deploy.sh

Rsyncs orchestrator/ and deploy/ to /opt/casatron on the Pi, (re)creates the
venv and installs casatron editable, installs the systemd unit and log/config
dirs, then restarts and status-checks the service.
EOF
}

HOST="${1:-${PI_HOST:-}}"
if [[ -z "$HOST" ]]; then
  usage
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REMOTE_DIR=/opt/casatron

# Assume the ssh user is also the service user (matches casatron.service's
# default User=pi; adjust both together if you use a different account).
REMOTE_USER="${HOST%@*}"
if [[ "$REMOTE_USER" == "$HOST" ]]; then
  REMOTE_USER="$(ssh "$HOST" whoami)"
fi

echo "==> Ensuring $REMOTE_DIR exists and is owned by $REMOTE_USER"
ssh "$HOST" "sudo mkdir -p '$REMOTE_DIR' && sudo chown -R '$REMOTE_USER:$REMOTE_USER' '$REMOTE_DIR'"

echo "==> Syncing orchestrator/"
rsync -av --delete \
  --exclude '.venv' \
  --exclude 'venv' \
  --exclude '__pycache__' \
  --exclude 'tests' \
  --exclude '*.db' \
  --exclude '.pytest_cache' \
  --exclude '*.egg-info' \
  "$REPO_ROOT/orchestrator/" "$HOST:$REMOTE_DIR/orchestrator/"

echo "==> Syncing deploy/"
rsync -av --delete "$REPO_ROOT/deploy/" "$HOST:$REMOTE_DIR/deploy/"

echo "==> Ensuring venv and editable install"
ssh "$HOST" bash -s <<EOF
set -euo pipefail
if [[ ! -x "$REMOTE_DIR/venv/bin/python" ]]; then
  python3 -m venv "$REMOTE_DIR/venv"
fi
"$REMOTE_DIR/venv/bin/pip" install --upgrade pip
"$REMOTE_DIR/venv/bin/pip" install -e "$REMOTE_DIR/orchestrator"
EOF

echo "==> Ensuring log dir and config"
ssh "$HOST" bash -s <<EOF
set -euo pipefail
sudo mkdir -p /var/log/casatron /etc/casatron
sudo chown -R '$REMOTE_USER:$REMOTE_USER' /var/log/casatron
if [[ ! -f /etc/casatron/config.yaml ]]; then
  sudo cp "$REMOTE_DIR/orchestrator/config.example.yaml" /etc/casatron/config.yaml
  echo "Installed default config at /etc/casatron/config.yaml — edit it before relying on schedules."
fi
EOF

echo "==> Installing systemd unit"
ssh "$HOST" bash -s <<EOF
set -euo pipefail
sudo cp "$REMOTE_DIR/deploy/casatron.service" /etc/systemd/system/casatron.service
sudo systemctl daemon-reload
sudo systemctl enable casatron
sudo systemctl restart casatron
EOF

echo "==> Service status (smoke check)"
ssh "$HOST" "sudo systemctl status casatron --no-pager | head -20"

echo "==> Recent journal (smoke check)"
ssh "$HOST" "sudo journalctl -u casatron --no-pager -n 20"

echo "==> Deploy complete"
