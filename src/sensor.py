#!/usr/bin/env python3
"""
Thermostat Sensor Daemon.

Scans for BLE temperature sensors, maintains rolling averages,
and writes aggregated temperature data to IPC files.
"""

import asyncio
import json
import sys
import time
from collections import deque
from pathlib import Path

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from utils import (
    CURRENT_TEMP_FILE,
    MIN_TEMP_FILE,
    MAX_TEMP_FILE,
    OUTDOOR_TEMP_FILE,
    HISTORY_FILE,
    SET_TEMP_COOL_FILE,
    SET_TEMP_HEAT_FILE,
    HVAC_ACTION_FILE,
    read_float,
    read_file,
    write_scalar,
    write_json,
    partition_sensors,
    get_notify_config,
    IPC_DIR,
)

from notify import (
    NtfyNotifier,
    SensorStalenessMonitor,
    PRIORITY_HIGH,
    format_duration,
)

DEFAULTS_PATH = Path("/etc/thermostat/defaults.json")

# Timing constants (seconds)
SENSOR_TIMEOUT = 120  # 2 minutes - stale data threshold
ROLLING_WINDOW = 120  # 2 minutes - rolling average buffer
HISTORY_INTERVAL = 60  # 1 minute - history sampling rate
HISTORY_MAX_ENTRIES = 1440  # 24 hours at 1-minute intervals

# Govee H5075 manufacturer ID for temperature/humidity data
# 0xEC88 = 60552
GOVEE_MANUFACTURER_ID = 60552

# Scanner recovery constants (seconds)
CLOCK_JUMP_THRESHOLD = 10.0  # wall-vs-mono drift beyond this is treated as an NTP step
SCANNER_WATCHDOG_TIMEOUT = 45.0  # restart scanner if no advertisements for this long


class SensorBuffer:
    """Rolling buffer for a single sensor's temperature readings."""
    
    def __init__(self, name: str):
        self.name = name
        self.readings = deque()  # (timestamp, temp) tuples
        self.last_seen = 0
    
    def add_reading(self, timestamp: float, temp: float):
        """Add a temperature reading and prune old entries."""
        self.readings.append((timestamp, temp))
        self.last_seen = timestamp
        
        # Remove readings older than ROLLING_WINDOW
        cutoff = timestamp - ROLLING_WINDOW
        while self.readings and self.readings[0][0] < cutoff:
            self.readings.popleft()
    
    def get_average(self) -> float | None:
        """Calculate average of readings in buffer."""
        if not self.readings:
            return None
        return sum(r[1] for r in self.readings) / len(self.readings)
    
    def is_valid(self, now: float) -> bool:
        """Check if sensor data is fresh (not stale)."""
        if not self.readings:
            return False
        return (now - self.last_seen) < SENSOR_TIMEOUT
    
    def get_latest(self) -> float | None:
        """Get most recent temperature reading."""
        if not self.readings:
            return None
        return self.readings[-1][1]


