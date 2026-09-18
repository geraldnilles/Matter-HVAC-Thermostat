# Standalone install rules for the thermostat <-> whole-house-fan MQTT
# automation. This project is independent of the parent repository; it has its
# own Prefix/DESTDIR and does not touch any thermostat paths.
#
# Standard packaging variables: DESTDIR, PREFIX, SYSCONFDIR, UNITDIR, PYTHON.

PREFIX ?= /usr
SYSCONFDIR ?= /etc
UNITDIR ?= /etc/systemd/system
PYTHON ?= /usr/bin/python3
DESTDIR ?=

INSTALL_DIR = $(DESTDIR)$(PREFIX)/share/thermostat-automations
INSTALL_CONFIG_DIR = $(DESTDIR)$(SYSCONFDIR)/thermostat-automations
INSTALL_SYSTEMD_DIR = $(DESTDIR)$(UNITDIR)

SOURCES = automation.py requirements.txt config.example.json
UNIT = systemd/thermostat-automations.service

.PHONY: all install clean test

all:
	@echo "Run 'make install' to install the automation service, or 'make test'."

# Each rule creates its own destination dir so the target is safe under -j.
install: $(SOURCES) $(UNIT)
	install -d $(INSTALL_DIR)
	install -m 755 automation.py $(INSTALL_DIR)/
	install -m 644 requirements.txt $(INSTALL_DIR)/
	install -m 644 config.example.json $(INSTALL_DIR)/
	install -d $(INSTALL_CONFIG_DIR)
	@if [ -f $(INSTALL_CONFIG_DIR)/config.json ]; then \
		echo "Preserving existing $(INSTALL_CONFIG_DIR)/config.json"; \
	else \
		install -m 600 config.example.json $(INSTALL_CONFIG_DIR)/config.json; \
		echo "Installed default config to $(INSTALL_CONFIG_DIR)/config.json (EDIT IT)"; \
	fi
	install -d $(INSTALL_SYSTEMD_DIR)
	install -m 644 $(UNIT) $(INSTALL_SYSTEMD_DIR)/
	@echo "Installation complete. Edit $(INSTALL_CONFIG_DIR)/config.json before starting the service."

test:
	$(PYTHON) -m unittest discover -s tests -v

clean:
	rm -rf __pycache__ tests/__pycache__
