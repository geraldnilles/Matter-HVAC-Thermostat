"""
Unit tests for the MQTT interlock automation (automations/automation.py).

Pure logic only -- no MQTT broker, no network, no hardware.  The two device
command callbacks are stubbed so the rules can be exercised in isolation.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from automation import (  # noqa: E402
    FAN_COMMAND_TOPIC,
    FAN_RESULT_TOPIC,
    FAN_STATE_TOPIC,
    InterlockEngine,
    parse_onoff,
    parse_system_mode,
    thermostat_off_payload,
    SYSTEM_MODE_AUTO,
    SYSTEM_MODE_COOL,
    SYSTEM_MODE_HEAT,
    SYSTEM_MODE_OFF,
)


class FakeRecorder:
    """Collects command callbacks issued by the engine."""

    def __init__(self):
        self.calls = []

    def thermostat_off(self):
        self.calls.append("thermostat_off")

    def fan_off(self):
        self.calls.append("fan_off")


class TestHardCodedFanTopics(unittest.TestCase):
    """The fan is a fixed Sonoff S31 / Tasmota device (id tasmota_581838)."""

    def test_topics(self):
        self.assertEqual(FAN_STATE_TOPIC, "stat/tasmota_581838/POWER")
        self.assertEqual(FAN_RESULT_TOPIC, "stat/tasmota_581838/RESULT")
        self.assertEqual(FAN_COMMAND_TOPIC, "cmnd/tasmota_581838/POWER")


class TestParseOnOff(unittest.TestCase):
    def test_plain_strings(self):
        self.assertIs(parse_onoff("ON"), True)
        self.assertIs(parse_onoff("on"), True)
        self.assertIs(parse_onoff("1"), True)
        self.assertIs(parse_onoff("true"), True)
        self.assertIs(parse_onoff("OFF"), False)
        self.assertIs(parse_onoff("0"), False)
        self.assertIs(parse_onoff("false"), False)

    def test_custom_payloads(self):
        self.assertIs(parse_onoff("High", "High", "Low"), True)
        self.assertIs(parse_onoff("Low", "High", "Low"), False)

    def test_json_payloads(self):
        self.assertIs(parse_onoff('{"POWER": "ON"}'), True)
        self.assertIs(parse_onoff('{"POWER": "OFF"}'), False)
        self.assertIs(parse_onoff('{"state": "1"}'), True)

    def test_unknown(self):
        self.assertIsNone(parse_onoff(""))
        self.assertIsNone(parse_onoff("banana"))
        self.assertIsNone(parse_onoff('{"POWER": "x"}'))
        self.assertIsNone(parse_onoff('{"other": "ON"}'))


class TestParseSystemMode(unittest.TestCase):
    def test_matterbridge_shape(self):
        self.assertEqual(parse_system_mode('{"Thermostat": {"systemMode": 3}}'), 3)
        self.assertEqual(parse_system_mode('{"Thermostat": {"systemMode": 0}}'), 0)

    def test_other_cluster_key(self):
        self.assertEqual(parse_system_mode('{"Anything": {"systemMode": 4}}'), 4)

    def test_missing(self):
        self.assertIsNone(parse_system_mode('{"Thermostat": {"localTemperature": 2222}}'))
        self.assertIsNone(parse_system_mode('not json'))
        self.assertIsNone(parse_system_mode('{"Thermostat": "x"}'))


class TestThermostatOffPayload(unittest.TestCase):
    def test_payload(self):
        self.assertEqual(json.loads(thermostat_off_payload()), {"Thermostat": {"systemMode": 0}})


class TestInterlockEngine(unittest.TestCase):
    def _engine(self, act_on_startup=False):
        rec = FakeRecorder()
        engine = InterlockEngine(rec.thermostat_off, rec.fan_off, act_on_startup=act_on_startup)
        return engine, rec

    def test_first_fan_state_is_baseline(self):
        engine, rec = self._engine()
        self.assertFalse(engine.observe_fan(True))
        self.assertEqual(rec.calls, [])

    def test_rule1_fan_on_turns_thermostat_off(self):
        engine, rec = self._engine()
        engine.observe_fan(False)   # baseline
        self.assertTrue(engine.observe_fan(True))
        self.assertEqual(rec.calls, ["thermostat_off"])

    def test_rule1_only_on_transition(self):
        engine, rec = self._engine()
        engine.observe_fan(False)
        engine.observe_fan(True)
        engine.observe_fan(True)  # repeated ON -> no duplicate command
        self.assertEqual(rec.calls, ["thermostat_off"])

    def test_rule2_thermostat_running_turns_fan_off(self):
        engine, rec = self._engine()
        engine.observe_thermostat(SYSTEM_MODE_OFF)  # baseline
        for mode in (SYSTEM_MODE_COOL, SYSTEM_MODE_HEAT, SYSTEM_MODE_AUTO):
            rec.calls.clear()
            if mode != SYSTEM_MODE_COOL:
                # reset to OFF so the next transition to a running mode fires
                engine.observe_thermostat(SYSTEM_MODE_OFF)
            self.assertTrue(engine.observe_thermostat(mode))
            self.assertEqual(rec.calls, ["fan_off"])

    def test_rule2_ignores_staying_off(self):
        engine, rec = self._engine()
        engine.observe_thermostat(SYSTEM_MODE_OFF)
        self.assertFalse(engine.observe_thermostat(SYSTEM_MODE_OFF))
        self.assertEqual(rec.calls, [])

    def test_rule2_does_not_requeue_when_fan_already_off(self):
        engine, rec = self._engine()
        engine.observe_thermostat(SYSTEM_MODE_OFF)
        engine.observe_fan(False)  # fan known OFF
        self.assertFalse(engine.observe_thermostat(SYSTEM_MODE_COOL))
        self.assertEqual(rec.calls, [])

    def test_act_on_startup_fan_already_on(self):
        engine, rec = self._engine(act_on_startup=True)
        self.assertTrue(engine.observe_fan(True))
        self.assertEqual(rec.calls, ["thermostat_off"])

    def test_act_on_startup_thermostat_already_running(self):
        engine, rec = self._engine(act_on_startup=True)
        self.assertTrue(engine.observe_thermostat(SYSTEM_MODE_HEAT))
        self.assertEqual(rec.calls, ["fan_off"])


if __name__ == "__main__":
    unittest.main()
