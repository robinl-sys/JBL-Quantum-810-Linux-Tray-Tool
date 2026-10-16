# JBL Quantum 810 Battery and Tool Tray (Linux)

> [!WARNING] 
> Attention Attention! This is AI Generated code and findings, use at own risk. 
> I am just putting together some personal tools for myself.
> This was one of my first RE Projects and a learning experience. The values used here
> Are tested safe and compared against the actual JBL Tool.

**Real** battery monitor for the JBL Quantum810 and Quantum810: shows the **battery % in the tray** and can start automatically at login via **`systemd --user`**.

Experimental controls for the JBL Quantum 810 (opt-in, **they change device state**):
- **RGB lighting** - logo + ring color (breathing-style effect) via the tray
  color picker/presets or the `tools/jbl_rgb.py` CLI (see "RGB lighting" below)
- **Cycle ANC** (off -> on -> talk-through)
- **Lights on/off** toggle
- **Sidetone level** (off/low/mid/high)
- **Auto power off** (off/30 min/1 h/2 h)

The confirmed battery pattern for this headset is:

```
[Report ID, Battery%]
08 1e => 30%
```

## What this project does

- **Tray/AppIndicator**: shows the battery % in the tray and updates automatically.
- **Reading**: hidraw first (works for both models), pyusb as fallback. On the Quantum 810 the battery is read once via HID feature report `0x49` at attach / headset power-on / PC wake, afterwards the headset's own `0x08` events keep it fresh (no timer polling - see `docs/QE_PARITY.md`).
- **Extra headset status (810)**: the tray and CLI also show **ANC state**, **mic mute**, the **game/chat dial position** and the device **part/serial number** - see `docs/HID_REPORTS.md`.
- **Controls (opt-in)**: with `jbl_quantum_810_tray.py --enable-controls` the tray menu can **cycle ANC**, **toggle the lights**, **set the sidetone** (radio items marking the level read back via `0x5c`), **set the auto power off** (radio items marking the timeout read back via `0x75`) and **set the lighting color** (logo + ring elements, breathing effect; "Lighting" submenu with a GTK color picker + presets) via HID feature reports (`0x46`/`0x4b`/`0x5d`/`0x75`/`0x4c`+`0x4d`) - see `docs/HID_REPORTS.md`.
- **Lights/sidetone/auto-power-off state**: the tray reads back and shows the current **lights state** (`0x4a`), **sidetone level** (`0x5c`) and **auto power off timeout** (`0x75`) in the menu/tooltip; the sidetone and auto-power-off submenus mark the active value.
- **Notifications**: desktop notifications on **low battery** (20/10/5%) and **dongle connect/disconnect**; mute notifications opt-in via `--notify-mute`; everything off with `--no-notifications`.
- **Battery history & estimate**: every percentage change is appended to `~/.local/share/jbl-quantum-tray/history.csv`; the tray computes the drain rate and shows an **estimated runtime left** in the menu/tooltip (needs ~5 minutes of data).
- **Permission helper**: `check_permissions.sh` verifies your hidraw access; `setup_udev_rules.sh` installs the udev rules (`uaccess` + `0666` — no plugdev group or usermod needed).
- **Login service**: installs as `systemd --user` (no need for root to run the app).
- **Tools and docs**: analysis scripts and documentation were organized into folders.
- **Tested desktop compatibility**: It has been tested on latest KDE Plasma 67 and Gnome.

## Project structure

- **`jbl_quantum_810_tray.py`**: tray app (main)
- **`jbl_battery_simple.py`**: CLI battery monitor (pyusb)
- **`check_permissions.sh`**: verifies device access, udev rules and Python libraries
- **`setup_udev_rules.sh`**: installs the udev rules (no plugdev group needed)
- **`install.sh` / `uninstall.sh`**: installs/removes as a login service Use --enable-controls flag to enable experimental control features.
- **`systemd/`**: `systemd --user` unit file
- **`autostart/`**: alternative login autostart via `.desktop`
- **`applications/`**: launcher `.desktop` entry (appears in the desktop application menu, e.g. KDE Kickoff)
- **`icons/`**: scalable SVG launcher icon (the tray icon is generated from the same design, see below)
- **`tools/`**: auxiliary/experimental capture/analysis scripts
- **`docs/`**: detailed documentation (permissions, troubleshooting, QuantumENGINE parity notes, etc.)
- **`tests/`**: hardware-free tests (`python3 tests/test_qe_parity.py jbl_quantum_810_tray.py`)
- **`JBL_QE_RE/`**: QuantumENGINE reverse-engineering handover, patch and raw artifacts

## Battery Pattern (confirmed)

