#!/usr/bin/env python3
"""
Thermostat Control Daemon.

The 'brain' of the system. Reads sensor data and setpoints, implements
hysteresis and safety timers, and decides HVAC actions.
"""

import signal
import sys
import time
from datetime import datetime
from enum import Enum

from utils import (
    round_degree,
    MIN_TEMP_FILE,
    MAX_TEMP_FILE,
    SYSTEM_MODE_FILE,
    FAN_MODE_FILE,
    SET_TEMP_COOL_FILE,
    SET_TEMP_HEAT_FILE,
    SET_TEMP_COOL_NORMAL_FILE,
    SET_TEMP_HEAT_NORMAL_FILE,
    HVAC_ACTION_FILE,
    read_float,
    read_file,
    read_setpoint_override_deadline,
    clear_setpoint_override,
    write_scalar,
)


class SystemMode(Enum):
    OFF = "off"
    COOL = "cool"
    HEAT = "heat"
    AUTO = "auto"


class FanMode(Enum):
    AUTO = "auto"
    ON = "on"


class HvacAction(Enum):
    IDLE = "idle"
    HEATING = "heating"
    COOLING = "cooling"
    FAN = "fan"


# Timing constants (seconds)
STARTUP_DELAY = 60  # 60-second startup safety
MIN_DWELL_TIME = 120  # 120-second minimum dwell time
HEAT_PURGE_TIME = 240  # 240-second (4-min) post-heating fan purge
POLL_INTERVAL = 1.0  # Main loop polling rate
# Manual setpoint overrides live at utils.SETPOINT_OVERRIDE_DURATION (3600 s):
# a WebUI/MQTT setpoint change is temporary and the normal (scheduled) pair is
# restored by _check_setpoint_override() once its deadline passes.

# Temperature constants
HYSTERESIS = 0.5  # +/- 0.5°F (1°F total swing)
# Early heating cutoff offset (°F) to compensate for residual heat coasting
# during the post-cycle fan purge. Must remain strictly less than
# 2 * HYSTERESIS so the off threshold stays above the on threshold.
HEAT_CUTOFF_OFFSET = 0.5
MIN_SETPOINT_GAP = 8.0  # Minimum 8°F between heat and cool setpoints


