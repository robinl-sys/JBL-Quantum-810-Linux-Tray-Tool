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
python3 ./jbl_quantum_810_tray.py --no-controls      # hide the menu controls (on by default)
python3 ./jbl_quantum_810_tray.py --no-call-lights   # no red lights during calls (on by default)
python3 ./jbl_quantum_810_tray.py --auto-lights-off 15  # auto lights-off threshold (default 15, 0 disables)
```

| Flag | Meaning |
|------|---------|
| `--refresh SEC` | Refresh interval in seconds (default `1.0`). |
| `--prefer-hidraw` | Prefer hidraw first (recommended for the Quantum 810). |
| `--prefer-pyusb` | Compat flag (default order already prefers hidraw on the 810). |
| `--numeric-icon` / `--no-numeric-icon` | Custom SVG badge with the percentage (default) / native themed battery icon. |
| `--no-controls` | Hide the menu controls (ANC cycle, lights toggle, sidetone, auto power off, Lighting Editor). They are **on by default**; `--enable-controls` is kept as a compat no-op. |
| `--auto-lights-off PERCENT` | Automatically turn the lights off once when the battery drops to `PERCENT` or below (default `15`, `0` disables). Independent of the menu controls. |
| `--no-call-lights` | Disable the in-call lights (red lights while a call app captures the microphone). They are **on by default** and toggleable at runtime in the Lighting Editor; `--call-lights` is kept as a compat no-op. See "In-call lights" below. |
| `--call-color RRGGBB` | In-call light color (default `ff0000` = bright red). |
| `--call-apps PATTERNS` | Comma-separated app-name substrings that count as a call; replaces the built-in allowlist (`discord, zoom, teams, slack, signal, telegram, skype, mumble, teamspeak, ts3, jitsi, element, whatsapp`). |
| `--call-any-mic` | Count any app capturing the microphone as a call (`--call-apps` is then ignored). |
| `--call-hangover SEC` | Seconds to wait after the last call capture stream disappears before restoring (default `5`). |
| `--call-lights-only` | Keep the lights off while idle; only turn them on (in the in-call color) during a call. A manual lights-on while idle is respected until the next call ends. |
| `--call-lights-keep-off` | Never turn the lights on for a call - only recolor red when they happen to be on (strict power saving). |
| `--call-lights-min-battery PERCENT` | Do not light the in-call color at or below `PERCENT` battery (default `0` = no guard). |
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
- Changes device state via feature report `0x4b` (independent of the menu
  controls); set `--auto-lights-off 0` to disable it.

## In-call lights (Discord / Zoom / Teams / Slack / ...)

The headset shows a **solid bright red** (both elements, `--call-color`,
default `ff0000`, mode `Solid`) while a call is in progress and goes back to
the previous color, speed, mode **and lights on/off state** when the call ends.
**On by default** - toggle it (plus the color and "lights only in calls") in
the Lighting Editor, or use `--no-call-lights` / the flags below.

```bash
python3 ./jbl_quantum_810_tray.py --no-call-lights                 # turn the feature off
python3 ./jbl_quantum_810_tray.py --call-lights-only               # lights ONLY in calls
python3 ./jbl_quantum_810_tray.py --call-any-mic                   # any mic capture counts
python3 ./jbl_quantum_810_tray.py --call-apps discord,zoom,brave   # custom allowlist
```

### How a call is detected

The audio stack, not the app: `pactl subscribe` (event-driven) plus
`pactl list source-outputs` (PulseAudio or PipeWire-pulse - both installed with
the desktop audio stack, no pip packages). Every call app holds a microphone
capture stream for the whole call, even while self-muted:

- `Corked: yes` streams (opened but paused, e.g. a page that released the mic)
  are ignored, as is a `State:` that is not `RUNNING`.
- The allowlist (case-insensitive substrings) is matched against
  `application.name`, `application.process.binary`, `media.name`, `media.role`,
  `node.name`, `node.description` and `client.name`:
  `discord, zoom, teams, slack, signal, telegram, skype, mumble, teamspeak, ts3,
  jitsi, element, whatsapp`. Browsers are **not** in the list (a browser tab
  capturing audio is not necessarily a call): add them with `--call-apps` for
  Meet / Discord web / Teams web, or use `--call-any-mic`.
- Not sure what your apps report? `python3 tools/call_probe.py --watch` prints
  every live capture stream with the parsed names and whether it would count -
  the tray and the probe share the same parser/allowlist code.
- If `pactl` is missing the feature logs one line and stays off; if
  `pactl subscribe` is unavailable it falls back to polling every 3 s; a PipeWire
  restart re-subscribes automatically.

### Restore and priority rules

- The tray snapshots table + speed + mode + lights on/off at call start.
- A call turns the lights **on** even when they were off (manual off or the
  low-battery auto lights-off).
- After the last call stream disappears the restore runs after the **hangover**
  (`--call-hangover`, default 5 s) so a Discord reconnect / device switch does
  not flicker the lights.
- `--call-lights-only`: the lights stay off while idle (one-shot at startup,
  then only call transitions; a manual "Lights: turn on" while idle is respected
  until the next call ends).
- `--call-lights-keep-off`: never turns the lights on for a call.
- `--call-lights-min-battery PERCENT`: skips the in-call color at/below the level.
- A manual lights-off **during** a call yields the in-call color for that call;
  the restore at the end keeps the lights off.
- The low-battery auto lights-off (`--auto-lights-off`) always wins: if it fires
  during a call the in-call color is dropped and stays off after the call.
- A Lighting Editor edit during a call only updates the restore target (the
  in-call color stays until the call ends).
- After a headset power cycle / dongle re-attach the in-call color is re-applied
  with the next state refresh round.
- The Advanced submenu shows `Call lights: enabled (idle)` /
  `only in calls (idle)` / `red (Discord)` / `suppressed (Discord)` when the
  feature is on.

**Caveats**: the 810 has no color read-back, so the restore uses the in-session
state - restarting the tray mid-call restores the session default (factory
table) at call end. The lighting burst takes ~0.5 s plus the >= 1 s burst gap
(and the arming GET round if the 60 s arm TTL expired), so red appears within
~1-2 s of joining the call.

## Menu overview

### Quick popup (click the tray icon)

Only what you check from time to time, plus the two most-used quick actions:

```text
Battery: 45%                  (no last-check age here - that's in Advanced)
Charging: yes (inferred)      (inferred from the battery trend, see below)
Game/Chat: balanced (8/16)
Microphone: on
────────────
Cycle ANC (off -> on -> talk-through)    [hidden with --no-controls]
Lights: turn off / turn on               [hidden with --no-controls]
────────────
Advanced ▸
Quit
```

Without the controls (`--no-controls`) the two quick action rows are omitted.

### Advanced submenu (QuantumENGINE-style)

- **Status rows** (disabled info items; no duplicates of the quick popup's
  battery / charging / mic / game-chat rows, and no serial - that lives in the
  Lighting Editor): `Last update: 3s ago`, `Est. remaining: ...`, `ANC`,
  `Lights`, `Sidetone`, `Auto power off`, `Auto lights off` (plus
  `Call lights: ...` while the in-call lights are enabled). While charging the
  estimate row stays `Est. remaining: --` (charging is only shown in the quick
  popup, never in Advanced).
- **Audio** (menu controls): **Cycle ANC** + **Sidetone** radio group
  (off/low/mid/high; read back via `0x5c`, greyed out while muted)
- **Lighting Editor…** (menu controls): opens the Lighting Editor window
  (see below)
- **Power** (menu controls): **Auto power off** radio group
  (off/30 min/1 h/2 h; read back via `0x75`)
- **Refresh now**

### Lighting Editor window

Advanced -> **Lighting Editor…** opens one clean, non-modal window with the
whole lighting setup (no nested submenus):

- **Presets** - Red / Green / Blue / White / Teal (factory) plus **Custom
  color…** (one color for logo and ring)
- **Logo / Ring** - five color swatches per element (the per-segment custom
  editor); clicking a swatch opens the GTK color chooser; **All segments…**
  sets one color for a whole element
- **Preview** - a small ring + logo drawing that updates live from the swatches
  (skipped quietly if the GTK cairo bridge is unavailable)
- **Effect** - Mode radios (Default / Breathing / Glitch / Solid / Wave) and
  Speed radios (0.5x / 1x / 1.5x; greyed out while Solid is selected)
- **Auto lights off** - checkbox **Turn lights off on low battery** plus a
  **Below ... %** slider (5-25 % in 5 % steps, shown next to the slider).
  Unchecking disables the feature (`lights_off_threshold = 0`) and greys out
  the slider; re-checking restores the remembered threshold. Changes apply
  immediately for this session and refresh the `Auto lights off` row in the
  Advanced menu; **Reset to factory** does not touch these settings. For a
  persistent value pass `--auto-lights-off PERCENT` / re-run the installer
  (the slider covers 5-25 %, the CLI still accepts any 0-100 value, 0 = off).
- **In-call lights** - checkbox **Red lights while Discord/Zoom/... is in a
  call** (runtime toggle for the in-call lights: enabling starts the
  capture-stream watch, disabling stops it and restores the previous lighting
  right away if a call is showing the in-call color), an **In-call color**
  swatch (default bright red; a change during a live call is applied
  immediately) and the checkbox **Lights only in calls (off while idle)**
  (`--call-lights-only`; re-arms the one-shot idle lights-off on the next tick).
  The color and only-in-calls widgets are greyed out while the feature is
  unchecked. Session-only, like the auto lights-off toggle - pass `--no-call-lights`
  / `--call-color RRGGBB` / `--call-lights-only` (or bake them with the
  installer) for persistent values.
- **Serial footer** - bottom-left shows `Serial: <part/serial>` (moves in from
  the Advanced menu; `Serial: --` until the serial has been read, updated live
  when it arrives)
- **Reset to factory** (teal table + 0.5x + Default) and **Close**

The window uses `assets/app-icon.svg` as its icon (`GdkPixbuf` +
`set_icon`/`set_default_icon`, with `set_icon_from_file` and the installed
`jbl-quantum810-tray` theme icon as fallbacks); the app also sets
`prgname`/`program_class` to `jbl-quantum810-tray` so Wayland/X11 match the
installed desktop entry and show the JBL icon instead of the default one.

Changes are staged and **live-applied** after a short debounce (~350 ms)
through the same coalescing lighting worker as before (safe clamps, >= 1 s
between bursts). Closing flushes a pending change. The window is
single-instance: choosing **Lighting Editor…** again presents the open window.
Details: `docs/RGB_Lighting.md`.

### Charging status

The dongle does not expose a charging flag over HID (verified, see
`docs/HID_Reports.md`), so the quick popup infers it from the battery trend:

- `Charging: yes (inferred)` - the battery percentage is rising
- `Charging: no (inferred)` - the battery percentage is falling
- `Charging: --` - not enough data / no clear trend yet

The inference uses the last 15 minutes of readings as a quick signal and the
30-minute regression slope (also used for the runtime estimate) when available.

### Menu icons and `assets/`

The quick popup rows use small SVG icons from `assets/icons/` and the tray
badge is generated from the hand-editable template `assets/tray-badge.svg`.
Edit them freely - see `assets/README.md`. Missing icons/assets are skipped
gracefully (the menu still works, just without icons). Set
`JBL_TRAY_ASSETS_DIR=/path/to/assets` to load icons from another folder.

## Installation (recommended) — starts with the system (login)

Installs as a **`systemd --user` service** when systemd is available; on
systems **without systemd** it automatically falls back to an **XDG autostart
entry** (`~/.config/autostart`). Any arguments are baked into the launcher and
apply to every launch (service, autostart and manual runs):

```bash
chmod +x ./install.sh
./install.sh                      # defaults: controls + in-call lights + auto lights-off
./install.sh --no-controls --no-call-lights   # minimal: battery tray only
# add more tray flags if you want, e.g. --call-lights-only or --auto-lights-off 20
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
| `JBL_TRAY_ASSETS_DIR=/path` | Load the SVG assets (tray badge template, menu icons) from this folder instead of `assets/` next to the script. |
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

