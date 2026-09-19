# Install rules for the thermostat <-> whole-house-fan MQTT automation.
#
# Installs as a systemd *user* service under the invoking user's home -- no
# sudo and no packaging variables. `make install` also creates a Python venv
# and installs the service's dependencies into it; the unit runs that venv's
# interpreter.

# Fixed user-space locations.
INSTALL_DIR   = $(HOME)/.local/share/thermostat-automations
CONFIG_DIR    = $(HOME)/.config/thermostat-automations
UNIT_DIR      = $(HOME)/.config/systemd/user
VENV          = $(INSTALL_DIR)/venv
UNIT_NAME     = thermostat-automations.service
SYSTEMCTL     = systemctl --user
PYTHON       ?= python3

.PHONY: all install venv config unit enable disable start stop restart status logs uninstall clean test

all:
	@echo "make install   - install the service and its venv"
	@echo "make enable    - install, then enable + start the service"
	@echo "make status    - show service status"

install: venv config unit
	@echo
	@echo "Done. Next:"
	@echo "  1. Edit $(CONFIG_DIR)/config.json"
	@echo "  2. make enable"

# Create the venv and install the service's dependencies into it.
venv: requirements.txt
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/pip install --upgrade pip
	$(VENV)/bin/pip install -r requirements.txt
	install -d $(INSTALL_DIR)
	install -m 755 automation.py $(INSTALL_DIR)/

# Seed the config on first install; never overwrite an existing one.
config: config.example.json
	install -d $(CONFIG_DIR)
	@if [ -f $(CONFIG_DIR)/config.json ]; then \
		echo "Keeping existing $(CONFIG_DIR)/config.json"; \
	else \
		install -m 600 config.example.json $(CONFIG_DIR)/config.json; \
		echo "Wrote default config to $(CONFIG_DIR)/config.json (edit it)"; \
	fi

unit: systemd/$(UNIT_NAME)
	install -d $(UNIT_DIR)
	install -m 644 systemd/$(UNIT_NAME) $(UNIT_DIR)/$(UNIT_NAME)
	$(SYSTEMCTL) daemon-reload

enable: install
	$(SYSTEMCTL) enable --now $(UNIT_NAME)

disable:
	-$(SYSTEMCTL) disable --now $(UNIT_NAME)

start:
	$(SYSTEMCTL) start $(UNIT_NAME)

stop:
	$(SYSTEMCTL) stop $(UNIT_NAME)

restart:
	$(SYSTEMCTL) restart $(UNIT_NAME)

status:
	$(SYSTEMCTL) status $(UNIT_NAME)

logs:
	journalctl --user -u $(UNIT_NAME) -f

uninstall: disable
	rm -f $(UNIT_DIR)/$(UNIT_NAME)
	rm -rf $(INSTALL_DIR)
	$(SYSTEMCTL) daemon-reload
	@echo "Removed the service. Config kept at $(CONFIG_DIR)/config.json"

test:
	$(PYTHON) -m unittest discover -s tests -v

clean:
	rm -rf __pycache__ tests/__pycache__
