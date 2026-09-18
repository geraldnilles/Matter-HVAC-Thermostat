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

# or install as a systemd service
sudo make install
sudo systemctl daemon-reload
sudo systemctl enable --now thermostat-automations.service
```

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

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Broker-free `unittest` suite (requires an interpreter with `paho-mqtt`
installed, e.g. the project venv).
