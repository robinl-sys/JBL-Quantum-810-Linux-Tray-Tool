<div align="center">

# 🎧 JBL Quantum 810 Tray Tool

**Real battery percentage for your JBL Quantum 810 / 810 Wireless headset - right in your Linux system tray.**

[![Platform](https://img.shields.io/badge/platform-Linux-informational?style=flat-square&logo=linux&logoColor=white)](#requirements)
[![Python](https://img.shields.io/badge/python-3.x-3776AB?style=flat-square&logo=python&logoColor=white)](#requirements)
[![Desktop](https://img.shields.io/badge/desktop-KDE%20Plasma%20%7C%20GNOME-4B8BBE?style=flat-square)](#requirements)
[![pip deps](https://img.shields.io/badge/pip%20dependencies-none-success?style=flat-square)](#requirements)
[![systemd --user](https://img.shields.io/badge/starts%20at%20login-systemd%20--user-6f42c1?style=flat-square)](#quick-start)

</div>

> [!WARNING]
> Attention Attention! This is AI generated code and findings, use at own risk.
> I am just putting together some personal tools for myself.
> This was one of my first RE Projects and a learning experience. The values used here
> are tested safe and compared against the actual JBL Tool.

## ✨ Why you'll like it

- 🔋 **Real battery % in the tray** - big digits above a battery bar, drawn into a
  light/dark-aware SVG icon so it stays readable on every panel.
- ⚡ **No pip packages needed** - the tray talks to the dongle over hidraw, and it
  stays event-driven like QuantumENGINE, so it does not drain your battery by polling.
- 🚀 **Starts at login** - installs as a `systemd --user` service (with an XDG
  autostart fallback on non-systemd systems).
- 🌙 **Auto lights-off on low battery** - at **15 %** (the point where the headset
  itself starts emitting warning sounds) the tray turns the lights off once to keep
  the last bits of charge for audio.
- 🔔 **Smart notifications** - low battery at 20 / 10 / 5 %, dongle connect/disconnect,
  optional mic-mute alerts, and a note when the auto lights-off kicks in.
- 📈 **Battery history & runtime estimate** - every percentage change is logged and
  the menu shows how much listening time is roughly left.
- 🎛️ **Headset controls** (on by default; `--no-controls` turns them off) - cycle
  ANC, toggle lights, set sidetone, auto power off and a dedicated **Lighting
  Editor** window (presets, per-segment logo/ring colors, live preview,
  mode/speed), neatly grouped in an **Advanced** submenu modelled after
  QuantumENGINE.
- 📞 **In-call red lights** (on by default; toggle in the Lighting Editor or
  `--no-call-lights`) - while Discord, Zoom, Teams, Slack (or another allowed
  app) is capturing the microphone, the lights switch to a solid bright red and
  go back to the previous color/state when the call ends. `--call-lights-only`
  keeps the headset dark otherwise (lights only in calls).
- 🎨 **Hand-editable SVG assets** - tray badge template and menu icons live as plain
  SVG files in [`assets/`](assets/README.md), no Python needed to restyle them.
- 🖥️ **Tested on KDE Plasma and GNOME**.

The popup stays deliberately small: battery %, charging state (inferred from the
battery trend), game/chat balance, mic/mute state and the two quick actions you
use most. Everything else is one click away in **Advanced**:

```text
Battery: 45%
Charging: yes (inferred)
Game/Chat: balanced (8/16)
Microphone: on
────────────
Cycle ANC (off -> on -> talk-through)    [hidden with --no-controls]
Lights: turn off / turn on               [hidden with --no-controls]
────────────
Advanced ▸
Quit
```

Hovering the tray icon shows the full picture:

```text
JBL Quantum810 Wireless: 45%
Charging: yes (inferred)
Microphone: 🎤 Active
ANC: on
Game/Chat mix: balanced (8/16)
Lights: on
Auto lights off: at 15%
Sidetone: low
Auto power off: 1 h
Est. remaining: ~3 h 20 min
Serial: ...
```

## 🚀 Quick start

```bash
# 1) Give your user access to the dongle (one time; replug the dongle afterwards)
sudo ./setup_udev_rules.sh

# 2) Install as a login service (bakes any flags in for every launch)
./install.sh                  # controls + in-call lights + auto lights-off (default)
./install.sh --no-controls --no-call-lights   # minimal: battery tray only

# 3) Done - log out/in or start it right away
~/.local/bin/jbl-quantum810-tray
```

Just want to try it without installing?

```bash
python3 ./jbl_quantum_810_tray.py
```

### Requirements

- Linux with Python 3, PyGObject + GTK3 and an AppIndicator implementation
  (libnotify is optional, used for desktop notifications).
- **No pip packages** for the tray in normal use - hidraw access is enough.

```bash
# Debian / Ubuntu (other distros: see docs/Requirements.md)
sudo apt install -y python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 gir1.2-notify-0.7
```

Distro-specific package names and troubleshooting: [`docs/Requirements.md`](docs/Requirements.md).

## 🌙 Auto lights-off on low battery

By default the tray watches the battery and, once it drops to **15 % or below**,
switches the headset lights off to save power - 15 % is exactly when the headset
starts beeping at you anyway. You get a desktop notification, and the action runs
once per crossing (it re-arms after the battery recovers 3 % above the threshold,
e.g. after recharging).

```bash
python3 ./jbl_quantum_810_tray.py --auto-lights-off 15  # default
python3 ./jbl_quantum_810_tray.py --auto-lights-off 20  # turn lights off earlier
python3 ./jbl_quantum_810_tray.py --auto-lights-off 0   # disable the feature
```

You can also bake the flag into your login service: `./install.sh --auto-lights-off 15`.
You can toggle the feature and adjust the threshold from 5 % to 25 % (5 % steps)
right inside the **Lighting Editor** window. Details: [`docs/Usage.md`](docs/Usage.md).

## 📞 In-call red lights

While a call app captures the microphone, the headset lights up **solid bright
red** and goes back to the previous color and lights state once the call ends.
On by default - toggle it (and pick the color / "lights only in calls") in the
**Lighting Editor**, or start with `--no-call-lights`:

```bash
python3 ./jbl_quantum_810_tray.py --no-call-lights                   # turn the feature off
python3 ./jbl_quantum_810_tray.py --call-lights-only                 # lights ONLY in calls
python3 ./jbl_quantum_810_tray.py --call-color ff8800                # other in-call color
```

- **Detection** is the audio stack itself (`pactl subscribe` + `pactl list
  source-outputs`, PulseAudio or PipeWire-pulse): Discord, Zoom, Teams, Slack,
  Signal, Telegram, … hold a capture stream for the whole call, even while
  self-muted. The built-in allowlist is `discord, zoom, teams, slack, signal,
  telegram, skype, mumble, teamspeak, ts3, jitsi, element, whatsapp`; replace it
  with `--call-apps NAME1,NAME2` (e.g. browsers for Meet/Discord web) or count
  any capture stream with `--call-any-mic`. Check what your apps report with
  `python3 tools/call_probe.py --watch`.
- **Restore**: the tray snapshots table + speed + mode + lights on/off at call
  start and restores them after a 5 s hangover (`--call-hangover`). A call turns
  the lights on even when they were off; `--call-lights-only` keeps them off
  while idle, `--call-lights-keep-off` never turns them on, and
  `--call-lights-min-battery PERCENT` skips the red at low battery. The
  low-battery auto lights-off always wins over the in-call color, and a manual
  lights-off during a call is respected.
- **Limit**: the 810 has no color read-back, so restoring works from the
  in-session state - restarting the tray mid-call restores the session default.

Details: [`docs/RGB_Lighting.md`](docs/RGB_Lighting.md) and [`docs/Usage.md`](docs/Usage.md).

## 🎛️ Headset controls

These menu entries are on by default (start with `--no-controls` to hide them).
They change device state through HID feature reports:

| Control | Options |
|---------|---------|
| **ANC** | off -> on -> talk-through |
| **Lights** | on / off toggle |
| **Sidetone** | off / low / mid / high (greyed out while muted) |
| **Auto power off** | off / 30 min / 1 h / 2 h |
| **Lighting Editor…** | one window: presets, per-segment logo + ring color swatches, live preview, mode + speed, auto lights-off toggle + 5-25 % threshold, in-call lights toggle + color + "lights only in calls", serial footer, reset to factory |

The tray reads the current lights / sidetone / auto-power-off state back and marks it in
the menu. The RGB protocol was decoded from QuantumENGINE captures and verified live:
see [`docs/RGB_Lighting.md`](docs/RGB_Lighting.md) for the full guide, including the
**safe value ranges** - writing out-of-range lighting values can brick (permawedge)
the lighting MCU. Both tray and CLI hard-clamp every value, but read
[`docs/RGB_Safe_Ranges.md`](docs/RGB_Safe_Ranges.md) before writing your own tooling.

The `tools/jbl_rgb.py` CLI offers the same lighting controls from the shell
(see [`docs/Tools.md`](docs/Tools.md)).

## 📚 Documentation

| Document | What it covers |
|----------|----------------|
| [`docs/Usage.md`](docs/Usage.md) | Tray usage, all flags, auto lights-off, menu overview, notifications, history, env switches, install/uninstall |
| [`docs/Requirements.md`](docs/Requirements.md) | Package names per distro, optional CLI pip packages |
| [`docs/HID_Reports.md`](docs/HID_Reports.md) | Full Quantum 810 HID protocol map (event + feature reports) |
| [`docs/Battery_Pattern.md`](docs/Battery_Pattern.md) | Confirmed battery packet format (`0x08 <percent>`) |
| [`docs/RGB_Lighting.md`](docs/RGB_Lighting.md) | RGB lighting usage, recipes, CLI options |
| [`docs/RGB_Safe_Ranges.md`](docs/RGB_Safe_Ranges.md) | Safe value ranges + deadlock/bricking finding |
| [`docs/QE-Parity.md`](docs/QE-Parity.md) | QuantumENGINE parity: HID discipline, polling policy, test plan |
| [`docs/Tools.md`](docs/Tools.md) | Helper scripts in `tools/` (status reader, RGB CLI, protocol probe, ...) |
| [`docs/Troubleshooting.md`](docs/Troubleshooting.md) | Common errors and fixes |
| [`docs/Script_Updates.md`](docs/Script_Updates.md) | Changelog |

All docs (including the early reverse-engineering notes) are indexed in
[`docs/README.md`](docs/README.md).

## 🗂️ Project structure

- **`jbl_quantum_810_tray.py`** - the tray app (battery, notifications, controls, auto lights-off)
- **`install.sh` / `uninstall.sh`** - install/remove the login service (flags are baked in)
- **`setup_udev_rules.sh` / `check_permissions.sh`** - dongle permissions helper and verifier
- **`systemd/`, `autostart/`, `applications/`** - service unit and `.desktop` entries
- **`assets/`** - hand-editable SVG icons (tray badge template, menu icons, launcher icon) - see [`assets/README.md`](assets/README.md)
- **`tools/`** - analysis/debugging scripts (status reader, RGB CLI, protocol probe, captures)
- **`docs/`** - detailed documentation
- **`tests/`** - hardware-free tests: `python3 tests/test_qe_parity.py jbl_quantum_810_tray.py`
- **`jbl_battery_simple.py`** - small pyusb-based CLI battery monitor

## 🧪 Good to know

- **Supported dongle**: Quantum 810 `0ecb:2069` (HID interface 5).
- **How the battery is read**: once via HID feature report `0x49` at attach / headset
  power-on / PC wake, afterwards the headset's own `0x08` events keep it fresh. No timer
  polling, so the 2.4 GHz link (and your battery) stays quiet.
- **Notifications**: need libnotify or `notify-send`; without either the tray still runs
  and silently skips them.
- **Charging state is inferred**: the dongle has no charging flag over HID, so the
  tray reports charging from a rising battery trend (and `--` until a trend is visible).
- **History**: `~/.local/share/jbl-quantum-tray/history.csv` - delete it to reset the
  runtime estimate.
- **Stop the tray before using CLI tools**: it holds an advisory HID lock so two
  processes never interleave requests on the dongle (see [`docs/Tools.md`](docs/Tools.md)).
- **Controls vs. auto lights-off**: manual controls and the in-call lights are on by
  default (`--no-controls` / `--no-call-lights` turn them off, the in-call lights
  also in the Lighting Editor); the automatic lights-off at 15 % protects the
  remaining battery - disable it with `--auto-lights-off 0`.

## 🩺 Troubleshooting

Start with [`docs/Troubleshooting.md`](docs/Troubleshooting.md). If the tray shows no
reading, run `./check_permissions.sh`, make sure the dongle was replugged after installing
the udev rules, and check the tray log output for hidraw/pyusb errors.

## License

Scripts created for personal/educational use.  
No warranty, use at own risk.
