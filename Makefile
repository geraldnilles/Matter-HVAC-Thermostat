# Supports standard packaging variables: DESTDIR, PREFIX, SYSCONFDIR, UNITDIR

# Installation directories
PREFIX ?= /usr
SYSCONFDIR ?= /etc
UNITDIR ?= /etc/systemd/system
DESTDIR ?=

# Source and destination paths
SRC_DIR = src
CONFIG_DIR = config
SYSTEMD_DIR = systemd

INSTALL_DIR = $(DESTDIR)$(PREFIX)/share/thermostat
INSTALL_TEMPLATE_DIR = $(INSTALL_DIR)/templates
INSTALL_STATIC_DIR = $(INSTALL_DIR)/static
INSTALL_CONFIG_DIR = $(DESTDIR)$(SYSCONFDIR)/thermostat
INSTALL_SYSTEMD_DIR = $(DESTDIR)$(UNITDIR)

# Python source files
PYTHON_FILES = $(SRC_DIR)/utils.py \
               $(SRC_DIR)/setup.py \
               $(SRC_DIR)/sensor.py \
               $(SRC_DIR)/control.py \
               $(SRC_DIR)/gpio.py \
               $(SRC_DIR)/mqtt.py \
               $(SRC_DIR)/web.py \
               $(SRC_DIR)/demo.py \
               $(SRC_DIR)/schedule.py \
               $(SRC_DIR)/notify.py

# Template files
TEMPLATE_FILES = $(SRC_DIR)/templates/index.html

# Static asset files (icons, manifest, service worker)
STATIC_FILES = $(SRC_DIR)/static/favicon.svg \
               $(SRC_DIR)/static/favicon.ico \
               $(SRC_DIR)/static/icon-16.png \
               $(SRC_DIR)/static/icon-32.png \
               $(SRC_DIR)/static/icon-180.png \
               $(SRC_DIR)/static/icon-192.png \
               $(SRC_DIR)/static/icon-512.png \
               $(SRC_DIR)/static/apple-touch-icon.png \
               $(SRC_DIR)/static/manifest.webmanifest \
               $(SRC_DIR)/static/sw.js

# Config files
CONFIG_FILES = $(CONFIG_DIR)/defaults.json

# Systemd service files
SYSTEMD_FILES = $(SYSTEMD_DIR)/thermostat-setup.service \
                $(SYSTEMD_DIR)/thermostat-sensor.service \
                $(SYSTEMD_DIR)/thermostat-control.service \
                $(SYSTEMD_DIR)/thermostat-gpio.service \
                $(SYSTEMD_DIR)/thermostat-mqtt.service \
                $(SYSTEMD_DIR)/thermostat-web.service \
                $(SYSTEMD_DIR)/thermostat-schedule-morning.service \
                $(SYSTEMD_DIR)/thermostat-schedule-night.service \
                $(SYSTEMD_DIR)/thermostat-schedule-morning.timer \
                $(SYSTEMD_DIR)/thermostat-schedule-night.timer

.PHONY: all install clean

all:
	@echo "Run 'make install' to install the thermostat system"

install: install-dirs install-python install-templates install-static install-config install-systemd
	@echo "Installation complete"

install-dirs:
	install -d $(INSTALL_DIR)
	install -d $(INSTALL_TEMPLATE_DIR)
	install -d $(INSTALL_STATIC_DIR)
	install -d $(INSTALL_CONFIG_DIR)
	install -d $(INSTALL_SYSTEMD_DIR)

# Each install-* rule creates its own destination directory so the
# install target is safe under parallel make (-j). GNU make does not
# guarantee prerequisite ordering, so relying on install-dirs having
# run first is a race condition.
install-python: $(PYTHON_FILES)
	install -d $(INSTALL_DIR)
	install -m 644 $(SRC_DIR)/utils.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/setup.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/sensor.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/control.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/gpio.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/mqtt.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/web.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/demo.py $(INSTALL_DIR)/
	install -m 755 $(SRC_DIR)/schedule.py $(INSTALL_DIR)/
	install -m 644 $(SRC_DIR)/notify.py $(INSTALL_DIR)/

install-templates: $(TEMPLATE_FILES)
	install -d $(INSTALL_TEMPLATE_DIR)
	install -m 644 $(SRC_DIR)/templates/index.html $(INSTALL_TEMPLATE_DIR)/

install-static: $(STATIC_FILES)
	install -d $(INSTALL_STATIC_DIR)
	install -m 644 $(SRC_DIR)/static/favicon.svg $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/favicon.ico $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/icon-16.png $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/icon-32.png $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/icon-180.png $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/icon-192.png $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/icon-512.png $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/apple-touch-icon.png $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/manifest.webmanifest $(INSTALL_STATIC_DIR)/
	install -m 644 $(SRC_DIR)/static/sw.js $(INSTALL_STATIC_DIR)/

install-config: $(CONFIG_FILES)
	install -d $(INSTALL_CONFIG_DIR)
	install -m 644 $(CONFIG_DIR)/defaults.json $(INSTALL_CONFIG_DIR)/

install-systemd: $(SYSTEMD_FILES)
	install -d $(INSTALL_SYSTEMD_DIR)
	install -m 644 $(SYSTEMD_DIR)/thermostat-setup.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-sensor.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-control.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-gpio.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-mqtt.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-web.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-schedule-morning.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-schedule-night.service $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-schedule-morning.timer $(INSTALL_SYSTEMD_DIR)/
	install -m 644 $(SYSTEMD_DIR)/thermostat-schedule-night.timer $(INSTALL_SYSTEMD_DIR)/

clean:
	@echo "Nothing to clean"
