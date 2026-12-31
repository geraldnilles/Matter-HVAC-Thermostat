"""
Tests for the 60-minute manual setpoint override snap-back.

A manual setpoint change (WebUI REST API or a Matter/MQTT write) is temporary:
``utils.mark_setpoint_override()`` records a deadline 60 minutes out, and the
control daemon restores the "normal" (scheduled) pair once that deadline
passes. Every manual change refreshes the deadline.

All tests are hardware-free: IPC state is redirected into a per-test temporary
directory and wall-clock time is spoofed where needed.
"""

import contextlib
import importlib
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(SRC_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import utils  # noqa: E402
from ipc_env import ControlEnv  # noqa: E402

DELETE_TEMP = "__DELETE__"


class OverrideEnv(unittest.TestCase):
    """Isolated IPC directory + fake-clock control daemon."""

    def setUp(self):
        self.env = ControlEnv()
        self.control = self.env.control
        self.H = self.control.HvacAction
        self.clock = self.env.clock
        # The control module's time module is the fake shim; only time() matters
        # (control uses it for both startup and the override deadline check).
        self.clock.now = 1_000_000.0

    def tearDown(self):
        self.env.restore()

    # ---- helpers ---------------------------------------------------- #
    def seed(self, min_t=68.0, max_t=72.0, mode="heat",
             heat_sp=70.0, cool_sp=78.0):
        self.env.set_min_temp(min_t)
        self.env.set_max_temp(max_t)
        self.env.set_system_mode(mode)
        self.env.set_fan_mode("auto")
        self.env.set_set_temp_heat(heat_sp)
        self.env.set_set_temp_cool(cool_sp)

    def seed_normal(self, heat=68.0, cool=76.0):
        utils.write_scalar(self.control.SET_TEMP_HEAT_NORMAL_FILE, heat)
        utils.write_scalar(self.control.SET_TEMP_COOL_NORMAL_FILE, cool)

    def daemon(self):
        return self.env.make_daemon(
            current_action=self.H.IDLE,
            startup_complete=True,
            start_time=self.clock.now - self.control.STARTUP_DELAY - 1,
            last_state_change=self.clock.now - self.control.MIN_DWELL_TIME - 1,
        )

    def read_deadline(self):
        return utils.read_float(self.control.SETPOINT_OVERRIDE_FILE)


class UtilsOverrideTests(OverrideEnv):
    """mark / read / clear helpers in ``utils``."""

    def test_mark_records_60_minute_deadline(self):
        deadline = utils.mark_setpoint_override(now=100.0)
        self.assertEqual(deadline, 100.0 + utils.SETPOINT_OVERRIDE_DURATION)
        self.assertEqual(self.read_deadline(), deadline)

    def test_duration_is_sixty_minutes(self):
        self.assertEqual(utils.SETPOINT_OVERRIDE_DURATION, 3600)

    def test_remark_pushes_deadline_out(self):
        utils.mark_setpoint_override(now=100.0)
        second = utils.mark_setpoint_override(now=1000.0)
        self.assertEqual(self.read_deadline(), second)
        self.assertEqual(second, 1000.0 + utils.SETPOINT_OVERRIDE_DURATION)

    def test_read_is_none_when_no_override(self):
        self.assertIsNone(utils.read_setpoint_override_deadline())

    def test_clear_removes_deadline_and_is_idempotent(self):
        utils.mark_setpoint_override(now=100.0)
        utils.clear_setpoint_override()
        self.assertIsNone(self.read_deadline())
        utils.clear_setpoint_override()  # no raise
        self.assertIsNone(self.read_deadline())


class ControlRevertTests(OverrideEnv):
    """The control daemon snaps back to the normal pair when the timer fires."""

    def test_no_override_does_nothing(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=68.0, cool=76.0)
        d = self.daemon()
        self.assertFalse(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 70.0)
        self.assertEqual(self.env.read_set_temp_cool(), 78.0)

    def test_active_override_leaves_setpoints_alone(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        d = self.daemon()
        self.assertFalse(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 70.0)
        self.assertEqual(self.env.read_set_temp_cool(), 78.0)
        self.assertIsNotNone(self.read_deadline())

    def test_expired_override_restores_normal_pair(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)   # manual bump
        self.seed_normal(heat=68.0, cool=76.0)  # scheduled "normal"
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        d = self.daemon()
        self.assertTrue(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)
        self.assertEqual(self.env.read_set_temp_cool(), 76.0)

    def test_expired_override_deadline_is_cleared(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        self.daemon()._check_setpoint_override()
        self.assertIsNone(self.read_deadline())

    def test_boundary_exactly_at_deadline_reverts(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION)
        d = self.daemon()
        self.assertTrue(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)
        self.assertEqual(self.env.read_set_temp_cool(), 76.0)

    def test_one_second_before_deadline_does_not_revert(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION - 1)
        d = self.daemon()
        self.assertFalse(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 70.0)

    def test_manual_adjustment_resets_the_timer(self):
        """Re-marking while active keeps pushing the snap-back out."""
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        # 30 minutes in, another manual change restarts the 60-minute clock.
        self.clock.advance(1800)
        utils.mark_setpoint_override(now=self.clock.now)
        # 45 minutes after the *first* change, still inside the new window.
        self.clock.advance(900)
        d = self.daemon()
        self.assertFalse(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 70.0)
        # 61 minutes after the second change: now it reverts.
        self.clock.advance(3600 - 899)
        self.assertTrue(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)

    def test_expiry_without_normal_files_clears_deadline_only(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        d = self.daemon()
        self.assertFalse(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 70.0)
        self.assertEqual(self.env.read_set_temp_cool(), 78.0)
        self.assertIsNone(self.read_deadline())

    def test_only_one_normal_file_present_restores_that_one(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        utils.write_scalar(self.control.SET_TEMP_HEAT_NORMAL_FILE, 68.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        d = self.daemon()
        self.assertTrue(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)
        self.assertEqual(self.env.read_set_temp_cool(), 78.0)

    def test_fractional_normal_values_are_snapped(self):
        self.seed(heat_sp=70.0, cool_sp=78.0)
        self.seed_normal(heat=67.6, cool=75.4)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        self.daemon()._check_setpoint_override()
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)
        self.assertEqual(self.env.read_set_temp_cool(), 75.0)


class StepIntegrationTests(OverrideEnv):
    """``_step()`` runs the revert before reading inputs."""

    def test_step_reverts_then_acts_on_restored_setpoints(self):
        # Manual bump to 74 heats the 69.4 room; the normal 68 does not.
        self.seed(min_t=69.4, max_t=73.0, mode="heat",
                  heat_sp=74.0, cool_sp=82.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        d = self.daemon()
        d._step()
        self.assertEqual(d.current_action, self.H.HEATING)

        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        d._step()
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)
        # Restored to the normal 68 setpoint the room is satisfied, so the
        # heating cycle ends (post-cycle fan purge, per AGENTS.md).
        self.assertEqual(d.current_action, self.H.FAN)

    def test_step_does_not_revert_an_active_override(self):
        self.seed(min_t=69.4, max_t=73.0, mode="heat",
                  heat_sp=74.0, cool_sp=82.0)
        self.seed_normal(heat=68.0, cool=76.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(1800)
        d = self.daemon()
        d._step()
        self.assertEqual(self.env.read_set_temp_heat(), 74.0)


class ScheduleInteractionTests(OverrideEnv):
    """The schedule redefines "normal" and cancels any manual override."""

    def setUp(self):
        super().setUp()
        if "schedule" in sys.modules:
            importlib.reload(sys.modules["schedule"])
        else:
            importlib.import_module("schedule")
        self.schedule = sys.modules["schedule"]
        for attr in ("SET_TEMP_HEAT_FILE", "SET_TEMP_COOL_FILE",
                     "SET_TEMP_HEAT_NORMAL_FILE", "SET_TEMP_COOL_NORMAL_FILE",
                     "SETPOINT_OVERRIDE_FILE"):
            setattr(self.schedule, attr, getattr(utils, attr))

    def test_schedule_writes_live_and_normal_pair(self):
        self.schedule.apply_setpoints(68.0, 76.0)
        self.assertEqual(self.env.read_set_temp_heat(), 68.0)
        self.assertEqual(self.env.read_set_temp_cool(), 76.0)
        self.assertEqual(
            utils.read_float(self.control.SET_TEMP_HEAT_NORMAL_FILE), 68.0
        )
        self.assertEqual(
            utils.read_float(self.control.SET_TEMP_COOL_NORMAL_FILE), 76.0
        )

    def test_schedule_cancels_pending_override(self):
        utils.mark_setpoint_override(now=self.clock.now)
        self.assertIsNotNone(self.read_deadline())
        self.schedule.apply_setpoints(67.0, 75.0)
        self.assertIsNone(self.read_deadline())

    def test_schedule_after_override_prevents_stale_snap_back(self):
        # Manual bump at 21:00, then the 23:00 night profile runs.
        self.seed(heat_sp=70.0, cool_sp=78.0)
        utils.mark_setpoint_override(now=self.clock.now)
        self.clock.advance(1800)
        self.schedule.apply_setpoints(67.0, 75.0)

        # An hour after the manual bump the old deadline has passed, but the
        # schedule already redefined "normal" and cleared the override.
        self.clock.advance(utils.SETPOINT_OVERRIDE_DURATION + 1)
        d = self.daemon()
        self.assertFalse(d._check_setpoint_override())
        self.assertEqual(self.env.read_set_temp_heat(), 67.0)
        self.assertEqual(self.env.read_set_temp_cool(), 75.0)


class WebApiTests(OverrideEnv):
    """The WebUI REST API (re)starts the override timer on setpoint writes."""

    def setUp(self):
        super().setUp()
        import web  # requires flask; installed in the project venv

        self.web = web
        self._orig = {}
        for attr in web._IPC_FILE_NAMES:
            self._orig[attr] = getattr(web, attr)
            setattr(web, attr, getattr(utils, attr))
        # web.read_state reads DEFAULTS_PATH for the outdoor card.
        self._orig_defaults = web.DEFAULTS_PATH
        web.DEFAULTS_PATH = self.env.tmpdir / "does-not-exist.json"
        self.client = web.app.test_client()

    def tearDown(self):
        self.web.DEFAULTS_PATH = self._orig_defaults
        for attr, path in self._orig.items():
            setattr(self.web, attr, path)
        super().tearDown()

    def _post(self, url, body):
        return self.client.post(url, json=body)

    def test_setpoint_post_marks_override(self):
        resp = self._post("/api/setpoint", {"type": "cool", "value": 79})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertIsNotNone(self.read_deadline())
        self.assertAlmostEqual(
            data["setpoint_override_until"],
            self.read_deadline(),
        )

    def test_setpoints_pair_post_marks_override(self):
        self.env.set_set_temp_heat(70.0)
        self.env.set_set_temp_cool(78.0)
        resp = self._post("/api/setpoints", {"delta": 1})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["set_temp_heat"], 71.0)
        self.assertEqual(data["set_temp_cool"], 79.0)
        self.assertIsNotNone(self.read_deadline())

    def test_state_exposes_override_and_normal_fields(self):
        self.env.set_set_temp_heat(70.0)
        self.env.set_set_temp_cool(78.0)
        utils.write_scalar(self.web.SET_TEMP_HEAT_NORMAL_FILE, 68.0)
        utils.write_scalar(self.web.SET_TEMP_COOL_NORMAL_FILE, 76.0)
        self._post("/api/setpoints", {"delta": 1})
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["set_temp_heat_normal"], 68.0)
        self.assertEqual(state["set_temp_cool_normal"], 76.0)
        self.assertEqual(
            state["setpoint_override_until"], self.read_deadline()
        )

    def test_mode_and_fan_posts_do_not_mark_override(self):
        self._post("/api/mode", {"mode": "heat"})
        self._post("/api/fan", {"fan": "on"})
        self.assertIsNone(self.read_deadline())


class MqttWriteTests(OverrideEnv):
    """A Matter controller setpoint write (re)starts the override timer."""

    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            if "mqtt" in sys.modules:
                importlib.reload(sys.modules["mqtt"])
            else:
                importlib.import_module("mqtt")
        self.mqtt = sys.modules["mqtt"]
        for attr in ("CURRENT_TEMP_FILE", "OUTDOOR_TEMP_FILE", "SYSTEM_MODE_FILE",
                     "FAN_MODE_FILE", "SET_TEMP_COOL_FILE", "SET_TEMP_HEAT_FILE",
                     "SET_TEMP_COOL_NORMAL_FILE", "SET_TEMP_HEAT_NORMAL_FILE",
                     "SETPOINT_OVERRIDE_FILE", "HVAC_ACTION_FILE"):
            setattr(self.mqtt, attr, getattr(utils, attr))
        self.daemon = object.__new__(self.mqtt.MqttDaemon)
        self.daemon.client = None

    def send_write(self, payload):
        msg = types.SimpleNamespace(topic=self.mqtt.TOPIC_WRITE,
                                    payload=payload.encode())
        with contextlib.redirect_stdout(io.StringIO()):
            self.daemon._on_message(None, None, msg)

    def test_heating_setpoint_write_marks_override(self):
        self.send_write(json.dumps(
            {"Thermostat": {"occupiedHeatingSetpoint": 2200}}))
        self.assertEqual(self.env.read_set_temp_heat(), 72.0)
        self.assertIsNotNone(self.read_deadline())

    def test_cooling_setpoint_write_marks_override(self):
        self.send_write(json.dumps(
            {"Thermostat": {"occupiedCoolingSetpoint": 2500}}))
        self.assertEqual(self.env.read_set_temp_cool(), 77.0)
        self.assertIsNotNone(self.read_deadline())

    def test_system_mode_write_does_not_mark_override(self):
        self.send_write(json.dumps({"Thermostat": {"systemMode": 4}}))
        self.assertEqual(utils.read_file(utils.SYSTEM_MODE_FILE), "heat")
        self.assertIsNone(self.read_deadline())

    def test_unknown_attribute_does_not_mark_override(self):
        self.send_write(json.dumps({"Thermostat": {"localTemperature": 2000}}))
        self.assertIsNone(self.read_deadline())

    def test_combined_write_sets_a_single_deadline(self):
        self.send_write(json.dumps({"Thermostat": {
            "occupiedHeatingSetpoint": 2200,
            "occupiedCoolingSetpoint": 2500,
        }}))
        self.assertIsNotNone(self.read_deadline())

    def test_second_write_refreshes_deadline(self):
        self.send_write(json.dumps(
            {"Thermostat": {"occupiedCoolingSetpoint": 2500}}))
        first = self.read_deadline()
        self.clock.now += 1800
        self.send_write(json.dumps(
            {"Thermostat": {"occupiedCoolingSetpoint": 2600}}))
        second = self.read_deadline()
        self.assertGreater(second, first)


class DemoSimulatorTests(unittest.TestCase):
    """The demo simulator mirrors the snap-back so the UI behaves alike."""

    def setUp(self):
        import demo
        self.demo = demo
        self.tmpdir = Path(tempfile.mkdtemp(prefix="thermostat-demo-override-"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sync_reverts_expired_override(self):
        sim = self.demo.DemoSimulator(data_dir=self.tmpdir, cool=76.0, heat=68.0)
        sim._write_ipc()
        # Manual bump written by the WebUI plus an expired deadline.
        utils.write_scalar(self.tmpdir / self.demo.F_SET_COOL, 79.0)
        utils.write_scalar(self.tmpdir / self.demo.F_SET_HEAT, 71.0)
        utils.write_scalar(self.tmpdir / self.demo.F_OVERRIDE_UNTIL, 1.0)
        sim._sync_from_ipc()
        self.assertEqual(sim.cool, 76.0)
        self.assertEqual(sim.heat, 68.0)
        self.assertFalse((self.tmpdir / self.demo.F_OVERRIDE_UNTIL).exists())

    def test_sync_keeps_override_while_active(self):
        sim = self.demo.DemoSimulator(data_dir=self.tmpdir, cool=76.0, heat=68.0)
        sim._write_ipc()
        utils.write_scalar(self.tmpdir / self.demo.F_SET_COOL, 79.0)
        utils.write_scalar(self.tmpdir / self.demo.F_OVERRIDE_UNTIL,
                           __import__("time").time() + 3600)
        sim._sync_from_ipc()
        self.assertEqual(sim.cool, 79.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
