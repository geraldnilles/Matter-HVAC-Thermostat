"""
Tests for ntfy.sh "sensor battery dead" notifications.

Covers four layers, all hardware- and network-free:

* ``utils.get_notify_config`` — parsing/normalizing the optional ``notify``
  block of ``defaults.json`` (topic/server defaults, duration validation).
* ``notify.SensorStalenessMonitor`` — the pure, edge-triggered state machine:
  one alert on crossing the silence threshold, periodic reminders while the
  sensor stays silent, exactly one "recovered" message when it reports again,
  and the never-seen-since-boot grace period.
* ``notify.NtfyNotifier`` — the JSON publish request and the failure-tolerant
  HTTP POST (``urllib`` is stubbed, nothing leaves the process).
* ``src/sensor.py`` integration — the daemon's loop hook ``_check_sensor_
  staleness`` is driven with a recording notifier. ``bleak`` is not installed
  in the test environment, so a stub module is injected into ``sys.modules``
  before importing the daemon.
"""

import asyncio
import json
import sys
import types
import unittest
import urllib.error
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import utils  # noqa: E402
from utils import get_notify_config  # noqa: E402
from notify import (  # noqa: E402
    NtfyNotifier,
    SensorStalenessMonitor,
    format_duration,
    PRIORITY_HIGH,
)


def _install_bleak_stub():
    """Inject a minimal ``bleak`` stub so ``sensor.py`` can be imported."""
    if "bleak" in sys.modules:
        return

    bleak = types.ModuleType("bleak")
    backends = types.ModuleType("bleak.backends")
    device_mod = types.ModuleType("bleak.backends.device")
    scanner_mod = types.ModuleType("bleak.backends.scanner")

    class BleakScanner:  # pragma: no cover - never instantiated in tests
        def __init__(self, *args, **kwargs):
            pass

    class BLEDevice:  # pragma: no cover - type hint only
        pass

    class AdvertisementData:  # pragma: no cover - type hint only
        pass

    bleak.BleakScanner = BleakScanner
    device_mod.BLEDevice = BLEDevice
    scanner_mod.AdvertisementData = AdvertisementData

    sys.modules["bleak"] = bleak
    sys.modules["bleak.backends"] = backends
    sys.modules["bleak.backends.device"] = device_mod
    sys.modules["bleak.backends.scanner"] = scanner_mod


# --------------------------------------------------------------------------- #
# utils.get_notify_config
# --------------------------------------------------------------------------- #
class TestGetNotifyConfig(unittest.TestCase):
    def test_missing_block_disables_notifications(self):
        cfg = get_notify_config({})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["topic"], "")
        self.assertEqual(cfg["server"], "https://ntfy.sh")
        self.assertEqual(cfg["stale_after"], utils.NOTIFY_STALE_AFTER_DEFAULT)
        self.assertEqual(cfg["renotify_after"], utils.NOTIFY_RENOTIFY_AFTER_DEFAULT)

    def test_non_dict_block_is_ignored(self):
        cfg = get_notify_config({"notify": "oops"})
        self.assertFalse(cfg["enabled"])

    def test_empty_topic_disables(self):
        cfg = get_notify_config({"notify": {"ntfy_topic": "   "}})
        self.assertFalse(cfg["enabled"])

    def test_topic_is_stripped_and_enables(self):
        cfg = get_notify_config({"notify": {"ntfy_topic": " my-topic "}})
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["topic"], "my-topic")

    def test_server_trailing_slash_removed(self):
        cfg = get_notify_config(
            {"notify": {"ntfy_topic": "t", "ntfy_server": "https://ntfy.example.com/"}}
        )
        self.assertEqual(cfg["server"], "https://ntfy.example.com")

    def test_blank_server_falls_back_to_default(self):
        cfg = get_notify_config({"notify": {"ntfy_topic": "t", "ntfy_server": "  "}})
        self.assertEqual(cfg["server"], "https://ntfy.sh")

    def test_custom_durations(self):
        cfg = get_notify_config(
            {"notify": {"ntfy_topic": "t", "stale_after_seconds": 90,
                        "renotify_seconds": 3600}}
        )
        self.assertEqual(cfg["stale_after"], 90.0)
        self.assertEqual(cfg["renotify_after"], 3600.0)

    def test_invalid_durations_fall_back(self):
        for bad in (0, -5, "abc", None, True, [], {}):
            cfg = get_notify_config(
                {"notify": {"ntfy_topic": "t", "stale_after_seconds": bad,
                            "renotify_seconds": bad}}
            )
            self.assertEqual(cfg["stale_after"],
                             utils.NOTIFY_STALE_AFTER_DEFAULT, bad)
            self.assertEqual(cfg["renotify_after"],
                             utils.NOTIFY_RENOTIFY_AFTER_DEFAULT, bad)

    def test_numeric_strings_accepted(self):
        cfg = get_notify_config(
            {"notify": {"ntfy_topic": "t", "stale_after_seconds": "120"}}
        )
        self.assertEqual(cfg["stale_after"], 120.0)