- **Byte 0**: Report ID = `0x08`
- **Byte 1**: battery in % (0–100)
- Targets the Quantum 810 dongle (`0ecb:2069`). The tray reads the battery directly via HID feature report `0x49` once at attach / power-on / wake; afterwards `0x08` events carry the level (event-driven, no polling timers).
- **Mute indicator**: driven by `0x06` mic on/off events (`0x2f` is only a toggle/release marker).

Details: `docs/BATTERY_PATTERN.md` and the full protocol map in `docs/HID_REPORTS.md`.

## Quick Start

### 1) Check permissions

```bash
./check_permissions.sh
```

### 2) Set up permissions (recommended)

```bash
sudo ./setup_udev_rules.sh
# Then disconnect and reconnect the USB dongle
```

### 3) Run the tray

```bash
python3 ./jbl_quantum_810_tray.py
```

If you just want to test the reading (CLI), use:

```bash
python3 ./tools/jbl_battery_auto.py
# or the pyusb-based script (needs `pip3 install pyusb`):
sudo python3 ./jbl_battery_simple.py
```

## Requirements

### Python dependencies (CLI only)

The tray itself needs no pip packages on the Quantum 810 — it reads via hidraw.
pyusb/hidapi are only needed by the CLI scripts:

```bash
pip3 install pyusb --user
# or
pip3 install hidapi --user
```

### Requirements (Tray / AppIndicator)

For the tray, installation is via system packages (not via pip):

```bash
# Debian/Ubuntu:
sudo apt install -y python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1
# (on some distros it may be: gir1.2-appindicator3-0.1)

# Fedora:
sudo dnf install -y python3-gobject gtk3 libayatana-appindicator-gtk3

# RHEL / CentOS Stream / Rocky / AlmaLinux (the last via EPEL):
sudo dnf install -y epel-release
sudo dnf install -y python3-gobject gtk3 libayatana-appindicator-gtk3

# Arch
sudo pacman -Syu python-gobject gtk3 libayatana-appindicator

```

## Tray (AppIndicator) - How to use

### Run manually

The tray icon itself shows the battery % (drawn into the icon, since some
desktops like GNOME hide indicator labels): the percentage as large digits
above a battery whose fill tracks the level (green >= 50 %, amber 20-49 %,
red < 20 %). It is a generated SVG, **light/dark aware**: the outline/digits
are light on dark panels and dark on light panels (detected from the GNOME
`color-scheme`, else the KDE `kdeglobals` window colour, else the GTK theme
name; re-checked every 30 s; unknown = dark). Set `JBL_TRAY_PNG_ICON=1` to use
the older PNG badge (percentage + "JBL" tag) if your panel renders SVG paths
badly. The icon always shows the battery — it never turns
into a mute symbol (mic mute is shown in the tooltip/menu and the text label
instead). The tray menu also shows `Battery: 45%`. On KDE Plasma, hovering the
icon shows the full status in the tooltip:

```bash
python3 ./jbl_quantum_810_tray.py
# Default: a generated SVG with percentage + level bar. To use the
# desktop's native themed battery icons instead (no percentage drawn in):
python3 ./jbl_quantum_810_tray.py --no-numeric-icon
```

Useful options:

```bash
python3 ./jbl_quantum_810_tray.py --refresh 1.0
python3 ./jbl_quantum_810_tray.py --prefer-hidraw  # recommended for the Quantum 810
python3 ./jbl_quantum_810_tray.py --no-notifications  # disable desktop notifications
python3 ./jbl_quantum_810_tray.py --notify-mute      # also notify on mute changes
python3 ./jbl_quantum_810_tray.py --enable-controls  # menu controls: ANC/lights/sidetone/RGB
```

## Installation (recommended) — starts with the system (login)

Installs as a **`systemd --user` service** when systemd is available; on systems **without systemd** it automatically falls back to an **XDG autostart entry** (`~/.config/autostart`). Any arguments are baked into the launcher and apply to every launch (service, autostart and manual runs):

```bash
chmod +x ./install.sh
./install.sh --enable-controls   # controls: ANC, lights, sidetone, RGB lighting
# add more tray flags if you want, e.g. --notify-mute
```

To change the flags later, re-run the installer. To remove:

```bash
chmod +x ./uninstall.sh
./uninstall.sh
```

## RGB lighting (experimental)

The Quantum 810's lighting (logo + earcup ring) can be controlled from Linux
via HID feature reports (`0x4c`/`0x4d` color table + `0x4b` commit). The
protocol was decoded from QuantumENGINE USB captures and verified live on a
Quantum 810 - full protocol map: `docs/HID_REPORTS.md` ("Lighting (RGB)").
The tray's lighting write is tunable via `--lighting-delay` /
`--lighting-reset-segments` (see the "Lighting" options below).

Verified behavior:

