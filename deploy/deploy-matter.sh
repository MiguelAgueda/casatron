#!/usr/bin/env bash
# Deploy the Casatron Matter bridge to a Pi: rsync matter/, run npm ci when
# the lock file changed, install/refresh the systemd unit, restart the
# service, and print a smoke check. Idempotent — safe to re-run.
# Restarting makes every device blink offline in SmartThings, which is why
# this is separate from deploy.sh.
#
# Usage:
#   deploy/deploy-matter.sh <user>@<pi-host>
#   PI_HOST=<user>@<pi-host> deploy/deploy-matter.sh
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: deploy/deploy-matter.sh <user@host>
       PI_HOST=<user@host> deploy/deploy-matter.sh

Rsyncs matter/ to /opt/casatron/matter on the Pi, runs `npm ci --omit=dev`
when package-lock.json changed (or node_modules is missing), installs the
casatron-matter systemd unit, then restarts and status-checks the service.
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
MATTER_DIR="$REMOTE_DIR/matter"

# Assume the ssh user is also the service user (casatron-matter.service
# runs as User=pi; adjust both together if you use a different account).
REMOTE_USER="${HOST%@*}"
if [[ "$REMOTE_USER" == "$HOST" ]]; then
  REMOTE_USER="$(ssh "$HOST" whoami)"
fi

echo "==> Ensuring $MATTER_DIR exists and is owned by $REMOTE_USER"
ssh "$HOST" "sudo mkdir -p '$MATTER_DIR' && sudo chown -R '$REMOTE_USER:$REMOTE_USER' '$MATTER_DIR'"

echo "==> Syncing matter/"
rsync -av --delete \
  --exclude '/node_modules' \
  --exclude '/test' \
  --exclude '/.lock.sha256' \
  "$REPO_ROOT/matter/" "$HOST:$MATTER_DIR/"

echo "==> Installing dependencies if the lock file changed"
ssh "$HOST" bash -s <<EOF
set -euo pipefail
cd "$MATTER_DIR"
new="\$(sha256sum package-lock.json | cut -d' ' -f1)"
old="\$(cat .lock.sha256 2>/dev/null || true)"
if [[ "\$new" != "\$old" || ! -d node_modules ]]; then
  npm ci --omit=dev
  echo "\$new" > .lock.sha256
else
  echo "package-lock.json unchanged, skipping npm ci"
fi
EOF

echo "==> Installing systemd unit"
ssh "$HOST" "sudo tee /etc/systemd/system/casatron-matter.service >/dev/null" \
  < "$REPO_ROOT/deploy/casatron-matter.service"
ssh "$HOST" bash -s <<'EOF'
set -euo pipefail
sudo systemctl daemon-reload
sudo systemctl enable casatron-matter
sudo systemctl restart casatron-matter
EOF

sleep 2  # let the service start before the smoke check

echo "==> Service status (smoke check)"
ssh "$HOST" "sudo systemctl status casatron-matter --no-pager | head -20"

echo "==> Recent journal (smoke check)"
ssh "$HOST" "sudo journalctl -u casatron-matter --no-pager -n 20"

echo "==> Deploy complete"
