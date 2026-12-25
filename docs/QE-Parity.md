# QuantumENGINE parity (HID discipline)

Source: RE of the original Tool. There had been a patch applied to make it work.

## What QE does (observed)

- One lock per device; one HID request in flight (SET, GET and input dispatch share it).
- No timers on the 810: one GET round on headset connect (`0x09` = 1, +100 ms) and PC wake, afterwards
  input events only (battery `0x08`, mic `0x06`, ANC `0x02`, lights `0x07`, mix `0x10`).
- GETs are 2 bytes (`0x51`: 13).
- Lighting: per changed element `0x4c` + n x `0x4d` (5 ms pacing), then one `0x4b 01`.
- Sidetone is greyed out while the mic is muted; mic mute is device -> host only.

## What the tray does now

| Area | Behaviour |
|---|---|
| Serialisation | `HidrawBatteryReader._io_lock` (RLock) around every ioctl; the lighting burst holds it throughout; polls are skipped while a burst runs |
| Polling | `BATTERY/MIC/STATE_POLL_INTERVAL` = 0: one GET at attach, power-on marker, PC wake. `JBL_TRAY_LEGACY_POLLING=1` restores 60/5/300 s |
| Power-on | `0x03` / `0x09 01` -> +100 ms -> one GET round + lighting re-arm. `0x09 00` ignored |
| PC wake | logind `PrepareForSleep(false)` -> same path as power-on |
| GET length | 2 bytes (`0x51`: 13, `0x4a` toggle read-back: 2) |
| Lighting | header + frames, single `4b 01`, >= 1 s between bursts. `JBL_TRAY_LEGACY_LIGHTING=1` restores clear pass + flick |
| Sidetone | fresh 2-byte `0x67` GET right before a non-off SET; refused when muted |
| Logging | `0x75` auto power off value logged on every GET round |
| Tools vs tray | advisory `flock` on `$XDG_RUNTIME_DIR/jbl-quantum-hid.lock`; tools refuse while the tray runs (`JBL_TOOLS_FORCE=1` overrides) |

Not changed: both lighting elements are always rewritten (QE rewrites only changed ones); the lighting arm
TTL (60 s); `tools/jbl_rgb.py` still uses the old two-pass write.

## Testing

```bash
python3 tests/test_qe_parity.py jbl_quantum_810_tray.py   # no hardware needed, 167 checks
```

Covers: max 1 concurrent ioctl, event-driven polling, power-on marker handling, GET lengths, lighting recipe
and burst gap, legacy env switches, sidetone guard, auto lights-off on low battery (default 15 %, fires once
per crossing, re-arm after recovery, abort of in-flight lighting write), charging inference from the battery
trend + labels (charging yields no Advanced/tooltip estimate line), asset template substitution/fallback/cache
hash + asset XML validity, quick popup vs Advanced submenu structure (fake GTK, no duplicated rows/serial),
Lighting Editor window (structure, load guard, presets, debounced live apply, mode/speed, Solid greys Speed,
color chooser, reset to factory, single instance, close-flush, preview, auto lights-off toggle + 5-25 %
slider snapping/clamping/remembered value, serial footer, window icon fallbacks), in-call lights
(`pactl` source-output parser incl. German locale + PipeWire `pulse.corked`, app allowlist / `--call-any-mic` /
corked streams, `CallMonitor` dedupe + missing-`pactl` disable, call start/end snapshot + red Solid table,
lights-off restore via `end_lights_off`, hangover, `--call-lights-only` idle off + dark restore, keep-off,
min-battery, auto lights-off wins, manual lights-off during a call, editor edit during a call, power-cycle
re-apply, labels + menu row, editor `In-call lights` section: state load, enable starts the watch, disable
stops it + ends a live call, in-call color set + live re-apply, only-in-calls re-arms the idle off), opt-out
defaults (controls + in-call lights ON, `--no-controls` / `--no-call-lights`, compat `--enable-controls` /
`--call-lights`), HID lock behaviour, SVG tray icon generation.

Live checks (done): lighting changes live with the single `4b 01` commit; power-cycle gives one refresh
round; mute/ANC/mix/lights/battery follow events; sidetone guard. Still open: a multi-day real-call run
(capture `usbmon` if a shutdown recurs); PC-wake hook on real suspend; check if battery life improves
further with lights on.

## Remaining ideas / unknowns

- `HIDV1Device.Verify()` GET `0x50` at open is not sent (effect unknown).
- If a shutdown also happens with QuantumENGINE alone on Windows, no host-side change will help.
- Optional: rewrite only the changed lighting element; add a >= 5 min safety-net poll if events are missed.
