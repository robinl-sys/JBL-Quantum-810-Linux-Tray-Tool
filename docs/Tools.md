# Helper Tools (`tools/`)

The scripts below live in `tools/` and are useful for analysis/debugging.

**Stop the tray first**: the tray holds an advisory lock
(`$XDG_RUNTIME_DIR/jbl-quantum-hid.lock`) and `jbl_status.py`, `jbl_rgb.py`,
`jbl_status_probe.py`, `jbl_battery_capture.py` and `jbl_battery_force.py`
refuse to run while it is held, because two processes interleaving HID
requests is a suspected cause of headset restarts. Override with
`JBL_TOOLS_FORCE=1` (not recommended).

- `tools/jbl_status.py`: **full status reader** (battery, ANC, mic, game/chat
  mix, serial) with `--json`, `--watch` and control flags (`--set-anc`,
  `--set-lights`, `--set-sidetone`, `--set-auto-power-off`)
- `tools/jbl_rgb.py`: **RGB lighting CLI** - see `docs/RGB_Lighting.md` for the
  full option list (`--status`, `--solid RRGGBB`, `--logo`/`--ring`,
  `--segments-colors`, `--default`, `--raw`, `--speed`/`--mode`, `--lights`,
  `--listen`); performs the arming GET round automatically
- `tools/jbl_status_probe.py`: **live protocol probe** (`--monitor` decodes
  event packets, `--features` watches feature reports, `--scan` sweeps all
  report IDs, `--correlate` guides you through verifying each action)
- `tools/call_probe.py`: **call-lights probe** - prints the live microphone
  capture streams (`pactl list source-outputs`) with the parsed app name/role
  and whether `--call-lights` would count them as a call (`--watch`, `--any-mic`,
  `--apps`); shares the tray's parser/allowlist. Audio-only, no HID access, so
  it can run while the tray is up
- `tools/jbl_battery_auto.py`: auto-detects the dongle (810) and monitors the battery
- `tools/jbl_battery_hidraw.py`: full dump/analysis (has `--log`)
- `tools/jbl_battery_monitor.py`: alternative via pyusb
- `tools/jbl_battery_hidapi.py`: alternative via hidapi
- `tools/jbl_battery_capture.py`: capture on connect/disconnect
- `tools/jbl_battery_force.py`: brute force/experimental
- `tools/find_hidraw.py`: finds the `/dev/hidrawX`

Also in the repo root:

- `jbl_battery_simple.py`: simple pyusb-based CLI battery monitor
- `tests/test_qe_parity.py`: hardware-free behavioural tests
  (`python3 tests/test_qe_parity.py jbl_quantum_810_tray.py`)
