#!/usr/bin/env bash
# One-time Pi bootstrap for Zigbee2MQTT (the Zigbee side of Casatron's ambient
# lights). Run AFTER setup-pi.sh (needs Mosquitto) and after flashing the
# ZBDongle-E from the laptop (docs/zigbee-setup.md). Idempotent: re-running
# keeps an existing Z2M configuration.yaml and network key untouched.
#
# Usage:
#   deploy/setup-zigbee.sh pi@raspberrypi.local
#   PI_HOST=pi@raspberrypi.local deploy/setup-zigbee.sh
#
# Optional env: ZB_RESET_PASSWORD=1 re-prompts the zigbee2mqtt MQTT password
# even if data/secret.yaml already exists.
set -euo pipefail

# Zigbee2MQTT requires Node.js ^22.2 || ^24 (engines field of the 2.14.3
# package.json). Node 22 is the newest line with official 32-bit ARM builds
# (v24 has none), so it works for armv7l and aarch64 alike. Checked 2026-11-05.
NODE_VERSION="22.23.4"
NODE_MIN_MAJOR=22      # an existing node of major 22 (>= 22.2) or >= 24 is kept
Z2M_VERSION="2.14.3"   # release tag, checked 2026-11-05
Z2M_DIR=/opt/zigbee2mqtt
PASSWD_FILE=/etc/mosquitto/passwd

usage() {
  cat <<'EOT'
Usage: deploy/setup-zigbee.sh <user@host>
       PI_HOST=<user@host> deploy/setup-zigbee.sh

Installs Node.js + Zigbee2MQTT (pinned) on the Pi, creates the "zigbee2mqtt"
MQTT user, writes Z2M's configuration.yaml (only if absent), and installs and
enables zigbee2mqtt.service. Prerequisite: deploy/setup-pi.sh already ran.
EOT
}

HOST="${1:-${PI_HOST:-}}"
if [[ -z "$HOST" ]]; then
  usage
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REMOTE_USER="${HOST%@*}"
if [[ "$REMOTE_USER" == "$HOST" ]]; then
  REMOTE_USER="$(ssh "$HOST" whoami)"
fi

echo "==> Pi facts"
ARCH="$(ssh "$HOST" uname -m)"
ssh "$HOST" bash -s <<'EOT'
echo "arch:    $(uname -m) (userland $(getconf LONG_BIT)-bit)"
echo "model:   $(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo unknown)"
echo "memory:  $(free -m | awk '/^Mem:/ {print $2 " MB total, " $7 " MB available"}')"
echo "node:    $(node --version 2>/dev/null || echo 'not installed')"
EOT

case "$ARCH" in
  armv7l)  NODE_ARCH=armv7l ;;
  aarch64) NODE_ARCH=arm64 ;;
  *)
    echo "ERROR: unsupported architecture '$ARCH' (need armv7l or aarch64)." >&2
    exit 1
    ;;
esac

echo "==> Installing packages (git, build tools, libsystemd-dev, xz-utils)"
ssh "$HOST" "sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y curl git make g++ gcc libsystemd-dev xz-utils"

echo "==> Ensuring Node.js (need ^22.2 or >=24; pinned $NODE_VERSION otherwise)"
ssh "$HOST" bash -s <<EOT
set -euo pipefail
ok=0
if command -v node >/dev/null 2>&1; then
  v="\$(node --version | sed 's/^v//')"
  major="\${v%%.*}"; rest="\${v#*.}"; minor="\${rest%%.*}"
  if [[ "\$major" -ge 24 ]] || { [[ "\$major" -eq $NODE_MIN_MAJOR ]] && [[ "\$minor" -ge 2 ]]; }; then
    ok=1
  fi
fi
if [[ "\$ok" -eq 1 ]]; then
  echo "node \$(node --version) is new enough; leaving it alone"
else
  url="https://nodejs.org/dist/v$NODE_VERSION/node-v$NODE_VERSION-linux-$NODE_ARCH.tar.xz"
  echo "installing \$url to /usr/local"
  curl -fsSL "\$url" | sudo tar -xJ -C /usr/local --strip-components=1 --no-same-owner \
    --exclude='*/CHANGELOG.md' --exclude='*/LICENSE' --exclude='*/README.md'
  hash -r
fi
# /usr/local/bin must win over any old /usr/bin/node for the systemd unit.
node --version
sudo env "PATH=\$PATH" corepack enable
EOT

