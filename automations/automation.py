#!/usr/bin/env python3
"""
Thermostat <-> Whole-House-Fan interlock automation (MQTT only).

Two independently-addressed MQTT devices are interlocked so the HVAC compressor
and the whole-house fan are never energised at the same time:

  Rule 1: when the whole-house fan turns ON   -> set the thermostat to OFF.
  Rule 2: when the thermostat moves to cool/heat/auto -> turn the fan OFF.

All communication is over MQTT, so this service may run on a different host
than the thermostat daemons.

Thermostat -- a matterbridge-mqtt device (see the repo's ``src/mqtt.py``):
    state topic (in) : <topic>/<device_id>/state/root
                       payload {"Thermostat": {"systemMode": 0|1|3|4}}
    write topic (out): <topic>/<device_id>/write/root
                       payload {"Thermostat": {"systemMode": 0}}
    (SystemModeEnum: off=0, auto=1, cool=3, heat=4.)

Whole-house fan -- a Tasmota device (Sonoff S31, friendly name "Whole House
Fan").  Its topic layout is fixed by Tasmota (``%prefix%/%topic%/`` with
``%topic%`` = ``tasmota_581838``) and is hard-coded here; it is not secret and
does not belong in the credentials file:

    state   : stat/tasmota_581838/POWER   -> "ON" / "OFF"
    result  : stat/tasmota_581838/RESULT  -> {"POWER": "ON"}
    command : cmnd/tasmota_581838/POWER   <- "ON" / "OFF"
"""

import argparse
import json
import signal
import sys
import time
from pathlib import Path

import paho.mqtt.client as mqtt

# --------------------------------------------------------------------------
# Matter SystemModeEnum values (matterbridge-mqtt).
# --------------------------------------------------------------------------
SYSTEM_MODE_OFF = 0
SYSTEM_MODE_AUTO = 1
SYSTEM_MODE_COOL = 3
SYSTEM_MODE_HEAT = 4

# A mode is "running" when it is anything other than Off.
RUNNING_SYSTEM_MODES = frozenset({SYSTEM_MODE_AUTO, SYSTEM_MODE_COOL, SYSTEM_MODE_HEAT})

# --------------------------------------------------------------------------
# Whole-house-fan (Tasmota) topic layout -- hard-coded on purpose.
#
# The device advertises its id in ``tasmota/discovery/<mac>/config`` as
# ``"t"`` = ``tasmota_581838`` and uses the default ``ft`` format
# ``%prefix%/%topic%/``, so its topics are fully determined and stable.
# --------------------------------------------------------------------------
TASMOTA_DEVICE_ID = "tasmota_581838"
FAN_STATE_TOPIC = f"stat/{TASMOTA_DEVICE_ID}/POWER"
FAN_RESULT_TOPIC = f"stat/{TASMOTA_DEVICE_ID}/RESULT"
FAN_COMMAND_TOPIC = f"cmnd/{TASMOTA_DEVICE_ID}/POWER"
FAN_PAYLOAD_ON = "ON"
FAN_PAYLOAD_OFF = "OFF"

# Publish/Subscribe QoS for commands (at-least-once; commands are idempotent).
COMMAND_QOS = 1
SUBSCRIBE_QOS = 1

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


# --------------------------------------------------------------------------
# Pure helpers (unit-testable, no MQTT / no I/O).
# --------------------------------------------------------------------------
def parse_onoff(payload: str, on_value: str = FAN_PAYLOAD_ON, off_value: str = FAN_PAYLOAD_OFF):
    """
    Normalise a device state payload to True/False/None.

    Handles bare ``ON``/``OFF`` strings, common variants
    (``true``/``1``/``HIGH``), and JSON objects such as Tasmota's
    ``{"POWER": "ON"}`` (published on the ``RESULT`` topic).  Returns None when
    the payload is unrecognised.
    """
    text = (payload or "").strip()
    if not text:
        return None

    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        obj = None
    if isinstance(obj, dict):
        for key in ("POWER", "power", "POWER1", "state", "STATE", "onOff", "onoff", "value", "val"):
            if key in obj:
                return parse_onoff(str(obj[key]), on_value, off_value)
        return None

    upper = text.upper()
    if upper == str(on_value).upper() or upper in ("ON", "TRUE", "1", "HIGH"):
        return True
    if upper == str(off_value).upper() or upper in ("OFF", "FALSE", "0", "LOW"):
        return False
    return None


