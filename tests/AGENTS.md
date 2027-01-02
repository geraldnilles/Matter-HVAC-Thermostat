# AGENTS.md — tests/

Test suite for the Matter-HVAC-Thermostat project. Tests run **without hardware
or GPIOs**; sensor readings and the wall clock are spoofed/faked.

## Conventions

- **Framework:** Python standard-library `unittest` only — no third-party test
  runners or plugins. Keeps the suite dependency-free and runnable in isolation.
- **Isolation:** IPC state is written to a temporary directory created per test
  (never `/run/thermostat`). See `tests/ipc_env.py`.
- **Module under test:** `src/control.py` imports `utils` as a *top-level*
  module and snapshots the IPC file `Path` constants at import time from
  `utils.IPC_DIR`. Tests must patch `utils.IPC_DIR` **before** importing
  `control` (see `tests/ipc_env.py:load_control()`), then reload `control` so
  its file constants point into the temp dir.
- **Spoofed clock:** `control.py` reads time via `time.time()` and sleeps via
  `time.sleep()` at module level (`control.time`). Tests monkeypatch
  `control.time.time` to a controllable clock and `control.time.sleep` to a
  no-op, then construct the daemon with `object.__new__` (bypasses real signal
  handlers and real clock reads) and set `start_time` / `last_state_change`
  / `current_action` explicitly.

## Running

From the repository root:

    python3 -m unittest discover -s tests -v

or via the project venv:

    venv/bin/python -m unittest discover -s tests -v

## Layout

| File | Purpose |
|---|---|
| `ipc_env.py` | Shared fixture: temp IPC dir, patched `utils.IPC_DIR`, control module (re)loading, file write helpers; **not** a test module |
| `test_control.py` | State-machine coverage for `src/control.py` |
| `test_demo.py` | Canned-data simulator (`src/demo.py`): ambient model, hysteresis/dwell/action selection, history seeding, and `web.py` CLI flag parsing |
| `test_schedule.py` | Setpoint scheduler (`src/schedule.py`): argument parsing, whole-degree snapping, and atomic setpoint writes into a temp IPC dir |
| `test_mqtt.py` | MQTT bridge (`src/mqtt.py`): matterbridge-mqtt device protocol for the **Thermostat**, **Fan** and outdoor **TemperatureSensor** devices — retained config/state/subscribe payloads, unit conversion (hundredths of °C, `SystemModeEnum`, `FanControl` fanMode auto/on ⇄ Auto/High (`OffHighAuto` sequence), and `measuredValue`/`outdoorTemperature` from `outdoor_temp` when present), controller write handling and per-device echo suppression — driven with a recording fake client, so no broker is needed |
| `test_setup.py` | Boot-time IPC seeding (`src/setup.py`): fresh-dir seeding from defaults, "existing files win" preservation contract, partial backfill, idempotent re-runs |
| `test_outdoor.py` | Informational outdoor sensor: `utils.get_outdoor_sensor` / `utils.partition_sensors` config parsing (outdoor MAC excluded from the room allowlist), `demo.py` outdoor scalar + history field, and `web.read_state`'s `outdoor_temp` / `outdoor_configured`. `src/sensor.py` is not imported (it needs `bleak`); its outdoor logic is built on the tested `utils` helpers |
| `test_notify.py` | Battery-dead ntfy notifications: `utils.get_notify_config` parsing, the `notify.SensorStalenessMonitor` alert/reminder/recovery state machine, `NtfyNotifier`'s JSON publish request and failure-tolerant POST (`urllib` stubbed), and the `sensor.py` loop hook `_check_sensor_staleness` (a stub `bleak` module is injected so the daemon can be imported) |
| `test_setpoint_override.py` | Manual setpoint override snap-back (60 min): `utils` deadline helpers (`mark_setpoint_override` / `read_setpoint_override_deadline` / `clear_setpoint_override`), `control` revert on expiry, schedule interplay (schedule clears a stale deadline), WebUI `/api/setpoint(s)` + `/api/state`, MQTT setpoint write vs. mode/fan write, and the demo simulator mirror |
