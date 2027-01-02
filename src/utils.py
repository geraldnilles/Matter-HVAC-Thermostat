"""
Shared utilities for thermostat daemons.

Provides atomic file operations and IPC path constants.
All writes to shared state files must be atomic to prevent race conditions.
"""

import os
import math
import json
import time
from pathlib import Path

# IPC directory (tmpfs)
IPC_DIR = Path("/run/thermostat")

# File paths for IPC
CURRENT_TEMP_FILE = IPC_DIR / "current_temp"
MIN_TEMP_FILE = IPC_DIR / "min_temp"
MAX_TEMP_FILE = IPC_DIR / "max_temp"
OUTDOOR_TEMP_FILE = IPC_DIR / "outdoor_temp"
HISTORY_FILE = IPC_DIR / "history.json"
SYSTEM_MODE_FILE = IPC_DIR / "system_mode"
FAN_MODE_FILE = IPC_DIR / "fan_mode"
SET_TEMP_COOL_FILE = IPC_DIR / "set_temp_cool"
SET_TEMP_HEAT_FILE = IPC_DIR / "set_temp_heat"
# The "normal" (scheduled) pair a manual adjustment snaps back to.
SET_TEMP_COOL_NORMAL_FILE = IPC_DIR / "set_temp_cool_normal"
SET_TEMP_HEAT_NORMAL_FILE = IPC_DIR / "set_temp_heat_normal"
# Epoch seconds at which a manual setpoint override expires (absent when none).
SETPOINT_OVERRIDE_FILE = IPC_DIR / "setpoint_override_until"
HVAC_ACTION_FILE = IPC_DIR / "hvac_action"

# Seconds a manual setpoint change is held before reverting to the normal pair.
SETPOINT_OVERRIDE_DURATION = 3600


def round_degree(value: float) -> float:
    """
    Round a temperature to the nearest whole degree °F, ensuring clean setpoints.

    Prevents fractional artifacts (e.g. 73.125) from appearing in IPC files
    via the control daemon's setpoint-gap enforcement, MQTT, or WebUI writes.

    Uses half-up rounding (math.floor with +0.5) rather than Python's
    banker's round(), so e.g. 73.4 -> 73.0, 73.5 -> 74.0.
    """
    return math.floor(value + 0.5)


def get_outdoor_sensor(config: dict) -> str | None:
    """
    Return the normalized MAC address of the configured outdoor sensor.

    The outdoor sensor is an *informational* add-on: it is temperature data
    collected from a single sensor mounted outside the house and is never
    averaged with (or allowed to influence) the room sensors. It is therefore
    configured as its own top-level ``outdoor_sensor`` key in ``defaults.json``
    rather than inside the ``sensors`` allowlist.

    Args:
        config: Parsed ``defaults.json`` mapping.

    Returns:
        The sensor MAC address upper-cased (matching BLE ``device.address``
        normalization), or ``None`` when unset/blank/invalid.
    """
    mac = config.get("outdoor_sensor")
    if not isinstance(mac, str):
        return None
    mac = mac.strip().upper()
    return mac or None


def partition_sensors(config: dict) -> tuple[dict, str | None]:
    """
    Split ``defaults.json`` sensor config into room sensors and the outdoor one.

    Room sensors (the ``sensors`` allowlist) are aggregated into the min/max/avg
    used for HVAC control. The optional ``outdoor_sensor`` is informational and
    must be kept out of that aggregation, so this helper returns it separately
    and removes it from the room map if the same MAC appears in both.

    Args:
        config: Parsed ``defaults.json`` mapping.

    Returns:
        ``(room_sensors, outdoor_mac)`` where ``room_sensors`` maps an
        upper-cased MAC to its display name and ``outdoor_mac`` is the
        upper-cased outdoor MAC (or ``None`` when not configured).
    """
    room_sensors = {
        str(mac).upper(): name
        for mac, name in (config.get("sensors", {}) or {}).items()
    }
    outdoor_mac = get_outdoor_sensor(config)
    if outdoor_mac:
        room_sensors.pop(outdoor_mac, None)
    return room_sensors, outdoor_mac


# --------------------------------------------------------------------------- #
# ntfy.sh staleness notifications
# --------------------------------------------------------------------------- #
# A Govee H5075 sensor that has not advertised for several minutes has almost
# certainly run out of battery. The sensor daemon watches each configured
# sensor's last advertisement and pushes an alert to the user's phone via
# ntfy.sh (https://ntfy.sh, or any self-hosted ntfy server).
#
# The ``notify`` block in ``defaults.json`` is optional: an absent block or an
# empty ``ntfy_topic`` disables notifications entirely.
# --------------------------------------------------------------------------- #

# Defaults used when the ``notify`` block omits a key.
NTFY_DEFAULT_SERVER = "https://ntfy.sh"
NOTIFY_STALE_AFTER_DEFAULT = 300.0  # 5 minutes of silence before alerting
NOTIFY_RENOTIFY_AFTER_DEFAULT = 6 * 3600.0  # reminder while still silent


def _positive_float(value, default: float) -> float:
    """Return ``value`` as a positive float, or ``default`` when unusable."""
    if isinstance(value, bool):  # bool is an int subclass; never a duration
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number <= 0:
        return default
    return number