# --------------------------------------------------------------------------- #
# SensorStalenessMonitor
# --------------------------------------------------------------------------- #
class TestSensorStalenessMonitor(unittest.TestCase):
    def make(self, **kwargs):
        kwargs.setdefault("stale_after", 300)
        kwargs.setdefault("renotify_after", 3600)
        kwargs.setdefault("start_time", 0.0)
        return SensorStalenessMonitor(**kwargs)

    def test_disabled_monitor_never_emits(self):
        mon = self.make(enabled=False)
        self.assertEqual(mon.tick(10_000, {"Bedroom": None}), [])

    def test_no_event_before_threshold(self):
        mon = self.make()
        self.assertEqual(mon.tick(299, {"Bedroom": 0.0}), [])

    def test_single_alert_at_threshold(self):
        mon = self.make()
        self.assertEqual(mon.tick(300, {"Bedroom": 0.0}),
                         [(SensorStalenessMonitor.ALERT, "Bedroom", 300)])
        # Re-ticking while still silent must not repeat the alert.
        self.assertEqual(mon.tick(305, {"Bedroom": 0.0}), [])
        self.assertEqual(mon.tick(600, {"Bedroom": 0.0}), [])

    def test_reminder_after_renotify_interval(self):
        mon = self.make()
        mon.tick(300, {"Bedroom": 0.0})
        self.assertEqual(mon.tick(300 + 3599, {"Bedroom": 0.0}), [])
        events = mon.tick(300 + 3600, {"Bedroom": 0.0})
        self.assertEqual(len(events), 1)
        kind, name, silence = events[0]
        self.assertEqual(kind, SensorStalenessMonitor.REMINDER)
        self.assertEqual(name, "Bedroom")
        self.assertEqual(silence, 3900)
        # The reminder restarts the interval.
        self.assertEqual(mon.tick(300 + 3600 + 100, {"Bedroom": 0.0}), [])

    def test_recovery_emits_once(self):
        mon = self.make()
        mon.tick(300, {"Bedroom": 0.0})
        events = mon.tick(310, {"Bedroom": 310.0})
        self.assertEqual(events,
                         [(SensorStalenessMonitor.RECOVERED, "Bedroom", 0)])
        # Still healthy: no further events, and no second alert.
        self.assertEqual(mon.tick(320, {"Bedroom": 310.0}), [])
        self.assertEqual(mon.tick(330, {"Bedroom": 320.0}), [])

    def test_never_seen_measured_from_start_time(self):
        mon = self.make(start_time=1000.0)
        # Sensor has never advertised: silence measured from monitor start.
        self.assertEqual(mon.tick(1299, {"Bedroom": None}), [])
        self.assertEqual(mon.tick(1300, {"Bedroom": None}),
                         [(SensorStalenessMonitor.ALERT, "Bedroom", 300)])

    def test_never_seen_sensor_can_later_report_and_recover(self):
        mon = self.make(start_time=0.0)
        mon.tick(300, {"Bedroom": None})
        events = mon.tick(310, {"Bedroom": 310.0})
        self.assertEqual([e[0] for e in events],
                         [SensorStalenessMonitor.RECOVERED])
        self.assertEqual(mon.tick(320, {"Bedroom": 310.0}), [])

    def test_sensors_tracked_independently(self):
        mon = self.make()
        events = mon.tick(400, {"Living Room": 0.0, "Bedroom": 390.0})
        self.assertEqual(events,
                         [(SensorStalenessMonitor.ALERT, "Living Room", 400)])

    def test_recovery_resets_alert_state_for_next_outage(self):
        mon = self.make()
        mon.tick(300, {"Bedroom": 0.0})
        mon.tick(310, {"Bedroom": 310.0})   # recovered
        self.assertEqual(mon.tick(611, {"Bedroom": 310.0}),
                         [(SensorStalenessMonitor.ALERT, "Bedroom", 301)])

    def test_outdoor_sensor_can_be_monitored(self):
        mon = self.make()
        events = mon.tick(300, {"Outdoor": 0.0})
        self.assertEqual(events,
                         [(SensorStalenessMonitor.ALERT, "Outdoor", 300)])


