PY ?= python3
VENV ?= orchestrator/.venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
PI_HOST ?= pi@raspberrypi.local
DEVICE ?= casita-1      # which firmware/<device>/ to flash
MOSQ_PORT ?= 18830

.PHONY: venv test integration run-local fake-casita fake-z2m deploy flash firmware-test

venv:
	$(PY) -m venv $(VENV)
	$(PIP) install -e "orchestrator[dev]"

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
# e.g. make flash DEVICE=casita-2 PORT=/dev/ttyACM0
PORT ?= /dev/ttyACM0
flash:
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