- A solid color is written as **5 identical segments per element** and renders
  as a **breathing-style pulse**. Each element (logo / ring) can be colored
  independently, and each of the 5 segments can take its own color (the
  factory table itself uses a magenta accent on one segment). The **mode**
  (Breathing/Glitch/Solid/Wave) and **speed** (0.5x/1x/1.5x/2x) are separate
  selectors - see "Lighting" below.
- Lighting SETs are ignored unless the dongle is **armed** first (the
  QuantumENGINE connect-time GET round - both the tray and the CLI do this
  automatically). The armed state persists for several minutes.
- **Tray** (QuantumENGINE recipe, verified live): per element one `0x4c`
  header + n x `0x4d` frames, then a **single `0x4b 01`** commit - no clear
  pass, no `4b 00` flick, no read-back loop (~13 reports instead of ~26-40),
  bursts at least 1 s apart, and the whole burst holds the HID lock. Set
  `JBL_TRAY_LEGACY_LIGHTING=1` to restore the old clear pass + off->on flick.
- **CLI** (`tools/jbl_rgb.py`) still uses the older two-pass write with the
  off->on flick; it is an experiment tool and does not share the tray's recipe.
- There is **no read-back** for the color table; colors persist until
  overwritten. `--default` replays the factory teal table (`33 ff cc`),
  QuantumENGINE on Windows can always restore them.

In the tray (with `--enable-controls`): menu -> **Lighting** -> **Solid color…**
(both elements), the presets **Red / Green / Blue / White / Teal (factory)**,
**Logo color…** / **Ring color…** (set one element independently),
**Custom (segments)…** (a 2×5 grid of color swatches - logo/ring × 5 segments),
**Speed** (0.5x/1x/1.5x - the 2x strobe value is omitted), **Mode**
(Breathing/Glitch/Solid/Wave - "Solid" greys out Speed) or **Reset to factory**.

CLI (`tools/jbl_rgb.py`):

```bash
python3 tools/jbl_rgb.py --status                  # read-only probe
python3 tools/jbl_rgb.py --solid ff0000 --lights on          # red, breathing effect
python3 tools/jbl_rgb.py --solid 00ffcc --element logo       # only the logo
python3 tools/jbl_rgb.py --solid ff8800 --speed 0x32 --mode 0x05  # tempo/M-byte experiments
python3 tools/jbl_rgb.py --logo ff0000 --ring 0000ff         # different color per element
python3 tools/jbl_rgb.py --segments-colors ff0000,00ff00,0000ff,ffffff,000000  # per segment
python3 tools/jbl_rgb.py --segments-colors ff0000,00ff00 --element ring  # ring only, 2 segments
python3 tools/jbl_rgb.py --default --lights off    # factory teal + lights off
python3 tools/jbl_rgb.py --raw "4c 00 64 05;4d 00 00 ff 00 00 02 00"  # raw feature reports
```

Options: `--element logo|ring|both` (verified: element 0 = logo, 1 = ring),
`--logo RRGGBB` / `--ring RRGGBB` (solid color for one element; combine both
for different colors), `--segments-colors C1,C2,...` (per-segment colors,
1–5 entries, applied to `--element`), `--reset-segments N` (clearing pass
before the final table, default 5; 0 disables - wipes stale colors of earlier
writes), `--segments N` (final table segments per element, default 5 =
QuantumENGINE-exact), `--speed` (0x4c tempo/speed byte, default `0x64`),
`--mode` (0x4d mode byte: Wave=0x02 Breathing=0x00 Glitch=0x03 Solid=0x01,
default `0x02` logo / `0x05` ring), `--delay SEC`
(pause between SETs, default 0.02 s - dropped-write guard), `--lights
on|off|keep` (state after the write, default `keep`) and `--listen SEC`
(seconds to listen for `0x07` ACK events after a write).

> ### ⚠️ RGB value ranges - do NOT exceed these (can brick (permawedge) the lighting)
>
> From the original QuantumENGINE USB capture (`pcaps/`), the only values the
> software ever sends are:
>
> | Field | Safe range |
> |-------|------------|
> | `0x4c` segment count | **1–5** (never more than 5) |
> | `0x4c` speed byte | **`0x28`/`0x32`/`0x3c`/`0x46`/`0x4b`/`0x50`/`0x64`** (`0x19` = 2x excluded) |
> | `0x4d` frame index | **0–4** |
> | `0x4d` last byte | **0–8** (per-segment parameter, not `index*2`) |
> | `0x4d` M byte | **`0x00`–`0x06`** |
>
> Writing outside these ranges (e.g. a segment count of 16 or 32) **deadlocks
> the lighting MCU into a strobe** and is **not** recoverable by factory reset
> or a normal power-off - the lighting ignores all further writes, even from
> QuantumENGINE, and a firmware update may fail to complete. The CLI and tray
> now **hard-clamp every value** to these ranges to make this impossible.
> Full details and recovery notes: `docs/RGB_SAFE_RANGES.md`.