# --------------------------------------------------------------------------- #
# NtfyNotifier
# --------------------------------------------------------------------------- #
class TestNtfyNotifier(unittest.TestCase):
    def test_build_request_payload_and_url(self):
        notifier = NtfyNotifier("https://ntfy.sh/", "my-topic")
        request = notifier._build_request(
            "Title", "Body", priority=PRIORITY_HIGH, tags=["battery"]
        )
        self.assertEqual(request.full_url, "https://ntfy.sh/")
        self.assertEqual(request.get_method(), "POST")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload, {
            "topic": "my-topic",
            "title": "Title",
            "message": "Body",
            "priority": PRIORITY_HIGH,
            "tags": ["battery"],
        })

    def test_build_request_omits_empty_tags(self):
        notifier = NtfyNotifier("https://ntfy.sh", "t")
        request = notifier._build_request("T", "M")
        self.assertNotIn("tags", json.loads(request.data.decode("utf-8")))

    def test_publish_without_topic_is_a_noop(self):
        notifier = NtfyNotifier("https://ntfy.sh", "")
        self.assertFalse(notifier._publish_blocking("T", "M", 3, None))
        self.assertFalse(asyncio.run(notifier.publish("T", "M")))

    def test_publish_success_uses_urlopen(self):
        notifier = NtfyNotifier("https://ntfy.sh", "t")
        calls = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            calls.append((request, timeout))
            return Response()

        import notify
        original = notify.urllib.request.urlopen
        notify.urllib.request.urlopen = fake_urlopen
        try:
            self.assertTrue(notifier._publish_blocking("T", "M", 3, None))
            self.assertTrue(asyncio.run(notifier.publish("T", "M")))
        finally:
            notify.urllib.request.urlopen = original

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], notify.PUBLISH_TIMEOUT)

    def test_publish_failure_is_swallowed(self):
        notifier = NtfyNotifier("https://ntfy.sh", "t")

        def fake_urlopen(request, timeout=None):
            raise urllib.error.URLError("no network")

        import notify
        original = notify.urllib.request.urlopen
        notify.urllib.request.urlopen = fake_urlopen
        try:
            self.assertFalse(notifier._publish_blocking("T", "M", 3, None))
            self.assertFalse(asyncio.run(notifier.publish("T", "M")))
        finally:
            notify.urllib.request.urlopen = original


