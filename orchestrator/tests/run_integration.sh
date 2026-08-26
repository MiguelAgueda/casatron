#!/usr/bin/env bash
# Run the integration test suite against a throwaway anonymous MQTT broker.
# Uses a native mosquitto if installed; otherwise falls back to an
# eclipse-mosquitto container via podman (or docker) — so no local mosquitto
# install is required. Invoked by `make integration`.
set -euo pipefail

PORT="${MOSQ_PORT:-18830}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PYTEST="${PYTEST:-$REPO_ROOT/orchestrator/.venv/bin/pytest}"
CONTAINER_NAME=casatron-integration-mosq
IMAGE=docker.io/library/eclipse-mosquitto:2

CONF="$(mktemp)"
MOSQ_PID=""
ENGINE=""

cleanup() {
  if [[ -n "$MOSQ_PID" ]]; then kill "$MOSQ_PID" 2>/dev/null || true; fi
  if [[ -n "$ENGINE" ]]; then "$ENGINE" stop "$CONTAINER_NAME" >/dev/null 2>&1 || true; fi
  rm -f "$CONF"
}
trap cleanup EXIT

wait_for_port() {
  for _ in $(seq 1 50); do
    if (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then
      exec 3>&- 3<&- 2>/dev/null || true
      return 0
    fi
    sleep 0.2
  done
  echo "error: broker did not come up on 127.0.0.1:$PORT" >&2
  return 1
}

if command -v mosquitto >/dev/null 2>&1; then
  # Mosquitto 2.x defaults to allow_anonymous=false whenever a listener is
  # defined (including via -p), so an explicit conf is required either way.
  printf 'listener %s 127.0.0.1\nallow_anonymous true\n' "$PORT" > "$CONF"
  mosquitto -c "$CONF" >/dev/null 2>&1 &
  MOSQ_PID=$!
  echo "==> Started native mosquitto (pid $MOSQ_PID) on 127.0.0.1:$PORT"
elif command -v podman >/dev/null 2>&1 || command -v docker >/dev/null 2>&1; then
  if command -v podman >/dev/null 2>&1; then ENGINE=podman; else ENGINE=docker; fi
  printf 'listener 1883 0.0.0.0\nallow_anonymous true\n' > "$CONF"
  "$ENGINE" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  # :Z relabels the conf for SELinux hosts; harmless elsewhere.
  "$ENGINE" run --rm -d --name "$CONTAINER_NAME" \
    -p "127.0.0.1:$PORT:1883" \
    -v "$CONF:/mosquitto/config/mosquitto.conf:Z" \
    "$IMAGE" >/dev/null
  echo "==> Started $ENGINE eclipse-mosquitto container on 127.0.0.1:$PORT"
else
  echo "error: need mosquitto, podman, or docker to run the integration suite" >&2
  exit 1
fi

wait_for_port
CASATRON_TEST_MQTT_PORT="$PORT" "$PYTEST" "$REPO_ROOT/orchestrator/tests" -v -m integration