echo "==> Ensuring $Z2M_DIR at $Z2M_VERSION"
ssh "$HOST" bash -s <<EOT
set -euo pipefail
sudo mkdir -p '$Z2M_DIR'
sudo chown '$REMOTE_USER:$REMOTE_USER' '$Z2M_DIR'
if [[ -d '$Z2M_DIR/.git' ]]; then
  cd '$Z2M_DIR'
  git fetch --depth 1 origin tag '$Z2M_VERSION' --no-tags
  git checkout -q '$Z2M_VERSION'
else
  git clone --depth 1 --branch '$Z2M_VERSION' https://github.com/Koenkk/zigbee2mqtt.git '$Z2M_DIR'
fi
cd '$Z2M_DIR'
mkdir -p data
pnpm install --frozen-lockfile
EOT

echo "==> zigbee2mqtt MQTT user"
HAVE_SECRET=0
if ssh "$HOST" "test -f '$Z2M_DIR/data/secret.yaml'"; then HAVE_SECRET=1; fi
if [[ "$HAVE_SECRET" -eq 1 && "${ZB_RESET_PASSWORD:-0}" != 1 ]]; then
  echo "data/secret.yaml exists; keeping the current password (ZB_RESET_PASSWORD=1 to change it)"
else
  echo "Choose a password for MQTT user 'zigbee2mqtt' (you will be prompted by mosquitto_passwd)."
  if ssh "$HOST" "sudo test -f '$PASSWD_FILE'"; then
    ssh -t "$HOST" "sudo mosquitto_passwd '$PASSWD_FILE' zigbee2mqtt"
  else
    ssh -t "$HOST" "sudo mosquitto_passwd -c '$PASSWD_FILE' zigbee2mqtt"
  fi
  # Z2M needs the plaintext too; it goes over ssh stdin, never a command line.
  read -r -s -p "Type the same password again for Z2M's secret.yaml: " ZB_PW
  echo
  [[ -n "$ZB_PW" ]] || { echo "ERROR: empty password" >&2; exit 1; }
  printf 'password: "%s"\n' "$ZB_PW" | ssh "$HOST" "umask 077 && cat > '$Z2M_DIR/data/secret.yaml' && chmod 600 '$Z2M_DIR/data/secret.yaml'"
  unset ZB_PW
  ssh "$HOST" "sudo systemctl reload mosquitto"
fi

echo "==> Z2M configuration.yaml"
if ssh "$HOST" "test -f '$Z2M_DIR/data/configuration.yaml'"; then
  echo "configuration.yaml exists; leaving it (and its network key) untouched"
else
  mapfile -t PORTS < <(ssh "$HOST" 'ls /dev/serial/by-id/* 2>/dev/null' || true)
  if [[ ${#PORTS[@]} -eq 0 ]]; then
    echo "ERROR: no /dev/serial/by-id/* devices. Plug in the ZBDongle-E (short USB extension cable) and re-run." >&2
    exit 1
  elif [[ ${#PORTS[@]} -eq 1 ]]; then
    SERIAL_PORT="${PORTS[0]}"
  else
    echo "Several serial devices found:"
    PS3="Which one is the ZBDongle-E? "
    select SERIAL_PORT in "${PORTS[@]}"; do
      [[ -n "$SERIAL_PORT" ]] && break
    done
  fi
  echo "Using serial port $SERIAL_PORT"
  sed "s|__SERIAL_PORT__|$SERIAL_PORT|" "$SCRIPT_DIR/z2m-configuration.yaml" \
    | ssh "$HOST" "umask 077 && cat > '$Z2M_DIR/data/configuration.yaml'"
fi

echo "==> Installing systemd unit"
sed "s|__USER__|$REMOTE_USER|" "$SCRIPT_DIR/zigbee2mqtt.service" \
  | ssh "$HOST" "sudo tee /etc/systemd/system/zigbee2mqtt.service >/dev/null"
ssh "$HOST" "sudo systemctl daemon-reload && sudo systemctl enable zigbee2mqtt && sudo systemctl restart zigbee2mqtt"

echo "==> Service status"
ssh "$HOST" "sleep 5; sudo systemctl status zigbee2mqtt --no-pager | head -20"
echo "==> Recent journal"
ssh "$HOST" "sudo journalctl -u zigbee2mqtt --no-pager -n 20"

cat <<EOT

==> Zigbee2MQTT installed. Next: docs/zigbee-setup.md step 3 onward (pairing).
    Frontend: http://${HOST#*@}:8081/
    Note: the first start generates the network key into data/configuration.yaml.
    Back that file up; never commit it.
EOT
