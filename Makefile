PY ?= python3
VENV ?= orchestrator/.venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
PI_HOST ?= pi@raspberrypi.local
MOSQ_PORT ?= 18830

.PHONY: venv test integration run-local fake-casita deploy flash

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

deploy:
	./deploy/deploy.sh $(PI_HOST)

flash:
	cd firmware/casita-1 && esphome run casita-1.yaml
