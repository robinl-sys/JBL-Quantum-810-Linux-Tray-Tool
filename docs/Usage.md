# Usage & Options

Everything technical about running the tray, the CLI flags, the autostart
installer and the environment switches lives here. The frontpage only shows
the quick start.

## Run the tray

The tray icon shows the battery % (drawn into the icon, since some desktops
like GNOME hide indicator labels): the percentage as large digits above a
battery whose fill tracks the level (green >= 50 %, amber 20-49 %, red < 20 %).
It is a generated SVG, **light/dark aware**: the outline/digits are light on
dark panels and dark on light panels (detected from the GNOME `color-scheme`,
else the KDE `kdeglobals` window colour, else the GTK theme name; re-checked
every 30 s; unknown = dark). Set `JBL_TRAY_PNG_ICON=1` to use the older PNG
badge (percentage + "JBL" tag) if your panel renders SVG paths badly.

The icon always shows the battery - it never turns into a mute symbol (mic
mute is shown in the tooltip/menu and the text label instead). The tray menu
also shows `Battery: 45%`. On KDE Plasma, hovering the icon shows the full
status in the tooltip.

```bash
python3 ./jbl_quantum_810_tray.py
# Default: a generated SVG with percentage + level bar. To use the
# desktop's native themed battery icons instead (no percentage drawn in):
python3 ./jbl_quantum_810_tray.py --no-numeric-icon
```

## Tray options

```bash
python3 ./jbl_quantum_810_tray.py --refresh 1.0
python3 ./jbl_quantum_810_tray.py --prefer-hidraw  # recommended for the Quantum 810
python3 ./jbl_quantum_810_tray.py --no-notifications  # disable desktop notifications
python3 ./jbl_quantum_810_tray.py --notify-mute      # also notify on mute changes
python3 ./jbl_quantum_810_tray.py --enable-controls  # menu controls: ANC/lights/sidetone/RGB
python3 ./jbl_quantum_810_tray.py --auto-lights-off 15  # auto lights-off threshold (default 15, 0 disables)
```

| Flag | Meaning |
|------|---------|
| `--refresh SEC` | Refresh interval in seconds (default `1.0`). |
| `--prefer-hidraw` | Prefer hidraw first (recommended for the Quantum 810). |
| `--prefer-pyusb` | Compat flag (default order already prefers hidraw on the 810). |
| `--numeric-icon` / `--no-numeric-icon` | Custom SVG badge with the percentage (default) / native themed battery icon. |
| `--enable-controls` | Add the manual state-changing controls to the menu (ANC cycle, lights toggle, sidetone, auto power off, RGB lighting). |
| `--auto-lights-off PERCENT` | Automatically turn the lights off once when the battery drops to `PERCENT` or below (default `15`, `0` disables). Independent of `--enable-controls`. |
| `--lighting-delay SEC` | Pause between lighting SET reports (default `0.01`). Raise it if color mixing reappears, lower it for snappier changes. |
| `--lighting-reset-segments N` | Lighting clearing pass: segments per element before the final 5-segment table (default `5`, clamped 1..5, `0` disables). Never send more than 5 - higher counts wedge the lighting MCU. |
| `--no-notifications` | Disable desktop notifications (low battery, dongle connect/disconnect, auto lights-off). |
| `--notify-mute` | Also send a desktop notification on every mute change. |

## Automatic lights-off on low battery

With `--auto-lights-off PERCENT` (default **15 %**) the tray turns the headset
lights off (feature report `0x4b 00`) once when the battery drops to the
threshold or below, to save power. 15 % is the default because that is when
the headset itself starts emitting warning sounds. A desktop notification
reports the action (`Battery is at 14% (auto lights-off threshold 15%).`).

- Fires **once per downward crossing**; if you switch the lights back on
  manually while still below the threshold, the tray does not fight you.
- Re-arms once the battery recovers 3 % above the threshold
  (`LIGHTS_OFF_REARM_MARGIN`), mirroring the low-battery notifications - after
  a recharge cycle it fires again.
- The current threshold is shown in the menu (`Auto lights off: at 15%`) and
  in the tooltip (`Auto lights off: disabled` with `0`).
- If a lighting color write is in flight, it is aborted first so its
  lights-on commit cannot override the lights-off.
- On a failed send the tray retries on the next tick instead of giving up.
- Works **without** `--enable-controls` (it changes device state via feature
  report `0x4b`); set `--auto-lights-off 0` to disable it.