class ControlDaemon:
    """Main control daemon implementing thermostat logic."""
    
    def __init__(self):
        self.current_action = HvacAction.IDLE
        self.last_state_change = 0
        self.startup_complete = False
        self.start_time = time.time()
        self._heat_purge_active = False
        # Remember last enforced setpoints so we can anchor the
        # changed setpoint when the 8°F gap is violated (see
        # _enforce_setpoint_separation).
        self._prev_cool: float | None = None
        self._prev_heat: float | None = None
        
        # Setup signal handlers
        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)
    
    def _signal_handler(self, signum, frame):
        """Handle shutdown gracefully."""
        print(f"\nReceived signal {signum}, shutting down...")
        # Ensure we leave system in safe state
        self._write_action(HvacAction.IDLE)
        sys.exit(0)
    
    def _seconds_since_startup(self) -> float:
        """Return seconds elapsed since daemon start."""
        return time.time() - self.start_time
    
    def _seconds_in_current_state(self) -> float:
        """Return seconds elapsed since last state change."""
        return time.time() - self.last_state_change
    
    def _dwell_time_remaining(self) -> float:
        """Return remaining dwell time (0 if complete)."""
        elapsed = self._seconds_in_current_state()
        remaining = MIN_DWELL_TIME - elapsed
        return max(0.0, remaining)
    
    def _enforce_setpoint_separation(self, cool_temp: float, heat_temp: float) -> tuple[float, float]:
        """
        Enforce minimum 8°F gap between heat and cool setpoints.

        Incoming setpoints are first snapped to the nearest whole degree
        (defense-in-depth: MQTT/WebUI also snap), which both heals any
        previously-corrupted fractional IPC values and keeps the effective
        setpoints round.

        If the gap is violated, the setpoint that was *just changed* is
        treated as the anchor and the opposite setpoint is moved to
        restore the 8°F separation (e.g. heat=69 cool=77 -> cool
        lowered to 76 -> heat moves to 68, not cool bouncing back to
        77).  Which setpoint changed is detected by comparing the
        snapped inputs to the previously-enforced values remembered on
        the daemon instance.  If both changed, neither changed, or this
        is the first observation, fall back to the symmetric
        midpoint expansion for a deterministic result.
        Always ensure cool >= heat + 8 and keep values whole degrees.
        """
        # Snap inputs to nearest whole degree so stale/corrupt IPC values self-heal
        cool_temp = round_degree(cool_temp)
        heat_temp = round_degree(heat_temp)

        if cool_temp < heat_temp + MIN_SETPOINT_GAP:
            prev_cool = getattr(self, "_prev_cool", None)
            prev_heat = getattr(self, "_prev_heat", None)
            cool_changed = prev_cool is not None and cool_temp != prev_cool
            heat_changed = prev_heat is not None and heat_temp != prev_heat
            if cool_changed and not heat_changed:
                # Anchor cool, move heat down
                heat_temp = round_degree(cool_temp - MIN_SETPOINT_GAP)
            elif heat_changed and not cool_changed:
                # Anchor heat, move cool up
                cool_temp = round_degree(heat_temp + MIN_SETPOINT_GAP)
            else:
                # Both changed / neither changed / first run -> symmetric
                midpoint = (cool_temp + heat_temp) / 2
                cool_temp = round_degree(midpoint + MIN_SETPOINT_GAP / 2)
                heat_temp = round_degree(midpoint - MIN_SETPOINT_GAP / 2)
        # Remember enforced values for next anchor decision (even when
        # gap was already satisfied, so single-step changes are detected).
        self._prev_cool = cool_temp
        self._prev_heat = heat_temp
        return cool_temp, heat_temp
    
    def _check_setpoint_override(self) -> bool:
        """
        Snap the setpoints back to the normal (scheduled) pair when a manual
        override has expired.

        A manual setpoint change from the WebUI or MQTT calls
        ``utils.mark_setpoint_override()``, which records a deadline of
        ``now + SETPOINT_OVERRIDE_DURATION`` (60 minutes) in
        ``setpoint_override_until``. Each further manual change refreshes that
        deadline. Here — in the control loop — we detect the expiry and restore
        the ``set_temp_*_normal`` values written by the schedule, then delete the
        deadline. Returns True when the setpoints were restored this cycle.

        Missing normal files (e.g. a schedule has never run) simply leave the
        live setpoints untouched; the stale deadline is still cleared so the
        loop stops re-checking it.
        """
        deadline = read_setpoint_override_deadline()
        if deadline is None:
            return False
        if time.time() < deadline:
            return False

        # A manual adjustment may have landed (and refreshed the deadline)
        # since the check above; if so, leave this cycle's setpoints alone.
        # Re-checking right before writing narrows that race to a few syscalls.
        if read_setpoint_override_deadline() != deadline:
            return False

        normal_cool = read_float(SET_TEMP_COOL_NORMAL_FILE)
        normal_heat = read_float(SET_TEMP_HEAT_NORMAL_FILE)

        restored = []
        if normal_cool is not None:
            normal_cool = round_degree(normal_cool)
            write_scalar(SET_TEMP_COOL_FILE, normal_cool)
            restored.append(f"cool={normal_cool:.0f}°F")
        if normal_heat is not None:
            normal_heat = round_degree(normal_heat)
            write_scalar(SET_TEMP_HEAT_FILE, normal_heat)
            restored.append(f"heat={normal_heat:.0f}°F")

        # Only clear the deadline we actually acted on, never a newer one.
        if read_setpoint_override_deadline() == deadline:
            clear_setpoint_override()

        if restored:
            print("Manual setpoint override expired, restored normal setpoints: "
                  + " ".join(restored))
            return True
        return False

    def _read_inputs(self) -> dict:
        """Read all input files."""
        return {
            "min_temp": read_float(MIN_TEMP_FILE),
            "max_temp": read_float(MAX_TEMP_FILE),
            "system_mode": read_file(SYSTEM_MODE_FILE, default="off"),
            "fan_mode": read_file(FAN_MODE_FILE, default="auto"),
            "set_temp_cool": read_float(SET_TEMP_COOL_FILE, default=74.0),
            "set_temp_heat": read_float(SET_TEMP_HEAT_FILE, default=70.0),
        }
    
    def _write_action(self, action: HvacAction):
        """Write HVAC action to IPC file."""
        write_scalar(HVAC_ACTION_FILE, action.value)
        if action != self.current_action:
            prev_action = self.current_action
            print(f"State change: {prev_action.value} -> {action.value} "
                  f"(dwell complete after {self._seconds_in_current_state():.1f}s)")
            # Only a HEATING -> FAN transition starts an extended heat purge;
            # cooling purges and manual fan-on keep the plain dwell period.
            self._heat_purge_active = (
                prev_action == HvacAction.HEATING and action == HvacAction.FAN
            )
            self.last_state_change = time.time()
            self.current_action = action
    
    def _calculate_desired_action(self, inputs: dict) -> HvacAction:
        """
        Calculate desired HVAC action based on inputs and hysteresis.
        
        This implements the core thermostat logic but does NOT check dwell time.
        """
        min_temp = inputs["min_temp"]
        max_temp = inputs["max_temp"]
        system_mode = inputs["system_mode"]
        fan_mode = inputs["fan_mode"]
        set_temp_cool = inputs["set_temp_cool"]
        set_temp_heat = inputs["set_temp_heat"]
        
        # Data failsafe: if no sensor data, force idle
        if min_temp is None or max_temp is None:
            print("WARNING: No sensor data available, forcing idle")
            return HvacAction.IDLE
        
        # Enforce setpoint separation
        original_cool = set_temp_cool
        original_heat = set_temp_heat
        set_temp_cool, set_temp_heat = self._enforce_setpoint_separation(
            set_temp_cool, set_temp_heat
        )
        
        # Write back adjusted setpoints if they changed so UI shows effective values
        if set_temp_cool != original_cool:
            write_scalar(SET_TEMP_COOL_FILE, set_temp_cool)
        if set_temp_heat != original_heat:
            write_scalar(SET_TEMP_HEAT_FILE, set_temp_heat)
        
        # Determine what heating and cooling want to do
        # Heating: compare min_temp (coldest room) against set_temp_heat.
        # Cut off early by HEAT_CUTOFF_OFFSET to account for residual heat
        # delivered during the post-cycle fan purge.
        heat_demand = min_temp < (set_temp_heat - HYSTERESIS)
        heat_satisfied = min_temp >= (
            set_temp_heat + HYSTERESIS - HEAT_CUTOFF_OFFSET
        )
        
        # Cooling: compare max_temp (hottest room) against set_temp_cool
        cool_demand = max_temp > (set_temp_cool + HYSTERESIS)
        cool_satisfied = max_temp <= (set_temp_cool - HYSTERESIS)
        
        # Determine desired state based on current action and inputs
        heating_active = self.current_action == HvacAction.HEATING
        cooling_active = self.current_action == HvacAction.COOLING
        
        want_heat = False
        want_cool = False
        
        if system_mode in ("heat", "auto"):
            if heating_active:
                # Continue heating until satisfied
                want_heat = not heat_satisfied
            else:
                # Start heating if demanded
                want_heat = heat_demand
        
        if system_mode in ("cool", "auto"):
            if cooling_active:
                # Continue cooling until satisfied
                want_cool = not cool_satisfied
            else:
                # Start cooling if demanded
                want_cool = cool_demand
        
        # Priority: only one can be active at a time
        # If both want to run, continue current action or default to idle
        if want_heat and want_cool:
            if heating_active:
                want_cool = False
            elif cooling_active:
                want_heat = False
            else:
                # Neither active, pick based on which is more needed
                heat_diff = set_temp_heat - min_temp
                cool_diff = max_temp - set_temp_cool
                if heat_diff > cool_diff:
                    want_cool = False
                else:
                    want_heat = False
        
        # Determine action
        if want_heat:
            desired = HvacAction.HEATING
        elif want_cool:
            desired = HvacAction.COOLING
        elif self.current_action in (HvacAction.HEATING, HvacAction.COOLING):
            # Post-cycle fan purge: when heating/cooling completes, run the
            # fan to extract residual thermal energy
            desired = HvacAction.FAN
        elif (
            self.current_action == HvacAction.FAN
            and self._heat_purge_active
            and self._seconds_in_current_state() < HEAT_PURGE_TIME
        ):
            # Keep the fan running for the full post-heating purge window
            desired = HvacAction.FAN
        else:
            desired = HvacAction.IDLE
        
        # Fan mode "on" overrides: if fan is on and system would be idle,
        # we go to fan-only mode
        if fan_mode == "on" and desired == HvacAction.IDLE:
            desired = HvacAction.FAN
        
        return desired
    
    def _should_change_state(self, desired: HvacAction) -> bool:
        """
        Check if state change is allowed considering dwell time.
        
        The 120-second dwell timer overrides ALL other inputs.
        """
        if desired == self.current_action:
            return False
        
        remaining = self._dwell_time_remaining()
        if remaining > 0:
            print(f"Dwell timer active: {remaining:.1f}s remaining, "
                  f"staying in {self.current_action.value}")
            return False
        
        return True
    
    def _step(self):
        """
        Execute one iteration of the control loop.

        Extracted from run() so the loop body can be exercised deterministically
        in tests without threads or real time. Behavior is identical to a single
        pass of run(): enforce the startup delay, read inputs, compute the
        desired action, then apply it if the dwell timer allows.
        """
        # Startup safety delay
        if not self.startup_complete:
            elapsed = self._seconds_since_startup()
            if elapsed < STARTUP_DELAY:
                return
            self.startup_complete = True
            self.last_state_change = time.time()  # Start dwell timer after init
            print("Startup complete, entering control loop")

        # Revert a manual setpoint override once its 60-minute timer expires.
        # Done before reading inputs so this cycle acts on the restored values.
        self._check_setpoint_override()

        # Read all inputs
        inputs = self._read_inputs()

        # Calculate what we want to do
        desired = self._calculate_desired_action(inputs)

        # Check if we're allowed to change (dwell timer)
        if self._should_change_state(desired):
            self._write_action(desired)
        else:
            # Just ensure the file matches our internal state
            write_scalar(HVAC_ACTION_FILE, self.current_action.value)

    def run(self):
        """Main control loop."""
        print("Control Daemon starting...")
        print(f"Waiting {STARTUP_DELAY}s startup safety delay...")

        while True:
            time.sleep(POLL_INTERVAL)
            self._step()


def main():
    """Entry point."""
    daemon = ControlDaemon()
    
    try:
        daemon.run()
    except KeyboardInterrupt:
        print("\nShutting down...")
        daemon._write_action(HvacAction.IDLE)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        # Try to failsafe
        try:
            write_scalar(HVAC_ACTION_FILE, "idle")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
