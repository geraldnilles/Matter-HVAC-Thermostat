# Thermostat ⇄ Whole-House-Fan MQTT Automation

A small, **self-contained** Python service (built on `paho-mqtt`) that
interlocks two MQTT devices so the HVAC compressor and the whole-house fan are
never running at the same time.

> This is an **independent project**. It does not depend on, import, or get
> installed by the `Matter-HVAC-Thermostat` repository that happens to contain
> this folder. It talks to every device only over MQTT, so it can run on a
> different host.

## Rules

1. **Fan turns ON → thermostat is set to Off.**
2. **Thermostat moves to cool/heat/auto → the fan is turned off.**

## Devices

| Device | Protocol | State (in) | Command (out) |
|---|---|---|---|
| Thermostat | matterbridge-mqtt | `matterbridge/thermostat/state/root` → `{"Thermostat":{"systemMode":0\|1\|3\|4}}` | `matterbridge/thermostat/write/root` ← `{"Thermostat":{"systemMode":0}}` |
| Whole-house fan | Tasmota (Sonoff S31, `tasmota_581838`) | `stat/tasmota_581838/POWER` → `ON`/`OFF` | `cmnd/tasmota_581838/POWER` ← `OFF` |

The fan topics are hard-coded constants in `automation.py` (public device
specifics, not secrets). Only broker credentials live in config.

## Setup

```bash
pip3 install -r requirements.txt          # paho-mqtt

cp config.example.json config.json        # then edit broker credentials
$EDITOR config.json

# run in the foreground
python3 automation.py --config config.json

# or install as a systemd *user* service (no sudo needed).
# This sets up its own venv and installs paho-mqtt into it.
make install
$EDITOR ~/.config/thermostat-automations/config.json
make enable            # enable + start
make status            # check it
make logs              # follow the journal
```

The service runs under the invoking user's systemd manager
(`systemctl --user`) and starts at login. See **Install** below for details.


## Configuration

`config.json` is **git-ignored** (it holds a real password). See
`config.example.json`. Keys:

| Key | Meaning |
|---|---|
| `mqtt.broker` / `mqtt.port` | broker host and port |
| `mqtt.username` / `mqtt.password` | broker credentials (optional) |
| `mqtt.client_id` | MQTT client id (default `thermostat-automations`) |
| `mqtt.keepalive` | keepalive seconds (default 60) |
| `mqtt.tls` | enable TLS (default false) |
| `thermostat.topic` / `thermostat.device_id` | matterbridge-mqtt base topic + device id |
| `act_on_startup` | act on retained states at startup (default false: baseline only) |
| `reconnect_delay` | seconds between reconnect attempts |

## Install (systemd user service)

`make install` (run **without sudo**) does three things:

1. Creates a Python **venv** at `~/.local/share/thermostat-automations/venv`
   and `pip install`s `requirements.txt` (`paho-mqtt`) into it.
2. Copies `automation.py` next to the venv and seeds a config
   (`~/.config/thermostat-automations/config.json`, mode 600, only if absent).
3. Installs the unit to
   `~/.config/systemd/user/thermostat-automations.service`.

Everything lives under your home directory:

| What | Where |
|---|---|
| program + venv | `~/.local/share/thermostat-automations/` |
| config (mode 600) | `~/.config/thermostat-automations/config.json` |
| unit | `~/.config/systemd/user/thermostat-automations.service` |

The unit is a plain `WantedBy=default.target` user service. It references the
venv interpreter and uses systemd's `%h` (home) specifier, so no path rewriting
happens at install time.

Commands (all use `systemctl --user`):

```bash
make install     # create venv + install files, config and unit
make enable      # install + enable --now
make status      # service status
make logs        # journalctl --user -u ... -f
make restart     # restart
make disable     # stop + disable
make uninstall   # disable + remove files/venv (config is kept)
```

Re-running `make install` is safe: an existing config is never overwritten and
the venv is reused.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Broker-free `unittest` suite (requires an interpreter with `paho-mqtt`
installed, e.g. the project venv).