## Menu overview (with `--enable-controls`)

- **Cycle ANC** (off -> on -> talk-through), **Lights on/off** toggle
- **Sidetone** radio group (off/low/mid/high; read back via `0x5c`, greyed out while muted)
- **Auto power off** radio group (off/30 min/1 h/2 h; read back via `0x75`)
- **Lighting** submenu: solid color picker, presets (Red/Green/Blue/White/Teal),
  per-element (`Logo color...`, `Ring color...`), custom 2x5 segment editor,
  Speed (0.5x/1x/1.5x), Mode (Breathing/Glitch/Solid/Wave), Reset to factory.
  See `docs/RGB_Lighting.md`.

Info rows (always shown when read back): `Battery`, `Est. remaining`, `ANC`,
`Microphone`, `Game/Chat`, `Lights`, `Sidetone`, `Auto power off`,
`Auto lights off`, `Serial`, plus **Refresh now** and **Quit**.

## Installation (recommended) — starts with the system (login)

Installs as a **`systemd --user` service** when systemd is available; on
systems **without systemd** it automatically falls back to an **XDG autostart
entry** (`~/.config/autostart`). Any arguments are baked into the launcher and
apply to every launch (service, autostart and manual runs):

```bash
chmod +x ./install.sh
./install.sh --enable-controls   # controls: ANC, lights, sidetone, RGB lighting
# add more tray flags if you want, e.g. --notify-mute or --auto-lights-off 20
```

To change the flags later, re-run the installer. To remove:

```bash
chmod +x ./uninstall.sh
./uninstall.sh
```

## Notifications

- Low battery at 20 % / 10 % / 5 % (re-arms 3 % above each threshold) and
  auto lights-off at the configured threshold.
- Dongle connect / disconnect.
- Mic mute changes only with `--notify-mute`.
- Disable everything with `--no-notifications`.

They need libnotify (`gir1.2-notify-0.7` on Debian/Ubuntu, `libnotify` on
Fedora) or the `notify-send` CLI; without either, the tray silently skips
notifications.

## Battery history & runtime estimate

Every percentage change is appended to `~/.local/share/jbl-quantum-tray/history.csv`;
the tray computes the drain rate and shows an **estimated runtime left** in
the menu/tooltip (needs ~5 minutes of data). Delete the file to reset the
estimate.

## Environment switches (advanced / legacy)

| Variable | Effect |
|----------|--------|
| `JBL_TRAY_PNG_ICON=1` | Use the older PNG badge instead of the generated SVG. |
| `JBL_TRAY_LEGACY_POLLING=1` | Bring back the old 60 s / 5 s / 300 s safety-net polls. **Drains the battery fast** - the headset's own events keep the state fresh; keep this off. |
| `JBL_TRAY_LEGACY_LIGHTING=1` | Restore the old lighting clear pass + off->on flick recipe. |
| `JBL_TOOLS_FORCE=1` | Let CLI tools run while the tray holds the HID lock (not recommended). |

## Protocol notes

- **IDs**: Quantum 810 dongle `0ecb:2069`, HID interface 5, IN endpoint.
- **Battery**: read once via HID feature report `0x49` at attach / headset
  power-on / PC wake; afterwards the headset's own `0x08` event packets
  (`[0x08, percent]`) keep it fresh - no timer polling.
- **Mute**: via `0x06` mic on/off events (`0x2f` is only a toggle/release marker).
- **Controls**: ANC `0x46`, lights `0x4b` (read-back `0x4a`), sidetone `0x5d`
  (read-back `0x5c`), auto power off `0x75`, lighting table `0x4c`/`0x4d`.
- **Event-driven, one request in flight**: modelled on QuantumENGINE
  (decompiled): every SET/GET is serialised under one lock, GETs are 2 bytes
  (13 for `0x51`), one GET round runs on headset power-on (`0x09 01`/`0x03`,
  +100 ms) and on PC wake (logind `PrepareForSleep`), never on a timer.
  Details and test plan: `docs/QE-Parity.md`.
- **hidraw safety**: never run a pyusb session against the vendor interface
  while the hidraw node exists - claiming the interface removes the hidraw
  node until the dongle is replugged (the tray avoids this, but older CLI
  tools can still trigger it).
- **Auto power off**: the `0x75` value is logged on every GET round
  (`GET 0x75 auto power off: ...`) so an idle shutdown can be told apart from
  a crash.

Full protocol map: `docs/HID_Reports.md`.

