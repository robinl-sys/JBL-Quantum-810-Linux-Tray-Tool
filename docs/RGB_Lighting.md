# RGB Lighting (experimental)

The Quantum 810's lighting (logo + earcup ring) can be controlled from Linux
via HID feature reports (`0x4c`/`0x4d` color table + `0x4b` commit). The
protocol was decoded from QuantumENGINE USB captures and verified live on a
Quantum 810 - full protocol map: `docs/HID_Reports.md` ("Lighting (RGB)").
The tray's lighting write is tunable via `--lighting-delay` /
`--lighting-reset-segments` (see `docs/Usage.md`).

## Verified behavior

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

## Tray controls (on by default; `--no-controls` hides them)

Advanced -> **Lighting Editor…** opens the Lighting Editor window - one
non-modal window with the whole setup:

- **Presets**: Red / Green / Blue / White / Teal (factory) + **Custom color…**
  (one color for both elements)
- **Logo / Ring**: five color swatches per element (the per-segment custom
  editor; click a swatch for the GTK color chooser) + **All segments…** per
  element
- **Preview**: ring + logo drawing updated live from the swatches (best effort;
  skipped when the GTK cairo bridge is missing)
- **Effect**: Mode radios (Default / Breathing / Glitch / Solid / Wave) and
  Speed radios (0.5x/1x/1.5x - the 2x strobe value is omitted; greyed out while
  Solid is selected)
- **Auto lights off**: checkbox to enable/disable the automatic lights-off and
  a **Below ... %** slider for the threshold (5-25 % in 5 % steps); disabled
  greys the slider out, the remembered value is restored on re-enable
- **In-call lights**: checkbox to enable/disable the in-call lights, an
  **In-call color** swatch and the **Lights only in calls (off while idle)**
  checkbox; the color / only-in-calls widgets are greyed out while unchecked.
  Toggling starts/stops the capture-stream watch; disabling during a call
  restores the previous lighting immediately, and a color change during a live
  call is applied right away
- **Footer**: `Serial: <part/serial>` in the bottom-left corner (updates live
  when the serial is read)
- **Reset to factory** (teal table + 0.5x + Default) and **Close**

The window icon is `assets/app-icon.svg` (GdkPixbuf `set_icon` /
`set_default_icon` with file/theme-icon fallbacks; `prgname`/`program_class`
match `jbl-quantum810-tray` so Wayland/X11 resolve the installed icon).

Edits are live-applied after a ~350 ms debounce through the same coalescing
lighting worker (one write burst, clamps enforced); closing flushes a pending
change. The window is single-instance (re-selecting the menu item presents the
open window).

## In-call lights (on by default: `--no-call-lights` disables, Lighting Editor toggles)

While a call app captures the microphone the headset shows a solid
bright red (both elements, 5 identical segments of `--call-color`, default
`ff0000`, mode `Solid` = `0x01`, tempo `0x64`) and goes back to the previous
table/speed/mode **and lights state** when the call ends. It reuses the tray's
verified lighting recipe (arm GET round if the `LIGHT_ARM_TTL` expired, `0x4c`
header + `0x4d` frames per element, single `4b 01` commit, >= 1 s between
bursts) and the same clamps; the runtime toggle lives in the Lighting Editor.

| Flag | Default | Meaning |
|------|---------|---------|
| `--no-call-lights` | off (feature on by default) | Disable the in-call lights (`--call-lights` is a compat no-op; the Lighting Editor toggles it at runtime). |
| `--call-color RRGGBB` | `ff0000` | In-call color ("bright red"). |
| `--call-apps PATTERNS` | built-in allowlist | Comma-separated app-name substrings (replaces `discord, zoom, teams, slack, signal, telegram, skype, mumble, teamspeak, ts3, jitsi, element, whatsapp`). |
| `--call-any-mic` | off | Any non-corked capture stream counts as a call. |
| `--call-hangover SEC` | 5 | Grace before restoring (no flicker on reconnect). |
| `--call-lights-only` | off | Lights stay off while idle; only on (red) during a call. |
| `--call-lights-keep-off` | off | Never turn lights on for a call (recolor only if already on). |
| `--call-lights-min-battery PERCENT` | 0 | Skip the red at/below this battery level. |

Detection: `pactl subscribe` + `pactl list source-outputs` (PulseAudio or
PipeWire-pulse; `Corked: yes` streams are ignored, allowlist matched against
`application.name` / `application.process.binary` / `media.name` /
`media.role` / node props). `tools/call_probe.py [--watch] [--any-mic]
[--apps ...]` prints the live streams and what the tray would do with them.

Priority rules:

- A call turns the lights **on** even when they were off (manual off or
  low-battery auto lights-off); `--call-lights-keep-off` /
  `--call-lights-min-battery` opt out.
- Manual lights-off during a call yields the in-call color for that call and
  the restore keeps the lights off.
- `--auto-lights-off` (low-battery guard) always wins over the in-call color.
- A Lighting Editor edit during a call only updates the restore target.
- `--call-lights-only` turns the idle lights off once at startup (a manual
  lights-on while idle is respected until the next call ends) and restores to
  dark after each call by sending `0x4b 00` right after the restore burst
  (inside the burst worker, same `0x4a` read-back as the manual toggle).
- After a headset power cycle / dongle re-attach the in-call color is re-applied
  once the refresh round ran.

Caveats: there is no color read-back on the 810 - the restore uses the
in-session snapshot, so a tray restart mid-call restores the session default.
Latency is ~1-2 s (burst + burst gap, plus the arming GET round when the TTL
expired).

## CLI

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
1-5 entries, applied to `--element`), `--reset-segments N` (clearing pass
before the final table, default 5; 0 disables - wipes stale colors of earlier
writes), `--segments N` (final table segments per element, default 5 =
QuantumENGINE-exact), `--speed` (0x4c tempo/speed byte, default `0x64`),
`--mode` (0x4d mode byte: Wave=0x02 Breathing=0x00 Glitch=0x03 Solid=0x01,
default `0x02` logo / `0x05` ring), `--delay SEC`
(pause between SETs, default 0.02 s - dropped-write guard), `--lights
on|off|keep` (state after the write, default `keep`) and `--listen SEC`
(seconds to listen for `0x07` ACK events after a write).

> ### WARNING: RGB value ranges - do NOT exceed these (can brick (permawedge) the lighting)
>
> From the original QuantumENGINE USB capture (`pcaps/`), the only values the
> software ever sends are:
>
> | Field | Safe range |
> |-------|------------|
> | `0x4c` segment count | **1-5** (never more than 5) |
> | `0x4c` speed byte | **`0x28`/`0x32`/`0x3c`/`0x46`/`0x4b`/`0x50`/`0x64`** (`0x19` = 2x excluded) |
> | `0x4d` frame index | **0-4** |
> | `0x4d` last byte | **0-8** (per-segment parameter, not `index*2`) |
> | `0x4d` M byte | **`0x00`-`0x06`** |
>
> Writing outside these ranges (e.g. a segment count of 16 or 32) **deadlocks
> the lighting MCU into a strobe** and is **not** recoverable by factory reset
> or a normal power-off - the lighting ignores all further writes, even from
> QuantumENGINE, and a firmware update may fail to complete. The CLI and tray
> now **hard-clamp every value** to these ranges to make this impossible.
> Full details and recovery notes: `docs/RGB_Safe_Ranges.md`.
