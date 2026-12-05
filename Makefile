# Personal overrides (PI_HOST, DEVICE, ...) go in local.mk, which is gitignored.
-include local.mk

PY ?= python3
VENV ?= orchestrator/.venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
PI_HOST ?= pi@raspberrypi.local
# Which firmware/<device>/ to flash; set it here, in local.mk or on the command line.
DEVICE ?=
ESPHOME_VERSION ?= 2026.8.2
MOSQ_PORT ?= 18830

.PHONY: venv firmware-venv test integration run-local fake-casita fake-z2m deploy flash firmware-test matter-test matter-run-local deploy-matter matter-pair matter-backup matter-reset

venv:
	$(PY) -m venv $(VENV)
	$(PIP) install -e "orchestrator[dev]"

# ESPHome, pinned to the version the firmware is tested with.
firmware-venv:
	$(PY) -m venv firmware/.venv
	firmware/.venv/bin/pip install "esphome==$(ESPHOME_VERSION)"

test:
	$(PYTEST) orchestrator/tests -v

# Spins up a throwaway anonymous broker (native mosquitto if installed, else
# an eclipse-mosquitto container via podman/docker), runs the integration
# suite (which launches fake_casita itself), and tears the broker down.
integration:
	@MOSQ_PORT=$(MOSQ_PORT) PYTEST=$(PYTEST) orchestrator/tests/run_integration.sh

run-local:
	$(VENV)/bin/python -m casatron --config orchestrator/config.example.yaml

fake-casita:
	$(VENV)/bin/python orchestrator/tests/fake_casita.py --username casatron --password change-me

fake-z2m:
	$(VENV)/bin/python orchestrator/tests/fake_z2m.py --username casatron --password change-me

deploy:
	./deploy/deploy.sh $(PI_HOST)

# Always pick the USB port; every casita shares one firmware and an OTA
# target chosen by mDNS name could land on the wrong board while two are up.
# e.g. make flash DEVICE=casita-1 PORT=/dev/ttyACM0
PORT ?= /dev/ttyACM0
flash:
	@test -n "$(DEVICE)" || { echo "Set DEVICE, e.g. make flash DEVICE=casita-1 (or put it in local.mk)"; exit 1; }
	cd firmware/$(DEVICE) && ../.venv/bin/esphome run $(DEVICE).yaml --device $(PORT)

# Host-side check of the Samsung AQV IR frame encoder against real remote
# captures (plain C, no toolchain beyond gcc). Run before any firmware flash.
firmware-test:
	mkdir -p firmware/tests/.build
	$(CC) -std=c11 -Wall -Wextra -Werror -o firmware/tests/.build/test_samsung_aqv_frame firmware/tests/test_samsung_aqv_frame.c
	firmware/tests/.build/test_samsung_aqv_frame
	$(CC) -std=c11 -Wall -Wextra -Werror -o firmware/tests/.build/test_samsung_aqv_decode firmware/tests/test_samsung_aqv_decode.c
	firmware/tests/.build/test_samsung_aqv_decode
	$(CC) -std=c11 -Wall -Wextra -Werror -o firmware/tests/.build/test_samsung_aqv_captures firmware/tests/test_samsung_aqv_captures.c
	firmware/tests/.build/test_samsung_aqv_captures

# Matter bridge (SmartThings). Separate from `make deploy`: restarting it makes
# every device blink offline in SmartThings.
matter-test:
	cd matter && npm test && npm run typecheck

matter-run-local:
	cd matter && CASATRON_URL=http://127.0.0.1:8080 MATTER_STORAGE_PATH=$(CURDIR)/.matter-local node src/main.ts

deploy-matter:
	./deploy/deploy-matter.sh $(PI_HOST)

# Read-only: fetches the bridge's status JSON and prints the manual code.
matter-pair:
	@out=$$(ssh $(PI_HOST) curl -sf http://127.0.0.1:8484/status.json) || { echo "Bridge unreachable (ssh or status page failed)"; exit 1; }; \
	code=$$(printf '%s' "$$out" | sed -n 's/.*"manualCode": *"\([^"]*\)".*/\1/p'); \
	if [ -n "$$code" ]; then echo "$$code"; else echo "No pairing code: already commissioned (run make matter-reset to re-pair)"; fi

# The storage holds fabric keys; backups/ is gitignored.
matter-backup:
	@umask 077; mkdir -p backups; f=backups/casatron-matter-$$(date +%F-%H%M).tar.gz; \
	if ssh $(PI_HOST) sudo tar -C /var/lib -czf - casatron-matter > "$$f.part"; then \
	mv "$$f.part" "$$f" && echo "Wrote $$f"; \
	else echo "Backup failed; partial $$f.part left behind, not a valid backup"; exit 1; fi

matter-reset:
	@read -r -p "Type RESET to erase the Matter pairing: " ans; \
	if [ "$$ans" != "RESET" ]; then echo "Aborted."; exit 1; fi; \
	ssh $(PI_HOST) 'sudo systemctl stop casatron-matter; sudo find /var/lib/casatron-matter -mindepth 1 -delete; rc=$$?; sudo systemctl start casatron-matter; exit $$rc' || { echo "Reset failed"; exit 1; }; \
	echo "Now delete the Casatron bridge in SmartThings, then pair again."
