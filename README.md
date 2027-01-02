# Matter HVAC Thermostat (Raspberry Pi)

A custom thermostat that turns a Raspberry Pi and a relay HAT into a full-featured HVAC controller you can operate from your phone — natively, through Apple Home or Google Home, via Matter.

Built to be boring and reliable: no cloud, no app to install, no YAML to fiddle with. It registers itself as a Matter thermostat through [matterbridge](https://github.com/Luligu/matterbridge) and switches your HVAC with real hardware relays that fail safe.

## Why it's special

- **Native phone control via Matter** — works in the iOS/Android Home apps right out of the box. The thermostat appears as a Matter **Thermostat**, the blower as a Matter **Fan** (Auto/On), and the optional outdoor sensor as a Matter **Temperature Sensor**. [matterbridge](https://github.com/Luligu/matterbridge) + the `matterbridge-mqtt` plugin act as the Matter bridge; this project handles everything on the Pi side.
- **No configuration files to write** — the thermostat, fan, and outdoor temperature sensor self-register with the matterbridge-mqtt plugin via retained MQTT messages. No YAML.
- **Multi-zone sensing** — multiple wireless Govee H5075 BLE temperature sensors are pooled sensibly: it heats the **coldest** room and cools the **hottest** room.
- **Optional outdoor temperature** — configure one extra Govee sensor for outside. It is purely informational: its reading shows on the dashboard and history graph, and is exposed natively to Apple Home / Google Home both as the thermostat's `outdoorTemperature` and as a standalone Matter **Temperature Sensor** endpoint, but is never averaged with or allowed to influence the room temperatures.
- **Protects your HVAC equipment** — 120-second minimum dwell between state changes (compressor protection), a 60-second startup delay, and normally-open relays so everything is OFF on power loss or reboot.
- **Fails safe on bad data** — if sensor data goes stale, the HVAC is forced off instead of guessing.
- **Phone alert when a sensor battery dies** — a Govee sensor that stops reporting for a few minutes gets a push notification to your phone through [ntfy.sh](https://ntfy.sh) (free, no account, no cloud account with us), so you know to recharge it before the thermostat loses a room.
- **Setpoint protection** — heat and cool setpoints are kept at least 8 °F apart automatically.
- **Automatic daily schedule** — systemd timers set the thermostat to a day profile (68/76 °F) at 6am and a night profile (67/75 °F) at 11pm.
- **Built-in web interface** — a local Flask dashboard with a 24-hour temperature history graph (including the outdoor temperature when configured) and a color-coded HVAC action bar.
- **Yocto-friendly** — standard `make install` with `DESTDIR`/`PREFIX` overrides for cross-packaging.

## How it's built

The software follows a "Unix-like" philosophy: instead of one big program, it is six small `systemd` services with one job each — sensing, decision-making, actuation, and UI — communicating through atomic file-based IPC in a `tmpfs` directory.

```
                     ┌──────────────────────────────────────────────────┐
                     │                    Raspberry Pi                   │
                     │                                                  │
  ┌──────────────┐   │   ┌─────────────────┐      ┌─────────────────┐   │   ┌──────────────────┐
  │ Govee H5075  │───┼──▶│ thermostat-sensor│─────▶│                 │   │   │                  │
  │ BLE sensors  │BLE │   │  (BLE scanner)  │      │                 │   │   │   HVAC relays    │
  └──────────────┘   │   └─────────────────┘      │                 │   │   │  (Fan/Comp/Heat) │
                     │          │ temps           │                 │   │   │                  │
                     │          ▼                 │                 │   │◀────┼──┘  gpioset (libgpiod)
                     │   ┌─────────────────┐      │  thermostat-     │   │                  │
                     │   │ thermostat-     │      │  control (brain) │   │                  │
                     │   │ control         │─────▶│  + thermostat-   │   │                  │
                     │   └─────────────────┘      │  gpio (muscle)   │   │                  │
                     │          ▲                 │                 │   │                  │
                     │          │ setpoints       │                 │   │                  │
                     │   ┌──────┴──────────┐      │                 │   │                  │
                     │   │ /run/thermostat │      └─────────────────┘   │                  │
                     │   │  (tmpfs IPC)    │            ▲               │                  │
                     │   └──────┬──────────┘            │ state         │                  │
                     │          │ setpoints             │               │                  │
                     │   ┌──────┴──────────┐      ┌─────┴───────────┐   │                  │
                     │   │ thermostat-mqtt │      │ thermostat-web  │   │                  │
                     │   │ (matterbridge   │      │ (Flask WebUI)   │   │                  │
                     │   │  mqtt bridge)   │      │                 │   │                  │
                     │   └──────┬──────────┘      └─────────────────┘   │                  │
                     │          │ MQTT             (port 5000)          │                  │
                     └──────────┼───────────────────────────────────────┘
                                ▼
                     ┌──────────────────────────────────────────────────┐
                     │                  Home server                       │
                     │                                                    │
                     │ ┌──────────────────────┐  ┌──────────────────────┐ │
                     │ │ MQTT Broker          │  │ matterbridge         │ │
                     │ │ (mosquitto)          │  │ + matterbridge-mqtt  │ │
                     │ └──────────────────────┘  │ (Matter bridge)      │ │
                     │                           └──────────────────────┘ │
                     │                                                    │
                     │                      │ Matter                      │
                     │                         ▼                          │
                     │          ┌─────────────────────────────┐           │
                     │          │ iOS / Android home apps     │           │
                     │          │ (native Home)               │           │
                     │          └─────────────────────────────┘           │
                     └──────────────────────────────────────────────────┘
```

The daemons start in dependency order — setup → sensor → control → gpio/mqtt/web — and every part is restartable independently.

## Hardware you'll need

- Raspberry Pi (any model with BLE; Pi 3/4/5 recommended)
- Relay HAT/board with 3 channels (Fan, Compressor, Heat) — relays must be **normally open** so the system is OFF by default on power loss
- 1+ [Govee H5075](https://www.govee.com/) BLE temperature/humidity sensors
- A 24 VAC HVAC system (or a bench setup for testing)

## Getting started

```bash
# Dependencies (Debian/Raspbian)
sudo apt install python3 python3-pip libgpiod2
pip3 install -r requirements.txt          # flask, paho-mqtt, bleak

# Configure (sensor MACs, optional outdoor_sensor MAC, mosquitto/matterbridge broker address,
#   setpoints, and the ntfy topic for battery-dead alerts)
#   edit config/defaults.json → this becomes /etc/thermostat/defaults.json

# Install and enable all six services
sudo make install
sudo systemctl daemon-reload
sudo systemctl enable --now thermostat-setup.service \
  thermostat-sensor.service thermostat-control.service \
  thermostat-gpio.service thermostat-mqtt.service \
  thermostat-web.service

# Enable the 6am / 11pm setpoint schedule timers
sudo systemctl enable --now thermostat-schedule-morning.timer \
  thermostat-schedule-night.timer
```

### Using it

- **Web UI** — open `http://<pi-ip>:5000` for the local control panel and 24-hour history graph.
- **Matter (phone apps)** — the thermostat, fan, and outdoor temperature sensor self-register with the matterbridge-mqtt plugin over MQTT; pair matterbridge in Apple Home / Google Home and all three appear natively (Thermostat, Fan, Temperature Sensor). No YAML.
- **Temporary setpoint changes** — a setpoint you adjust in the Web UI or in a phone app overrides the schedule for **60 minutes**, then the thermostat snaps back to the scheduled setpoints. Each new adjustment restarts the 60-minute timer; changing only the mode or fan does not start (or extend) it.

## Battery-dead notifications (ntfy.sh)

If a Govee sensor runs out of battery it simply stops reporting, and the
thermostat quietly loses that room. To get told about it instead, the sensor
daemon sends a push notification through [ntfy.sh](https://ntfy.sh) — a free
notification service you read with the ntfy app (iOS / Android) or a web
browser. No account is needed, and you don't need to open any ports on your Pi:
the Pi *publishes* to `https://ntfy.sh` over HTTPS and your phone *subscribes*
to the same topic.

### Set it up (2 minutes)

1. Pick a topic name — anything unique and hard to guess, e.g.
   `thermostat-alerts-myhouse-9f3a2c71`. **Treat it like a password**: on
   ntfy.sh anyone who knows the topic can read it. The default in
   `config/defaults.json` is already randomly generated; you can use it as-is
   or replace it with your own.
2. Put it in `config/defaults.json` (`notify.ntfy_topic`) — this becomes
   `/etc/thermostat/defaults.json` when installed — and restart the sensor
   service: `sudo systemctl restart thermostat-sensor.service`.
3. Install the **ntfy** app on your phone, tap *+* → *Subscribe to topic*, and
   enter the same topic name. (Or just open `https://ntfy.sh/<your-topic>` in a
   browser.)
4. Check it works: `curl -d "test" https://ntfy.sh/<your-topic>` should make
   your phone buzz.

### What you'll receive

| When | Notification |
|---|---|
| A sensor has been silent for `stale_after_seconds` (default **5 minutes**) | "Thermostat sensor offline: Bedroom" — the battery has likely run out |
| It is still silent `renotify_seconds` later (default **6 hours**) | A reminder, so a long-dead sensor isn't forgotten |
| It starts reporting again (battery recharged) | "Thermostat sensor back online: Bedroom" |

Both room sensors and the optional outdoor sensor are watched. Leave
`notify.ntfy_topic` empty to disable the feature completely. You can point
`notify.ntfy_server` at a self-hosted ntfy server instead of `https://ntfy.sh`,
and tune `notify.stale_after_seconds` / `notify.renotify_seconds` to taste.

## Local demo mode (try the UI without hardware)

You can run the web dashboard locally with canned sensor data — no sensors, GPIOs, relays, or production install required — to see how the HTML, JavaScript, and Flash-free API feel:

```bash
cd /path/to/repo
PYTHONPATH=src venv/bin/python src/web.py --demo --host 127.0.0.1 --port 5000
```

Then open **http://127.0.0.1:5000**. The demo generates a realistic 24-hour temperature history and HVAC action bar, and keeps feeding new samples so the page stays live. Mode, fan, and setpoint changes made in the UI are reflected in the simulation. Add `--data-dir /tmp/demo-state` to keep the simulated state in a specific directory, or drop `--demo` to run against the real `/run/thermostat` IPC as before.

## For developers

The repository's **[AGENTS.md](AGENTS.md)** is the sole canonical technical
reference — it documents the service internals, IPC file formats, configuration
schema, module map, GPIO pinout, MQTT topics, tuning constants, and packaging
details.

## License

All rights reserved. Custom project.
