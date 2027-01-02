"""
ntfy.sh notifications for sensors that stop reporting.

A Govee H5075 BLE sensor that has not advertised for a few minutes has almost
certainly run out of battery. This module watches how long each configured
sensor has been silent and pushes a phone notification through ntfy.sh
(https://ntfy.sh, or a self-hosted ntfy server) when a sensor goes quiet.

Two pieces, deliberately split so the decision logic is testable without a
network or a BLE stack:

* ``NtfyNotifier`` — thin async wrapper that publishes one message to an ntfy
  server over HTTPS (stdlib ``urllib`` in a worker thread, so the sensor
  daemon's BLE event loop is never blocked). Failures are logged, never raised.
* ``SensorStalenessMonitor`` — pure, edge-triggered state machine driven by the
  sensor daemon's loop tick: it emits exactly one alert when a sensor crosses
  the silence threshold, optional periodic reminders while it stays silent, and
  one "back online" message when the sensor reports again.

Configuration comes from the optional ``notify`` block in ``defaults.json``;
see ``utils.get_notify_config``. With no ``ntfy_topic`` the monitor is disabled
and does nothing.
"""

import asyncio
import json
import time
import urllib.error
import urllib.request

# Notification priorities understood by ntfy (1 = min ... 5 = max).
PRIORITY_HIGH = 4
PRIORITY_DEFAULT = 3

# Seconds before an HTTP publish is abandoned (the daemon loop keeps running).
PUBLISH_TIMEOUT = 15.0


def format_duration(seconds: float) -> str:
    """Render a duration in seconds as a short human string ("7 minutes")."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        part = f"{hours} hour{'s' if hours != 1 else ''}"
        if minutes:
            part += f" {minutes} minute{'s' if minutes != 1 else ''}"
        return part
    days, hours = divmod(hours, 24)
    return f"{days} day{'s' if days != 1 else ''}"


class NtfyNotifier:
    """Publishes messages to an ntfy topic."""

    def __init__(self, server: str, topic: str, timeout: float = PUBLISH_TIMEOUT):
        self.server = (server or "").rstrip("/")
        self.topic = topic or ""
        self.timeout = timeout

    def _build_request(self, title: str, message: str,
                       priority: int = PRIORITY_DEFAULT,
                       tags: list[str] | None = None) -> urllib.request.Request:
        """Build the JSON publish request ntfy expects."""
        payload = {
            "topic": self.topic,
            "title": title,
            "message": message,
            "priority": priority,
        }
        if tags:
            payload["tags"] = list(tags)
        body = json.dumps(payload).encode("utf-8")
        return urllib.request.Request(
            self.server + "/",
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "matter-hvac-thermostat/1.0",
            },
            method="POST",
        )

    def _publish_blocking(self, title: str, message: str,
                          priority: int, tags: list[str] | None) -> bool:
        """Do the HTTP POST synchronously; return True on success."""
        if not self.topic:
            return False
        request = self._build_request(title, message, priority, tags)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return 200 <= getattr(response, "status", 200) < 300
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"Warning: ntfy notification failed: {exc}")
            return False

    async def publish(self, title: str, message: str,
                      priority: int = PRIORITY_DEFAULT,
                      tags: list[str] | None = None) -> bool:
        """Publish one message without blocking the event loop."""
        if not self.topic:
            return False
        try:
            return await asyncio.to_thread(
                self._publish_blocking, title, message, priority, tags
            )
        except Exception as exc:  # pragma: no cover - defensive
            print(f"Warning: ntfy notification error: {exc}")
            return False


class SensorStalenessMonitor:
    """
    Edge-triggered "sensor went silent" detector.

    Call ``tick(now, last_seen)`` from the daemon loop (``now`` is a monotonic
    timestamp, ``last_seen`` maps a sensor key to the monotonic time of its last
    advertisement, or ``None`` when it has never been seen since start-up). It
    returns a list of ``(kind, key, silence_seconds)`` events to announce,
    where ``kind`` is ``"alert"``, ``"reminder"`` or ``"recovered"``.

    A sensor is announced once when its silence first exceeds ``stale_after``,
    again every ``renotify_after`` seconds while it stays silent, and once when
    it starts reporting again. A sensor that has never been seen is measured
    from the monitor's creation time so a reboot does not spam the phone while
    the BLE scanner warms up.
    """

    ALERT = "alert"
    REMINDER = "reminder"
    RECOVERED = "recovered"

    def __init__(self, stale_after: float, renotify_after: float,
                 start_time: float | None = None, enabled: bool = True):
        self.stale_after = stale_after
        self.renotify_after = renotify_after
        self.enabled = enabled
        self.started_at = time.monotonic() if start_time is None else start_time
        # key -> {"alerted": bool, "last_notified": float|None,
        #         "last_seen": float|None}
        self._state: dict[str, dict] = {}

    def _entry(self, key: str, last_seen: float | None) -> dict:
        entry = self._state.get(key)
        if entry is None:
            entry = {"alerted": False, "last_notified": None,
                     "last_seen": last_seen}
            self._state[key] = entry
        elif last_seen is not None:
            entry["last_seen"] = last_seen
        return entry

    def tick(self, now: float, last_seen: dict[str, float | None]) -> list[tuple]:
        """Advance the state machine and return the events to announce."""
        if not self.enabled:
            return []

        events = []
        for key, seen in last_seen.items():
            entry = self._entry(key, seen)
            # Silence is measured from the last advertisement, or from start-up
            # for a sensor that has never reported.
            reference = entry["last_seen"] if entry["last_seen"] is not None \
                else self.started_at
            silence = now - reference

            if silence >= self.stale_after:
                if not entry["alerted"]:
                    entry["alerted"] = True
                    entry["last_notified"] = now
                    events.append((self.ALERT, key, silence))
                elif (entry["last_notified"] is not None
                      and now - entry["last_notified"] >= self.renotify_after):
                    entry["last_notified"] = now
                    events.append((self.REMINDER, key, silence))
            elif entry["alerted"]:
                # The sensor is reporting again (or the clock moved back).
                entry["alerted"] = False
                entry["last_notified"] = None
                events.append((self.RECOVERED, key, silence))
        return events