def get_notify_config(config: dict) -> dict:
    """
    Normalize the ``notify`` block of ``defaults.json`` into a settings dict.

    Args:
        config: Parsed ``defaults.json`` mapping.

    Returns:
        A dict with:
          ``enabled``        - True when a non-empty ``ntfy_topic`` is set
          ``topic``          - the ntfy topic to publish to ("" when disabled)
          ``server``         - base URL of the ntfy server (no trailing slash)
          ``stale_after``    - seconds of silence before the first alert
          ``renotify_after`` - seconds between reminders while still silent
    """
    raw = config.get("notify")
    if not isinstance(raw, dict):
        raw = {}

    topic = raw.get("ntfy_topic")
    topic = topic.strip() if isinstance(topic, str) else ""

    server = raw.get("ntfy_server")
    server = server.strip() if isinstance(server, str) else ""
    server = (server or NTFY_DEFAULT_SERVER).rstrip("/")

    return {
        "enabled": bool(topic),
        "topic": topic,
        "server": server,
        "stale_after": _positive_float(
            raw.get("stale_after_seconds"), NOTIFY_STALE_AFTER_DEFAULT
        ),
        "renotify_after": _positive_float(
            raw.get("renotify_seconds"), NOTIFY_RENOTIFY_AFTER_DEFAULT
        ),
    }


def atomic_write(filepath: Path, content: str) -> None:
    """
    Atomically write content to a file.
    
    Creates a unique temporary file using PID, writes content, fsyncs to disk,
    then atomically renames to target. This ensures readers never see
    partial writes, even with concurrent writers (e.g., MQTT and WebUI).
    
    Per AGENTS.md (IPC section): writers must create a unique temp file, flush to disk,
    and atomically rename to prevent race conditions.
    
    Args:
        filepath: Target file path (Path object)
        content: String content to write (caller must include newlines if needed)
    """
    # Ensure parent directory exists
    filepath.parent.mkdir(parents=True, exist_ok=True)
    
    # Create unique temp file with PID to avoid collisions between concurrent writers
    temp_path = Path(f"{filepath}.tmp.{os.getpid()}")
    
    try:
        # Write to temp file
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(content)
            # Ensure data is flushed to disk before rename
            f.flush()
            os.fsync(f.fileno())
        
        # Atomic rename: this is the commit point
        os.replace(temp_path, filepath)
        
    except Exception:
        # Clean up temp file on failure, but don't mask the original exception
        if temp_path.exists():
            temp_path.unlink()
        raise


def read_file(filepath: Path, default=None) -> str | None:
    """
    Read content from a file.
    
    Args:
        filepath: File to read
        default: Value to return if file doesn't exist or error occurs
        
    Returns:
        File content as string (newlines stripped), or default value
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (FileNotFoundError, IOError):
        return default


def write_scalar(filepath: Path, value: float | str) -> None:
    """
    Write a scalar value to IPC file with proper formatting.
    
    Per AGENTS.md (IPC format rules): content must be UTF-8 plain text followed immediately 
    by a single newline character.
    
    Args:
        filepath: Target file path
        value: Value to write (float or string)
    """
    content = f"{value}\n"
    atomic_write(filepath, content)


def read_float(filepath: Path, default: float | None = None) -> float | None:
    """
    Read a float value from IPC file.
    
    Args:
        filepath: File to read
        default: Default value if file missing or invalid
        
    Returns:
        Float value or default
    """
    content = read_file(filepath)
    if content is None:
        return default
    try:
        return float(content)
    except ValueError:
        return default


def read_json(filepath: Path, default=None):
    """
    Read and parse JSON file.
    
    Args:
        filepath: File to read
        default: Default value if file missing or invalid
        
    Returns:
        Parsed JSON or default
    """
    if default is None:
        default = []
    content = read_file(filepath)
    if content is None:
        return default
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return default


def write_json(filepath: Path, data) -> None:
    """
    Write data as JSON atomically.
    
    Args:
        filepath: Target file path
        data: Data to serialize as JSON
    """
    # Use compact separators for efficiency
    content = json.dumps(data, separators=(',', ':'))
    atomic_write(filepath, content)


# --------------------------------------------------------------------------- #
# Manual setpoint override helpers
# --------------------------------------------------------------------------- #
# Rationale: the systemd schedule timers define the "normal" setpoints. A
# manual adjustment (WebUI / MQTT) is temporary: it lasts for
# SETPOINT_OVERRIDE_DURATION seconds and then snaps back to the normal pair.
# The deadline lives in its own IPC file so it survives daemon restarts and
# concurrent writers (WebUI, MQTT) can each refresh it atomically.
# --------------------------------------------------------------------------- #


def mark_setpoint_override(now: float | None = None) -> float:
    """
    Record a manual setpoint adjustment and (re)start the override timer.

    Every call replaces the deadline with ``now + SETPOINT_OVERRIDE_DURATION``,
    so repeated manual adjustments keep pushing the snap-back out.

    Args:
        now: Override for the current time (tests); defaults to ``time.time()``.

    Returns:
        The new deadline (epoch seconds).
    """
    if now is None:
        now = time.time()
    deadline = now + SETPOINT_OVERRIDE_DURATION
    write_scalar(SETPOINT_OVERRIDE_FILE, deadline)
    return deadline


def read_setpoint_override_deadline() -> float | None:
    """
    Read the override deadline (epoch seconds).

    Returns:
        The deadline, or ``None`` when no manual override is active.
    """
    return read_float(SETPOINT_OVERRIDE_FILE)


def clear_setpoint_override() -> None:
    """Remove the override deadline file (no-op when already absent)."""
    try:
        SETPOINT_OVERRIDE_FILE.unlink()
    except FileNotFoundError:
        pass
