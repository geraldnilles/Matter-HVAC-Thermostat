# AGENTS.md — automations/

MQTT-only automation services. **This folder is its own independent project** —
it does not import, depend on, or get installed by the surrounding
`Matter-HVAC-Thermostat` repository. It has its own `Makefile`, `.gitignore`,
`README.md`, and install paths. It talks to every device exclusively over MQTT,
so it may run on a completely different host; there is no IPC-file or GPIO
access here.

## What this folder is

Standalone Python services that watch MQTT devices and act on state changes.
They use `paho-mqtt` only; the thermostat daemons in `../src/` are *not*
imported.

## thermostat <-> whole-house-fan interlock (`automation.py`)

Enforces two rules between two otherwise independent MQTT devices:

1. **Fan ON → thermostat OFF.** When the whole-house fan reports ON, publish a
   Thermostat `systemMode = 0` (Off) write.
2. **Thermostat running → fan OFF.** When the thermostat moves to `cool` (3),
   `heat` (4) or `auto` (1), publish the fan's OFF command.

### Device interfaces

| Device | Protocol | State (in) | Command (out) |
|---|---|---|---|
| Thermostat | matterbridge-mqtt | `<topic>/<device_id>/state/root` → `{"Thermostat": {"systemMode": 0\|1\|3\|4}}` | `<topic>/<device_id>/write/root` ← `{"Thermostat": {"systemMode": 0}}` |
| Whole-house fan | Tasmota | `stat/tasmota_581838/POWER` → `ON`/`OFF` (also `stat/tasmota_581838/RESULT` → `{"POWER":"ON"}`) | `cmnd/tasmota_581838/POWER` ← `OFF` |

The thermostat topics mirror `../src/mqtt.py` (`SystemModeEnum`: off=0, auto=1,
cool=3, heat=4) and are configurable via the `thermostat` config section.
Commands are published **non-retained** at QoS 1.

### Whole-house fan (hard-coded Tasmota topics)

The fan is a **Sonoff S31** flashed with Tasmota, friendly name **"Whole House
Fan"**, whose MQTT id is **`tasmota_581838`**. Its topic layout is fixed by
Tasmota's default `FullTopic` = `%prefix%/%topic%/` (the device advertises
`"t": "tasmota_581838"` in `tasmota/discovery/48E729581838/config`), so the
topics are constants at the top of `automation.py`:

    TASMOTA_DEVICE_ID   = "tasmota_581838"
    FAN_STATE_TOPIC     = "stat/tasmota_581838/POWER"
    FAN_RESULT_TOPIC    = "stat/tasmota_581838/RESULT"
    FAN_COMMAND_TOPIC   = "cmnd/tasmota_581838/POWER"

These are deliberately **not** in the config file: they are public, device
specifics, not credentials. If the fan is ever reflashed/renamed (new
`tasmota_*` topic) or moved to a broker, update these constants here. (This
device uses Tasmota's *native* discovery, `tasmota/discovery/#` — **not** Home
Assistant MQTT discovery.)

Fan state payloads are normalised by `parse_onoff()`: bare `ON`/`OFF`,
`true`/`false`/`1`/`0`, or JSON such as `{"POWER": "ON"}`. Non-power `RESULT`
messages (e.g. timers) parse to `None` and are ignored.

### State-machine semantics

`InterlockEngine` is pure (callbacks in, no I/O) and therefore fully unit-tested.
The **first** reading of each signal establishes a baseline and triggers nothing
(this prevents retained messages arriving right after subscribe from firing
spurious commands). Set `act_on_startup: true` to act on the initial retained
states instead. Rule 2 only fires on a *transition* into a running mode and is
suppressed when the fan is already known OFF.

## Configuration

`config.json` holds broker credentials and is **git-ignored** (contains a real
password). Start from the checked-in template:

    cp config.example.json config.json   # then edit

`automation.py` defaults to the `config.json` sitting next to it; override with
`--config <path>`.

Keys: `mqtt` (`broker`, `port`, `username`, `password`, optional `client_id`,
`keepalive`, `tls`), `thermostat` (`topic`, `device_id`), `act_on_startup`,
`reconnect_delay`. There is intentionally **no** fan section — its topics are
hard-coded (see above).

## Running & testing

    venv/bin/python automations/automation.py --config automations/config.json
    venv/bin/python -m unittest discover -s automations/tests -v

The test suite is `unittest`-only and broker-free. It imports the module
top-level, so run it with an interpreter that has `paho-mqtt` installed (the
project `venv`), not the bare system `python3`.

## Install

`make install` (from this folder, **no sudo**) installs a **systemd *user*
service** under the invoking user's home, with a self-contained venv:

1. `python3 -m venv ~/.local/share/thermostat-automations/venv` +
   `pip install -r requirements.txt` (only `paho-mqtt`) into it.
2. `automation.py` copied to `~/.local/share/thermostat-automations/`.
3. Config seeded at `~/.config/thermostat-automations/config.json`
   (mode 600, only if absent) from `config.example.json`.
4. `systemd/thermostat-automations.service` installed verbatim to
   `~/.config/systemd/user/`, followed by `systemctl --user daemon-reload`.

The unit is **not** templated. It uses systemd's `%h` (home) specifier and runs
the venv interpreter:
`ExecStart=%h/.local/share/thermostat-automations/venv/bin/python
%h/.../automation.py --config %h/.config/thermostat-automations/config.json`.
It ends with `WantedBy=default.target` and is managed with `systemctl --user`.

There are deliberately **no** packaging variables (`DESTDIR`/`PREFIX`/etc.) --
this is a personal user-level install, not a distro package. Helper targets:
`install`, `venv`, `config`, `unit`, `enable`, `disable`, `start`, `stop`,
`restart`, `status`, `logs`, `uninstall`. Re-running `install` is idempotent and
never clobbers an existing config.