class SensorDaemon:
    """Main sensor daemon managing BLE scanning and data aggregation."""
    
    def __init__(self):
        self.sensors = {}  # mac -> SensorBuffer
        self.history = deque(maxlen=HISTORY_MAX_ENTRIES)
        self.last_history_update = 0
        self.last_wall_time = time.time()
        self.last_mono_time = time.monotonic()
        self.last_adv_mono_time = time.monotonic()
        
        # Load configuration from defaults
        config = self._load_config()

        # Room allowlist (aggregated) and the optional informational outdoor
        # sensor, kept separate so the outdoor reading can never skew room
        # temperatures. ``partition_sensors`` upper-cases MACs and removes the
        # outdoor MAC from the room map if it appears in both.
        self.allowlist, self.outdoor_mac = partition_sensors(config)

        self.outdoor_buffer = None
        if self.outdoor_mac:
            self.outdoor_buffer = SensorBuffer("Outdoor")

        print(f"Loaded {len(self.allowlist)} sensors from allowlist:")
        for mac, name in self.allowlist.items():
            print(f"  {mac}: {name}")
            self.sensors[mac] = SensorBuffer(name)

        if self.outdoor_mac:
            print(f"Outdoor sensor configured: {self.outdoor_mac} (informational only)")
        else:
            print("No outdoor sensor configured.")

        # Battery-dead alerting: a sensor that stops advertising for a few
        # minutes has almost certainly run out of battery. Configured from the
        # optional ``notify`` block of defaults.json; disabled when no
        # ``ntfy_topic`` is set.
        self.notify_config = get_notify_config(config)
        self.notifier = NtfyNotifier(
            self.notify_config["server"], self.notify_config["topic"]
        )
        self.staleness_monitor = SensorStalenessMonitor(
            stale_after=self.notify_config["stale_after"],
            renotify_after=self.notify_config["renotify_after"],
            enabled=self.notify_config["enabled"],
        )
        if self.notify_config["enabled"]:
            print(
                f"Sensor staleness alerts enabled: ntfy topic "
                f"'{self.notify_config['topic']}' on "
                f"{self.notify_config['server']} "
                f"(alert after {self.notify_config['stale_after']:.0f}s silent, "
                f"remind every {self.notify_config['renotify_after']:.0f}s)"
            )
        else:
            print("Sensor staleness alerts disabled (no notify.ntfy_topic configured).")

    def _load_config(self) -> dict:
        """Load configuration from defaults.json (empty dict on failure)."""
        try:
            with open(DEFAULTS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError) as e:
            print(f"Warning: Could not load config from {DEFAULTS_PATH}: {e}")
            return {}
    
    def _decode_govee_temp(self, manufacturer_data: dict) -> float | None:
        """
        Decode temperature from Govee H5075 manufacturer data.
        
        Data format: manufacturer ID 0xEC88 (60552) with 4+ bytes.
        Bytes 1-3 contain temp_c * 10000 + humidity * 100 (signed).
        """
        if GOVEE_MANUFACTURER_ID not in manufacturer_data:
            return None
        
        data = manufacturer_data[GOVEE_MANUFACTURER_ID]
        if len(data) < 4:
            return None
        
        # Bytes 1-3 contain 24-bit integer
        # Format: SignBit(1) | Temp(c)*10000 + Humidity(%)*10
        raw = int.from_bytes(data[1:4], byteorder="big")

        is_negative = bool(raw & 0x800000)
        val = raw & 0x7FFFFF

        # Strip humidity data (lower 1000) to prevent jitter
        # Govee stores temp in the upper part: (val // 1000) / 10.0
        temp_c = float(val // 1000) / 10.0
        
        if is_negative:
            temp_c = -temp_c

        temp_f = (temp_c * 9.0 / 5.0) + 32.0
        return temp_f
    
    def _detection_callback(self, device: BLEDevice, advertisement: AdvertisementData):
        """Process BLE advertisement from scanner."""
        mac = device.address.upper()
        
        # Filter by allowlist (room sensors) or the optional outdoor sensor
        is_outdoor = self.outdoor_mac is not None and mac == self.outdoor_mac
        if mac not in self.allowlist and not is_outdoor:
            return
        
        # Look for Govee manufacturer data
        temp = self._decode_govee_temp(advertisement.manufacturer_data)
        if temp is None:
            return
        
        now = time.monotonic()
        self.last_adv_mono_time = now

        if is_outdoor:
            # Informational only: buffered separately and never aggregated
            # into the room temperatures.
            self.outdoor_buffer.add_reading(now, temp)
            print(f"Outdoor sensor ({mac}): {temp:.2f}°F")
            return

        self.sensors[mac].add_reading(now, temp)
        print(f"Sensor {self.allowlist[mac]} ({mac}): {temp:.2f}°F")

    def _get_outdoor_temp(self, now: float) -> float | None:
        """Return the outdoor sensor's rolling average, or None if unset/stale."""
        if self.outdoor_buffer is None:
            return None
        if not self.outdoor_buffer.is_valid(now):
            return None
        return self.outdoor_buffer.get_average()
    
    def _get_valid_sensors(self, now: float) -> list[tuple[str, float]]:
        """Get list of (mac, avg_temp) for all valid (non-stale) sensors."""
        valid = []
        for mac, buffer in self.sensors.items():
            if buffer.is_valid(now):
                avg = buffer.get_average()
                if avg is not None:
                    valid.append((mac, avg))
        return valid
    
    def _update_history(self, mono_now: float, valid_sensors: list[tuple[str, float]]):
        """Update 24-hour history buffer if interval has passed."""
        if mono_now - self.last_history_update < HISTORY_INTERVAL:
            return
        
        if not valid_sensors:
            return  # Don't record if no valid data
        
        # Calculate aggregate values
        temps = [t for _, t in valid_sensors]
        avg_temp = sum(temps) / len(temps)
        
        # Build sensor readings dict with friendly names
        sensor_readings = {}
        for mac, temp in valid_sensors:
            sensor_readings[self.allowlist.get(mac, mac)] = round(temp, 2)
        
        # Capture current heating/cooling setpoints so the WebUI can graph
        # them alongside sensor temperatures over the 24 h window.
        set_temp_cool = read_float(SET_TEMP_COOL_FILE)
        set_temp_heat = read_float(SET_TEMP_HEAT_FILE)

        # Capture the current HVAC action so the WebUI can render a
        # horizontal action bar aligned with the temperature chart.
        hvac_action = read_file(HVAC_ACTION_FILE)

        entry = {
            "t": int(time.time()),  # Unix epoch timestamp for charting
            "avg": round(avg_temp, 2),
            "sensors": sensor_readings
        }
        # Optional informational outdoor temperature (never part of ``avg``).
        outdoor_temp = self._get_outdoor_temp(mono_now)
        if outdoor_temp is not None:
            entry["outdoor"] = round(outdoor_temp, 2)
        if set_temp_cool is not None:
            entry["set_temp_cool"] = round(set_temp_cool, 2)
        if set_temp_heat is not None:
            entry["set_temp_heat"] = round(set_temp_heat, 2)
        if hvac_action is not None:
            entry["hvac_action"] = hvac_action

        self.history.append(entry)
        self.last_history_update = mono_now
        print(f"History updated: avg={avg_temp:.2f}°F, sensors={len(valid_sensors)}")
    
    def _write_ipc_files(self, now: float, valid_sensors: list[tuple[str, float]]):
        """Write aggregated data to IPC files."""
        if not valid_sensors:
            # Total failure - delete current_temp to trigger failsafe
            print("WARNING: No valid sensors! Deleting current_temp to trigger failsafe.")
            try:
                CURRENT_TEMP_FILE.unlink()
            except FileNotFoundError:
                pass
            # Outdoor reading is independent of the room failsafe and is still
            # reported (or cleared) for the WebUI.
            self._write_outdoor_temp(now)
            return
        
        temps = [t for _, t in valid_sensors]
        current = sum(temps) / len(temps)
        min_temp = min(temps)
        max_temp = max(temps)
        
        # Write scalar files
        write_scalar(CURRENT_TEMP_FILE, round(current, 2))
        write_scalar(MIN_TEMP_FILE, round(min_temp, 2))
        write_scalar(MAX_TEMP_FILE, round(max_temp, 2))

        # Outdoor temperature is informational and independent of the room
        # aggregation, so it is written even when no room sensors are valid.
        self._write_outdoor_temp(now)

        print(f"IPC updated: current={current:.2f}, min={min_temp:.2f}, max={max_temp:.2f}")

    def _write_outdoor_temp(self, now: float):
        """Write (or clear) the informational outdoor temperature IPC file."""
        if self.outdoor_buffer is None:
            return

        outdoor = self._get_outdoor_temp(now)
        if outdoor is None:
            # Stale/unseen outdoor sensor: remove the file so the WebUI can
            # render an explicit "unavailable" state instead of a stale value.
            try:
                OUTDOOR_TEMP_FILE.unlink()
            except FileNotFoundError:
                pass
            return

        write_scalar(OUTDOOR_TEMP_FILE, round(outdoor, 2))
    
    def _sensor_last_seen(self) -> dict[str, float | None]:
        """Map every monitored sensor (label -> monotonic last-seen time)."""
        seen: dict[str, float | None] = {}
        for mac, buffer in self.sensors.items():
            seen[self.allowlist.get(mac, mac)] = buffer.last_seen or None
        if self.outdoor_buffer is not None:
            seen["Outdoor"] = self.outdoor_buffer.last_seen or None
        return seen

    async def _check_sensor_staleness(self, mono_now: float):
        """Alert via ntfy when a sensor stops advertising (battery dead)."""
        if not self.staleness_monitor.enabled:
            return

        events = self.staleness_monitor.tick(mono_now, self._sensor_last_seen())
        for kind, name, silence in events:
            if kind == SensorStalenessMonitor.ALERT:
                title = f"Thermostat sensor offline: {name}"
                message = (
                    f"The {name} temperature sensor has not been observed for "
                    f"{format_duration(silence)}. Its battery has likely run "
                    f"out - please recharge it."
                )
                print(f"ALERT: sensor '{name}' silent for {silence:.0f}s")
                await self.notifier.publish(
                    title, message, priority=PRIORITY_HIGH, tags=["battery", "warning"]
                )
            elif kind == SensorStalenessMonitor.REMINDER:
                title = f"Thermostat sensor still offline: {name}"
                message = (
                    f"The {name} temperature sensor has now been silent for "
                    f"{format_duration(silence)}. Please recharge its battery."
                )
                print(f"REMINDER: sensor '{name}' still silent ({silence:.0f}s)")
                await self.notifier.publish(
                    title, message, priority=PRIORITY_HIGH, tags=["battery"]
                )
            elif kind == SensorStalenessMonitor.RECOVERED:
                title = f"Thermostat sensor back online: {name}"
                message = f"The {name} temperature sensor is reporting again."
                print(f"RECOVERED: sensor '{name}' is reporting again")
                await self.notifier.publish(
                    title, message, tags=["white_check_mark"]
                )

    def _write_history_file(self):
        """Persist history to IPC file."""
        write_json(HISTORY_FILE, list(self.history))
    
    async def _restart_scanner(self, scanner: BleakScanner):
        """Stop and restart BleakScanner to recover D-Bus/BlueZ subscription state."""
        print("Restarting BLE scanner to recover D-Bus state...")
        try:
            await scanner.stop()
        except Exception as e:
            print(f"Warning during scanner stop: {e}")

        await asyncio.sleep(1.0)

        try:
            await scanner.start()
            print("BLE scanner restarted successfully.")
        except Exception as e:
            print(f"Error starting BLE scanner: {e}")

    async def run(self):
        """Main daemon loop."""
        print("Sensor Daemon starting...")
        
        # Ensure IPC directory exists
        IPC_DIR.mkdir(parents=True, exist_ok=True)
        
        scanner = BleakScanner(
            self._detection_callback,
            service_uuids=["0000ec88-0000-1000-8000-00805f9b34fb"]
        )
        
        print("Starting BLE scanner...")
        await scanner.start()
        
        try:
            while True:
                await asyncio.sleep(5)  # Process loop every 5 seconds
                
                wall_now = time.time()
                mono_now = time.monotonic()

                wall_elapsed = wall_now - self.last_wall_time
                mono_elapsed = mono_now - self.last_mono_time

                self.last_wall_time = wall_now
                self.last_mono_time = mono_now

                # 1. Clock Jump Detection (e.g. NTP sync)
                if abs(wall_elapsed - mono_elapsed) > CLOCK_JUMP_THRESHOLD:
                    print(
                        f"System clock jump detected! "
                        f"(wall delta: {wall_elapsed:.1f}s, mono delta: {mono_elapsed:.1f}s)"
                    )
                    await self._restart_scanner(scanner)
                    self.last_adv_mono_time = mono_now

                # 2. Scanner Stagnation Watchdog (no ads for > SCANNER_WATCHDOG_TIMEOUT)
                elif mono_now - self.last_adv_mono_time > SCANNER_WATCHDOG_TIMEOUT:
                    print(
                        f"No BLE advertisements received for "
                        f"{mono_now - self.last_adv_mono_time:.1f}s. Scanner stalled."
                    )
                    await self._restart_scanner(scanner)
                    self.last_adv_mono_time = mono_now

                valid_sensors = self._get_valid_sensors(mono_now)
                
                # Update outputs
                self._update_history(mono_now, valid_sensors)
                self._write_ipc_files(mono_now, valid_sensors)
                self._write_history_file()

                # 3. Battery-dead alerts for silent sensors
                await self._check_sensor_staleness(mono_now)
                
                # Log status
                stale_count = sum(
                    1 for s in self.sensors.values() if not s.is_valid(mono_now)
                )
                if stale_count > 0:
                    print(f"Status: {len(valid_sensors)} valid, {stale_count} stale sensors")
                
        finally:
            await scanner.stop()
            print("Scanner stopped")


def main():
    """Entry point."""
    daemon = SensorDaemon()
    
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        print("\nShutting down...")
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