def parse_system_mode(payload: str):
    """
    Extract the integer ``systemMode`` from a thermostat state payload.

    Looks for the ``systemMode`` attribute inside any cluster object, matching
    matterbridge-mqtt's ``{"Thermostat": {"systemMode": N}}`` shape.  Returns
    None when no system mode is present.
    """
    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    for attrs in obj.values():
        if isinstance(attrs, dict) and "systemMode" in attrs:
            try:
                return int(attrs["systemMode"])
            except (TypeError, ValueError):
                return None
    return None


def thermostat_off_payload() -> str:
    """Serialise the matterbridge-mqtt write payload that sets mode to OFF."""
    return json.dumps({"Thermostat": {"systemMode": SYSTEM_MODE_OFF}})


# --------------------------------------------------------------------------
# Interlock state machine.
# --------------------------------------------------------------------------
class InterlockEngine:
    """
    Event-driven rules over the two device states.

    The engine is deliberately pure: it performs no I/O and simply invokes the
    supplied ``thermostat_off`` / ``fan_off`` callbacks when a rule fires.  The
    first observed value of each signal establishes a baseline and does *not*
    trigger action (unless ``act_on_startup`` is set), so retained messages
    arriving right after subscribe cannot cause spurious commands.
    """

    def __init__(self, thermostat_off, fan_off, act_on_startup: bool = False):
        self._thermostat_off = thermostat_off
        self._fan_off = fan_off
        self._act_on_startup = act_on_startup
        self._fan_on = None       # True/False once seen, else None
        self._mode = None         # integer system mode once seen, else None

    def observe_fan(self, is_on: bool) -> bool:
        """
        Record a fan state reading; apply Rule 1.

        Returns True when the thermostat-off command was issued.
        """
        previous = self._fan_on
        self._fan_on = is_on
        if previous is None and not self._act_on_startup:
            return False
        if is_on and previous is not True:
            self._thermostat_off()
            return True
        return False

    def observe_thermostat(self, mode: int) -> bool:
        """
        Record a thermostat mode reading; apply Rule 2.

        Returns True when the fan-off command was issued.
        """
        previous = self._mode
        self._mode = mode
        if previous is None and not self._act_on_startup:
            return False
        if mode in RUNNING_SYSTEM_MODES and mode != previous:
            if self._fan_on is not False:
                self._fan_off()
                return True
        return False