class TestFormatDuration(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(format_duration(0), "0 seconds")
        self.assertEqual(format_duration(1), "1 second")
        self.assertEqual(format_duration(59), "59 seconds")

    def test_minutes(self):
        self.assertEqual(format_duration(60), "1 minute")
        self.assertEqual(format_duration(300), "5 minutes")
        self.assertEqual(format_duration(3599), "59 minutes")

    def test_hours_and_days(self):
        self.assertEqual(format_duration(3600), "1 hour")
        self.assertEqual(format_duration(3900), "1 hour 5 minutes")
        self.assertEqual(format_duration(2 * 86400), "2 days")


# --------------------------------------------------------------------------- #
# sensor.py integration
# --------------------------------------------------------------------------- #
class RecordingNotifier:
    def __init__(self):
        self.sent = []

    async def publish(self, title, message, priority=None, tags=None):
        self.sent.append({"title": title, "message": message,
                          "priority": priority, "tags": tags})
        return True


def _make_daemon(stale_after=300, renotify_after=3600, enabled=True):
    """Build a SensorDaemon without __init__ (no config file, no BLE)."""
    _install_bleak_stub()
    if "sensor" in sys.modules:
        import importlib
        sensor = importlib.reload(sys.modules["sensor"])
    else:
        import sensor  # noqa: E402

    daemon = object.__new__(sensor.SensorDaemon)
    daemon.sensors = {}
    daemon.outdoor_buffer = None
    daemon.allowlist = {}
    daemon.notifier = RecordingNotifier()
    daemon.staleness_monitor = SensorStalenessMonitor(
        stale_after=stale_after, renotify_after=renotify_after,
        start_time=0.0, enabled=enabled,
    )
    return sensor, daemon


class TestSensorDaemonStaleness(unittest.TestCase):
    def test_alert_sent_for_silent_room_sensor(self):
        sensor, daemon = _make_daemon()
        buf = sensor.SensorBuffer("Bedroom")
        buf.last_seen = 0.0
        daemon.sensors = {"A4:C1:38:00:00:02": buf}
        daemon.allowlist = {"A4:C1:38:00:00:02": "Bedroom"}

        asyncio.run(daemon._check_sensor_staleness(300.0))
        self.assertEqual(len(daemon.notifier.sent), 1)
        sent = daemon.notifier.sent[0]
        self.assertIn("Bedroom", sent["title"])
        self.assertIn("5 minutes", sent["message"])
        self.assertEqual(sent["priority"], PRIORITY_HIGH)

        # A second tick within the reminder interval sends nothing new.
        asyncio.run(daemon._check_sensor_staleness(305.0))
        self.assertEqual(len(daemon.notifier.sent), 1)

    def test_no_alert_for_fresh_sensor(self):
        sensor, daemon = _make_daemon()
        buf = sensor.SensorBuffer("Bedroom")
        buf.last_seen = 290.0
        daemon.sensors = {"A4:C1:38:00:00:02": buf}
        daemon.allowlist = {"A4:C1:38:00:00:02": "Bedroom"}

        asyncio.run(daemon._check_sensor_staleness(300.0))
        self.assertEqual(daemon.notifier.sent, [])

    def test_recovery_notification(self):
        sensor, daemon = _make_daemon()
        buf = sensor.SensorBuffer("Bedroom")
        buf.last_seen = 0.0
        daemon.sensors = {"A4:C1:38:00:00:02": buf}
        daemon.allowlist = {"A4:C1:38:00:00:02": "Bedroom"}

        asyncio.run(daemon._check_sensor_staleness(300.0))
        buf.last_seen = 310.0
        asyncio.run(daemon._check_sensor_staleness(315.0))
        self.assertEqual(len(daemon.notifier.sent), 2)
        self.assertIn("back online", daemon.notifier.sent[1]["title"])

    def test_outdoor_sensor_is_monitored_too(self):
        sensor, daemon = _make_daemon()
        outdoor = sensor.SensorBuffer("Outdoor")
        outdoor.last_seen = 0.0
        daemon.outdoor_buffer = outdoor

        asyncio.run(daemon._check_sensor_staleness(300.0))
        self.assertEqual(len(daemon.notifier.sent), 1)
        self.assertIn("Outdoor", daemon.notifier.sent[0]["title"])

    def test_disabled_monitor_sends_nothing(self):
        sensor, daemon = _make_daemon(enabled=False)
        buf = sensor.SensorBuffer("Bedroom")
        buf.last_seen = 0.0
        daemon.sensors = {"A4:C1:38:00:00:02": buf}
        daemon.allowlist = {"A4:C1:38:00:00:02": "Bedroom"}

        asyncio.run(daemon._check_sensor_staleness(100_000.0))
        self.assertEqual(daemon.notifier.sent, [])

    def test_never_seen_sensor_alerts_after_startup_grace(self):
        sensor, daemon = _make_daemon()
        daemon.sensors = {"A4:C1:38:00:00:02": sensor.SensorBuffer("Bedroom")}
        daemon.allowlist = {"A4:C1:38:00:00:02": "Bedroom"}

        asyncio.run(daemon._check_sensor_staleness(299.0))
        self.assertEqual(daemon.notifier.sent, [])
        asyncio.run(daemon._check_sensor_staleness(300.0))
        self.assertEqual(len(daemon.notifier.sent), 1)


if __name__ == "__main__":
    unittest.main()
