#!/usr/bin/env bash
# One-time Pi bootstrap: installs Mosquitto + deploy prerequisites, installs
# the broker config, creates MQTT users (passwords prompted interactively
# over ssh, never passed on a command line), enables the broker, then runs
# deploy.sh to install the Casatron service itself. Idempotent — re-running
# re-prompts passwords for the listed users and refreshes everything else.
#
# Usage:
#   deploy/setup-pi.sh pi@raspberrypi.local [extra-mqtt-user ...]
#   PI_HOST=pi@raspberrypi.local deploy/setup-pi.sh [extra-mqtt-user ...]
#
# The "casatron" MQTT user (used by the orchestrator) is always created;
# extra args are additional usernames, e.g. one per casita node:
#   deploy/setup-pi.sh pi@raspberrypi.local casita-1
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: deploy/setup-pi.sh <user@host> [extra-mqtt-user ...]
       PI_HOST=<user@host> deploy/setup-pi.sh [extra-mqtt-user ...]

One-time Pi setup: installs mosquitto (+ python3-venv/rsync for deploys),
installs deploy/mosquitto.conf as a conf.d drop-in, creates the "casatron"
MQTT user plus any extra users given (interactive password prompts), enables
the broker, then runs deploy/deploy.sh.
EOF
}

if [[ -n "${PI_HOST:-}" ]]; then
  HOST="$PI_HOST"
elif [[ $# -ge 1 ]]; then
  HOST="$1"
  shift
else
  usage
  exit 1
fi
MQTT_USERS=("casatron" "$@")

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PASSWD_FILE=/etc/mosquitto/passwd

echo "==> Installing packages (mosquitto, mosquitto-clients, python3-venv, rsync)"
ssh "$HOST" "sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y mosquitto mosquitto-clients python3-venv rsync"

echo "==> Installing broker config to /etc/mosquitto/conf.d/casatron.conf"
ssh "$HOST" "sudo tee /etc/mosquitto/conf.d/casatron.conf >/dev/null" < "$SCRIPT_DIR/mosquitto.conf"

for user in "${MQTT_USERS[@]}"; do
  echo "==> Setting MQTT password for user '$user' (you will be prompted)"
  if ssh "$HOST" "sudo test -f '$PASSWD_FILE'"; then
    ssh -t "$HOST" "sudo mosquitto_passwd '$PASSWD_FILE' '$user'"
  else
    ssh -t "$HOST" "sudo mosquitto_passwd -c '$PASSWD_FILE' '$user'"
  fi
done

echo "==> Locking down password file permissions"
ssh "$HOST" "sudo chown root:mosquitto '$PASSWD_FILE' 2>/dev/null || sudo chown root:root '$PASSWD_FILE'; sudo chmod 640 '$PASSWD_FILE'"

echo "==> Enabling and restarting mosquitto"
ssh "$HOST" "sudo systemctl enable mosquitto && sudo systemctl restart mosquitto && systemctl is-active mosquitto"

echo "==> Deploying Casatron"
"$SCRIPT_DIR/deploy.sh" "$HOST"

cat <<EOF

==> One-time setup complete. Remaining manual step:
    Edit /etc/casatron/config.yaml on the Pi so mqtt.password matches the
    'casatron' password you just set (and adjust units/schedules), then:
      ssh $HOST sudo systemctl restart casatron
    Casita firmware secrets (mqtt_user/mqtt_password) must match one of the
    MQTT users created above.
EOF