## Tools (helper scripts)

The scripts below live in `tools/` and are useful for analysis/debugging.
**Stop the tray first**: the tray holds an advisory lock
(`$XDG_RUNTIME_DIR/jbl-quantum-hid.lock`) and `jbl_status.py`, `jbl_rgb.py`,
`jbl_status_probe.py`, `jbl_battery_capture.py` and `jbl_battery_force.py`
refuse to run while it is held, because two processes interleaving HID
requests is a suspected cause of headset restarts. Override with
`JBL_TOOLS_FORCE=1`.

- `tools/jbl_status.py`: **full status reader** (battery, ANC, mic, game/chat mix, serial) with `--json`, `--watch` and control flags (`--set-anc`, `--set-lights`, `--set-sidetone`)
- `tools/jbl_rgb.py`: **RGB lighting CLI** - `--status` (read-only probe), `--solid RRGGBB [--element logo|ring|both]`, `--logo RRGGBB` / `--ring RRGGBB` (per-element solid, combinable), `--segments-colors C1,C2,...` (per-segment colors), `--default` (factory teal table), `--raw` hex sequences, `--reset-segments N` + `--segments N` (two-pass write: clear table, then QuantumENGINE-exact 5-segment table), `--speed`/`--mode` (0x4c tempo / 0x4d M-byte overrides), `--delay SEC` (dropped-write guard), `--lights on|off|keep`, `--listen SEC`; performs the arming GET round automatically
- `tools/jbl_status_probe.py`: **live protocol probe** (`--monitor` decodes event packets, `--features` watches feature reports, `--scan` sweeps all report IDs, `--correlate` guides you through verifying each action)
- `tools/jbl_battery_auto.py`: auto-detects the dongle (810) and monitors the battery
- `tools/jbl_battery_hidraw.py`: full dump/analysis (has `--log`)
- `tools/jbl_battery_monitor.py`: alternative via pyusb
- `tools/jbl_battery_hidapi.py`: alternative via hidapi
- `tools/jbl_battery_capture.py`: capture on connect/disconnect
- `tools/jbl_battery_force.py`: brute force/experimental
- `tools/find_hidraw.py`: finds the `/dev/hidrawX`

## Notes

- **IDs**: Quantum 810 `0ecb:2069`
- **HID**: interface 5, IN endpoint (used by the `pyusb` method)
- **Status polling updates**: the tray reads the battery once on attach/power-on/wake and then relies on the headset's `0x08` events (no timer polling; `JBL_TRAY_LEGACY_POLLING=1` brings back the old 60 s / 5 s / 300 s safety-net polls). Human note: This excessive polling makes the battery drain very fast so just keep this turned off. I think this is an artifact of the pcap- and RE-less guesswork I started this project with.
- **Mute**: via `0x06` mic on/off events.
- **Controls**: ANC/lights/sidetone/auto-power-off commands change device state; in the tray they are only active with `--enable-controls`, in the CLI only via the explicit `--set-*` flags.
- **Notifications**: need libnotify (`gir1.2-notify-0.7` on Debian/Ubuntu, `libnotify` on Fedora) or the `notify-send` CLI; without either, the tray silently skips notifications.
- **History**: the battery log lives in `~/.local/share/jbl-quantum-tray/history.csv` (one row per percentage change); delete it to reset the drain-rate estimate.
- **hidraw safety**: never run a pyusb session against the vendor interface while the hidraw node exists — claiming the interface removes the hidraw node until the dongle is replugged (the tray now avoids this, but the older CLI tools can still trigger it).
- **Event-driven, one request in flight**: modelled on QuantumENGINE (decompiled): every SET/GET is serialised under one lock, GETs are 2 bytes (13 for `0x51`), one GET round runs on headset power-on (`0x09 01`/`0x03`, +100 ms) and on PC wake (logind `PrepareForSleep`), never on a timer. Excessive polling kept the 2.4 GHz link busy and visibly drained the headset battery in early versions. Details, env switches and test plan: `docs/QE_PARITY.md`.
- **Auto power off**: the `0x75` value is logged on every GET round (`GET 0x75 auto power off: …`) so an idle shutdown can be told apart from a crash.
- **Permissions**: run `sudo ./setup_udev_rules.sh` once — it installs rules with `uaccess` + `0666`, so no plugdev group or usermod is needed. Then replug the dongle.

## Troubleshooting

See:

- `docs/TROUBLESHOOTING.md`
- `docs/INSTRUCTIONS.md`

## License

Scripts created for personal/educational use.
No warranty, use at own risk.

