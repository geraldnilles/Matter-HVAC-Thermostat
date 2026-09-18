"""
Integration-level tests for MqttAutomation wiring (no broker).

The paho client is replaced with a fake that records publishes/subscribes, so
the real message-handling path (subscribe -> state -> command) is exercised.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from automation import MqttAutomation  # noqa: E402


class FakeMsg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload.encode() if isinstance(payload, str) else payload


class FakeClient:
    def __init__(self):
        self.published = []   # (topic, payload, retain)
        self.subscribed = []

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, retain))

    def connect(self, *a, **k):
        pass

    def loop_forever(self, *a, **k):
        pass

    def username_pw_set(self, *a, **k):
        pass

    def tls_set(self, *a, **k):
        pass


BASE_CONFIG = {
    "mqtt": {"broker": "broker.test", "username": "u", "password": "p"},
    "thermostat": {"topic": "matterbridge", "device_id": "thermostat"},
}


class TestServiceWiring(unittest.TestCase):
    def setUp(self):
        self.service = MqttAutomation(json.loads(json.dumps(BASE_CONFIG)))
        self.client = FakeClient()
        self.service.client = self.client

    def _connect(self):
        self.service._on_connect(self.client, None, None, 0)

    def _msg(self, topic, payload):
        self.service._on_message(self.client, None, FakeMsg(topic, payload))

    def test_subscribes_to_hardcoded_topics(self):
        self._connect()
        self.assertIn("matterbridge/thermostat/state/root", self.client.subscribed)
        self.assertIn("stat/tasmota_581838/POWER", self.client.subscribed)
        self.assertIn("stat/tasmota_581838/RESULT", self.client.subscribed)

    def test_fan_on_commands_thermostat_off(self):
        self._connect()
        # baseline: fan OFF
        self._msg("stat/tasmota_581838/POWER", "OFF")
        self.assertEqual(self.client.published, [])

        # fan turns ON -> thermostat OFF write published
        self._msg("stat/tasmota_581838/POWER", "ON")
        topic, payload, retain = self.client.published[-1]
        self.assertEqual(topic, "matterbridge/thermostat/write/root")
        self.assertEqual(json.loads(payload), {"Thermostat": {"systemMode": 0}})
        self.assertFalse(retain)

    def test_fan_result_topic_also_parsed(self):
        self._connect()
        self._msg("stat/tasmota_581838/POWER", "OFF")  # baseline
        # Tasmota RESULT mirrors state as JSON
        self._msg("stat/tasmota_581838/RESULT", '{"POWER":"ON"}')
        topic, _, _ = self.client.published[-1]
        self.assertEqual(topic, "matterbridge/thermostat/write/root")

    def test_thermostat_running_commands_fan_off(self):
        self._connect()
        # baseline: thermostat OFF
        self._msg("matterbridge/thermostat/state/root", '{"Thermostat": {"systemMode": 0}}')
        self.assertEqual(self.client.published, [])

        # moves to COOL -> fan OFF command
        self._msg("matterbridge/thermostat/state/root", '{"Thermostat": {"systemMode": 3}}')
        topic, payload, _ = self.client.published[-1]
        self.assertEqual(topic, "cmnd/tasmota_581838/POWER")
        self.assertEqual(payload, "OFF")

    def test_non_power_result_is_ignored(self):
        self._connect()
        self._msg("stat/tasmota_581838/POWER", "OFF")  # baseline
        # A RESULT for timers carries no power info -> must not fire / crash.
        self._msg("stat/tasmota_581838/RESULT", '{"Timers":"ON"}')
        self.assertEqual(self.client.published, [])


if __name__ == "__main__":
    unittest.main()