# --------------------------------------------------------------------------
# MQTT service.
# --------------------------------------------------------------------------
class MqttAutomation:
    """Subscribes to both devices over MQTT and enforces the interlock."""

    def __init__(self, config: dict):
        self.config = config
        mqtt_cfg = config.get("mqtt", {})
        self.broker = mqtt_cfg.get("broker", "localhost")
        try:
            self.port = int(mqtt_cfg.get("port", 1883))
        except (TypeError, ValueError):
            self.port = 1883
        self.username = mqtt_cfg.get("username", "")
        self.password = mqtt_cfg.get("password", "")
        self.client_id = mqtt_cfg.get("client_id", "thermostat-automations")
        self.keepalive = int(mqtt_cfg.get("keepalive", 60))
        self.tls = bool(mqtt_cfg.get("tls", False))

        thermostat_cfg = config.get("thermostat", {})
        topic = thermostat_cfg.get("topic", "matterbridge")
        device_id = thermostat_cfg.get("device_id", "thermostat")
        base = f"{topic}/{device_id}"
        self._thermostat_state_topic = f"{base}/state/root"
        self._thermostat_write_topic = f"{base}/write/root"

        self._act_on_startup = bool(config.get("act_on_startup", False))
        self._reconnect_delay = int(config.get("reconnect_delay", 5))

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.client_id)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        if self.username:
            self.client.username_pw_set(self.username, self.password)
        if self.tls:
            self.client.tls_set()

        self.engine = InterlockEngine(
            thermostat_off=self._command_thermostat_off,
            fan_off=self._command_fan_off,
            act_on_startup=self._act_on_startup,
        )
        self.running = True

        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)

    # ---------------- lifecycle ---------------- #

    def _signal_handler(self, signum, frame):
        print(f"\nReceived signal {signum}, shutting down...")
        self.running = False
        try:
            self.client.disconnect()
        finally:
            sys.exit(0)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            print(f"Failed to connect to MQTT broker, reason code: {reason_code}")
            return
        print(f"Connected to MQTT broker at {self.broker}:{self.port}")

        for topic in (self._thermostat_state_topic, FAN_STATE_TOPIC, FAN_RESULT_TOPIC):
            client.subscribe(topic, qos=SUBSCRIBE_QOS)
            print(f"Subscribed to {topic}")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        if self.running:
            print(f"Disconnected from MQTT broker (reason code: {reason_code})")

    # ---------------- inbound messages ---------------- #

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        payload = msg.payload.decode("utf-8", "replace")

        if topic == self._thermostat_state_topic:
            self._handle_thermostat_state(payload)
        elif topic in (FAN_STATE_TOPIC, FAN_RESULT_TOPIC):
            self._handle_fan_state(payload)

    def _handle_thermostat_state(self, payload):
        mode = parse_system_mode(payload)
        if mode is None:
            return
        if self.engine.observe_thermostat(mode):
            print(f"Thermostat moved to running mode {mode}; commanded fan OFF")

    def _handle_fan_state(self, payload):
        is_on = parse_onoff(payload)
        if is_on is None:
            # Tasmota RESULT messages carry non-power JSON (e.g. timers); ignore.
            return
        if self.engine.observe_fan(is_on):
            print(f"Fan turned {'ON' if is_on else 'OFF'}; commanded thermostat OFF")

    # ---------------- outbound commands ---------------- #

    def _command_thermostat_off(self):
        payload = thermostat_off_payload()
        self.client.publish(self._thermostat_write_topic, payload, qos=COMMAND_QOS, retain=False)
        print(f"-> thermostat OFF: {self._thermostat_write_topic} = {payload}")

    def _command_fan_off(self):
        self.client.publish(FAN_COMMAND_TOPIC, FAN_PAYLOAD_OFF, qos=COMMAND_QOS, retain=False)
        print(f"-> fan OFF: {FAN_COMMAND_TOPIC} = {FAN_PAYLOAD_OFF}")

    # ---------------- main loop ---------------- #

    def run(self):
        print(f"Connecting to MQTT broker at {self.broker}:{self.port}...")
        while self.running:
            try:
                self.client.connect(self.broker, self.port, self.keepalive)
                self.client.loop_forever(retry_first_connection=False)
            except Exception as exc:  # noqa: BLE001 - keep the daemon alive
                print(f"MQTT error: {exc}", file=sys.stderr)
            if not self.running:
                break
            time.sleep(self._reconnect_delay)


# --------------------------------------------------------------------------
# Entry point.
# --------------------------------------------------------------------------
def load_config(path: Path) -> dict:
    """Load and validate the JSON configuration file."""
    with open(path, "r", encoding="utf-8") as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        raise ValueError(f"Configuration root must be a JSON object: {path}")
    mqtt_cfg = config.get("mqtt")
    if not isinstance(mqtt_cfg, dict) or not mqtt_cfg.get("broker"):
        raise ValueError(f"Configuration requires an 'mqtt.broker': {path}")
    return config


def main(argv=None):
    parser = argparse.ArgumentParser(description="Thermostat / whole-house-fan MQTT interlock")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"path to the JSON config file (default: {DEFAULT_CONFIG_PATH})",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(Path(args.config))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    service = MqttAutomation(config)
    try:
        service.run()
    except KeyboardInterrupt:
        print("\nShutting down...")
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
