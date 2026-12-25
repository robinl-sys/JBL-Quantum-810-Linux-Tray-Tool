#!/usr/bin/env python3
"""
JBL Quantum 810 - Tray Battery Monitor and tools (Linux)

- Shows headset battery percentage in the system tray (AppIndicator).
- Reads battery primarily via hidraw (least intrusive).
- Falls back to pyusb if hidraw is unavailable.
- Targets the JBL Quantum 810 dongle (0ecb:2069). The battery can be polled
  directly via the HID feature report 0x49, so no traffic from the headset
  is needed.
- Shows extra 810 headset state (ANC, mic mute, game/chat mix, lights,
  sidetone, serial) read back via feature reports on every refresh.
- Desktop notifications: low battery (20/10/5%) and dongle
  connect/disconnect; mute notifications opt-in via --notify-mute;
  everything off with --no-notifications.
- Automatic lights-off on low battery: when the battery drops to 15% or
  below (configurable via --auto-lights-off, 0 disables) the headset
  lights are turned off once to save power - 15% is where the headset
  itself starts emitting warning sounds.
- Battery history (CSV) + estimated runtime left computed from the
  battery drain rate.
- Inferred charging state (battery trend; the dongle has no charging flag).
- In-call lights (on by default; --no-call-lights disables, toggleable in the
  Lighting Editor): while Discord/Zoom/Teams/Slack/... captures the microphone
  (PulseAudio/PipeWire-pulse source-output watched via `pactl`), the lights
  switch to a solid bright red and the previous lighting is restored when the
  call ends; --call-lights-only keeps the headset dark between calls.
  See docs/RGB_Lighting.md / docs/Usage.md.
- Hand-editable SVG assets live in assets/ (tray badge template + menu icons).

Battery format confirmed in this repo (same for both models):
  [Report ID, Battery%] => 0x08 <0..100>
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional


VENDOR_ID_HEX = "0ecb"
VENDOR_ID = int(VENDOR_ID_HEX, 16)
# Supported JBL Quantum dongle (USB product ID -> model name). It pushes
# battery updates as input report 0x08 ([0x08, percentage 0-100]) and can
# additionally be polled: GET_REPORT(0x49) returns the direct battery
# percentage.
KNOWN_PRODUCTS = {
    0x2069: "JBL Quantum810 Wireless",
}
KNOWN_PRODUCT_IDS = tuple(sorted(KNOWN_PRODUCTS))
KNOWN_PRODUCT_IDS_HEX = tuple(f"{pid:04x}" for pid in KNOWN_PRODUCT_IDS)
# HID feature report holding the direct battery percentage (Quantum 810).
BATTERY_FEATURE_REPORT_ID = 0x49
# Auto power off / power saving (Quantum 810): SET and GET use the same
# feature report id 0x75 (unlike ANC/lights/sidetone where GET = SET - 1).
# Payload [0x75, value]; value = timeout in 5-minute units. Decoded from
# pcaps/07 "Switch Auto power Off modes": SET 0x75 0c/0x06/0x00 for
# 1 h / 30 min / off. 0x18 (24 = 2 h) is inferred (the initial 2 h value
# was never re-sent) and corroborated by the 0x75 GET read-back showing
# 0x18 as the 2 h default.
FEAT_AUTO_POWER_OFF = 0x75
AUTO_POWER_OFF_OPTIONS = (("Off", 0x00), ("30 min", 0x06), ("1 h", 0x0C), ("2 h", 0x18))
# Directory for the generated numeric badge icons (percentage drawn into the tray icon).
ICON_DIR = os.path.expanduser("~/.cache/jbl-quantum-tray/icons")
# Battery history log (CSV, appended on every percentage change). Used for
# the drain-rate estimate shown in the menu and tooltip.
HISTORY_DIR = os.path.expanduser("~/.local/share/jbl-quantum-tray")
HISTORY_CSV = os.path.join(HISTORY_DIR, "history.csv")
# Low-battery notification thresholds in percent. Each threshold fires one
# desktop notification when crossed downward and re-arms once the battery
# has recovered 3% above it (e.g. after recharging).
LOW_BATTERY_LEVELS = (20, 10, 5)
# Automatic lights-off on low battery: when the battery drops to this
# threshold (percent) or below, the tray turns the headset lights off once
# (feature 0x4b) to save power. 15% is the default because that is when the
# headset itself starts emitting warning sounds. 0 disables the feature
# (--auto-lights-off).
LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT = 15
# The auto lights-off re-arms once the battery has recovered this many
# percent above the threshold (same hysteresis as the low-battery alerts),
# so a recharge cycle can trigger it again later.
LIGHTS_OFF_REARM_MARGIN = 3
# --- Lighting (RGB) feature reports (Quantum 810, verified live) ----------------
# The lighting SETs only take effect after the QuantumENGINE connect-time
# GET round ("arming"): without it the dongle caches the SETs but the
# headset ignores them. Arming persists for at least several minutes.
LIGHT_ARM_GET_RIDS = (0x68, 0x67, 0x62, 0x5C, 0x75, 0x49,
                      0x51, 0x47, 0x4A, 0x45)
FEAT_LIGHT_HEADER = 0x4C  # SET: [0x4c, element, speed/tempo, segments]
FEAT_LIGHT_FRAME = 0x4D  # SET: [0x4d, element, index, R, G, B, mode, last]
LIGHT_ELEMENTS = (0, 1)  # element 0 = logo, element 1 = ring (verified live)
LIGHT_SEGMENTS = 5       # color segments per element (QuantumENGINE default)
LIGHT_MAX_SEGMENTS = 5   # hard cap (>5 wedges the lighting MCU; QuantumENGINE sends 1..5)
LIGHT_TEMPO = 0x64       # speed/tempo byte (0x28/0x32/0x3c/0x46/0x4b/0x50/0x64 observed)
LIGHT_MODES = {0: 0x02, 1: 0x05}  # mode (M byte; Wave=0x02 Breathing=0x00 Glitch=0x03 Solid=0x01)
# UI speed/mode selectors, decoded from pcaps/06 "Switch RGB Speeds and Modes".
# Speed = the 0x4c tempo byte (smaller = faster); 2x (0x19) is the fast/strobe
# value and is deliberately NOT offered here. Mode = the 0x4d M byte, applied
# uniformly to both elements when a specific mode is chosen (the factory
# default keeps the per-element 0x02/0x05).
LIGHT_SPEEDS = (("0.5x", 0x64), ("1x", 0x4B), ("1.5x", 0x32))
LIGHT_MODE_NAMES = (("Breathing", 0x00), ("Glitch", 0x03), ("Solid", 0x01), ("Wave", 0x02))
LIGHT_MODE_SOLID = 0x01  # Solid is a static color - speed has no visible effect
# Lighting Editor window (GTK): quick color presets (fill both elements) and
# the debounce used for live-applying changes (milliseconds).
LIGHT_PRESETS = (("Red", (255, 0, 0)), ("Green", (0, 255, 0)),
                 ("Blue", (0, 0, 255)), ("White", (255, 255, 255)),
                 ("Teal (factory)", (0x33, 0xFF, 0xCC)))
LIGHTING_EDITOR_DEBOUNCE_MS = 350
# Auto lights-off threshold range offered by the Lighting Editor (percent,
# 5 % steps). The CLI --auto-lights-off keeps its wider 0..100 semantics (0
# disables); the editor clamps its slider to this range.
AUTO_LIGHTS_OFF_MIN_PERCENT = 5
AUTO_LIGHTS_OFF_MAX_PERCENT = 25
AUTO_LIGHTS_OFF_STEP_PERCENT = 5
# Value ranges observed in the QuantumENGINE USB captures (pcaps/), including
# the newer "Switch between RGB Modes" and "Switch RGB Speeds and Modes"
# captures. The only value that wedges the lighting MCU into a strobe lockup
# is a segment count ABOVE 5 (the old 16-segment "reset" is what broke it);
# every count <= 5 is safe. The 0x4c tempo byte is the SPEED (newest capture:
# 1x=0x4b, 1.5x=0x32, 2x=0x19) and the 0x4d M byte is the MODE (Wave=0x02,
# Breathing=0x00, Glitch=0x03, Solid=0x01). The 0x4d last byte is a
# per-segment parameter (0..8 observed), NOT `index*2`: `index*2` is only the
# default for the plain "breathing" shape. Segment count is hard-clamped
# separately (LIGHT_MAX_SEGMENTS).
# NOTE: 0x19 (the 2x speed) is deliberately NOT in LIGHT_SAFE_TEMPOS - it is
# the fastest speed QuantumENGINE emits and reads as a strobe on a wedged MCU,
# so the clamp pins it to 0x28 (nearest safe tempo) instead of sending it.
LIGHT_SAFE_TEMPOS = (0x28, 0x32, 0x3C, 0x46, 0x4B, 0x50, 0x64)
LIGHT_SAFE_MODES = (0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06)
# Factory lighting table (QuantumENGINE pushes this on connect; mirrors
# tools/jbl_rgb.py FACTORY_FRAMES): teal 33 ff cc with a magenta ff 00 cc
# accent frame at index 2, per element. Used as the initial in-memory table
# and by the "Reset to factory" action.
LIGHT_FACTORY_FRAMES = {
    0: [(0x33, 0xFF, 0xCC), (0x33, 0xFF, 0xCC), (0xFF, 0x00, 0xCC), (0x33, 0xFF, 0xCC), (0x33, 0xFF, 0xCC)],
    1: [(0x33, 0xFF, 0xCC), (0x33, 0xFF, 0xCC), (0xFF, 0x00, 0xCC), (0x33, 0xFF, 0xCC), (0x33, 0xFF, 0xCC)],
}
# Lighting write recipe (live-tuned): (1) pace every SET_REPORT - writes
# fired back-to-back can be dropped by the dongle/2.4 GHz link (live: the
# ring's writes - last in the burst - went missing entirely); (2) clear the
# whole table with LIGHT_RESET_SEGMENTS identical frames (stale colors from
# earlier changes otherwise keep cycling - "red with a blue tail",
# "yellow rendering white"); (3) write the final LIGHT_SEGMENTS table. All
# segment counts are hard-clamped to <= LIGHT_MAX_SEGMENTS: counts above 5
# wedge the lighting MCU into a strobe lockup (live: the old 16-segment
# "reset" is what broke it).
# 10 ms per SET keeps a color change snappy (~0.5 s to the commit); if
# color mixing ever reappears, raise the delay (--lighting-delay).
LIGHT_RESET_SEGMENTS = 5
LIGHT_SET_DELAY = 0.01
# The arming GET round only has to run once in a while: the armed state
# persists for at least several minutes (verified), so repeated changes
# skip the 12 GETs within LIGHT_ARM_TTL (keeps the reaction latency low).
LIGHT_ARM_TTL = 60.0
# Feature-report GET polling rates. Every GET_REPORT is a round trip over
# the 2.4 GHz link to the headset; firing them every tick (1 s) keeps the
# link busy forever and made the headset restart every few minutes (with
# shrinking intervals). The headset pushes ANC/mute/mix/lights changes as
# events anyway, so the GETs are only a slow safety net.
# QuantumENGINE (decompiled QuantumServer.dll, Q810 product) has NO polling timers: one GET round
# when the headset connects (input 0x09, then +100 ms) and on PC wake, afterwards input events only,
# and one request in flight at a time. Interval 0 = event-driven: one GET at attach / headset
# power-on, never on a timer. JBL_TRAY_LEGACY_POLLING=1 restores the old safety-net intervals.
_LEGACY_POLLING = os.environ.get("JBL_TRAY_LEGACY_POLLING") == "1"
BATTERY_POLL_INTERVAL = 60.0 if _LEGACY_POLLING else 0.0   # feature 0x49 battery poll
MIC_POLL_INTERVAL = 5.0 if _LEGACY_POLLING else 0.0        # feature 0x67 only (boom arm mute)
STATE_POLL_INTERVAL = 300.0 if _LEGACY_POLLING else 0.0    # read_state() round (6 GETs)
POWER_ON_REFRESH_DELAY = 0.1   # QuantumENGINE waits 100 ms after the 0x09 connect report
# Lighting write recipe. QuantumENGINE (pcaps 01/02/06 + HIDV1LightingFeature.cs): per element one
# 0x4c header + n x 0x4d frames (5 ms sleep after each synchronous SET), then ONE 0x4b 01. No clear
# pass, no 0x4b 00 flick, no read-back loop. JBL_TRAY_LEGACY_LIGHTING=1 restores the old recipe.
LIGHT_LEGACY_RECIPE = os.environ.get("JBL_TRAY_LEGACY_LIGHTING") == "1"
LIGHT_MIN_BURST_GAP = 1.0      # seconds between lighting bursts (QuantumENGINE: >= 2.5 s, human-paced)
# GET lengths seen on the wire from QuantumENGINE: 2 bytes (report id + value); 0x51 is 13.
LIGHT_ARM_GET_LENGTHS = {0x51: 13}

# --- In-call lights (Discord / Zoom / Teams / Slack / ...) ---------------------
# On by default (--no-call-lights disables, Lighting Editor toggles at runtime):
# while a call app captures the microphone (a
# non-corked PulseAudio/PipeWire-pulse source-output), the headset lights up
# in CALL_LIGHT_COLOR and goes back to the previous table/state when the call
# ends. Detection is the audio stack itself: every call app (Discord, Zoom,
# Teams, Slack, Signal, Telegram, ...) holds a capture stream for the whole
# call, even while self-muted, so no per-app IPC is needed (Discord has no
# local RPC on Linux, Zoom/Teams/Slack expose no call API at all).
CALL_LIGHT_COLOR = (255, 0, 0)        # "bright red" (logo + ring, all segments)
CALL_LIGHT_MODE = LIGHT_MODE_SOLID    # steady color (Solid = 0x01, safe range)
CALL_HANGOVER_SECONDS = 5.0           # grace before restoring after the call ends
CALL_CAPTURE_QUERY_DEBOUNCE = 0.3     # coalesce pactl subscribe events into one query
CALL_POLL_FALLBACK_SECONDS = 3.0      # polling fallback when pactl subscribe is unusable
# Microphone-capturing apps that count as a "call" (case-insensitive
# substrings, matched against application.name / application.process.binary /
# media.name / media.role). Browsers are deliberately NOT in the list (a
# browser tab capturing audio is not necessarily a call): add them with
# --call-apps or count any capture stream with --call-any-mic.
DEFAULT_CALL_APP_PATTERNS = (
    "discord", "zoom", "teams", "slack", "signal", "telegram", "skype",
    "mumble", "teamspeak", "ts3", "jitsi", "element", "whatsapp",
)
# Properties of a capture stream that identify the app (matched in order for
# the menu/tooltip/log label, all of them searched for the allowlist match).
CALL_STREAM_LABEL_PROPS = ("application.name", "application.process.binary",
                           "media.name", "node.name")
CALL_STREAM_MATCH_PROPS = ("application.name", "application.process.binary",
                           "media.name", "media.role", "node.name",
                           "node.description", "client.name")


def _import_appindicator():
    """
    AppIndicator naming varies by distro:
    - Ubuntu/Debian often provide AppIndicator3
    - Some distros provide AyatanaAppIndicator3
    """
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk, Gdk, GLib  # type: ignore

        try:
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3 as AppIndicator  # type: ignore
        except Exception:
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3 as AppIndicator  # type: ignore

        return Gtk, GLib, Gdk, AppIndicator
    except Exception as e:
        print("Error: tray dependencies not found (PyGObject/AppIndicator).", file=sys.stderr)
        print(f"Details: {e}", file=sys.stderr)
        print("\nPython in use:", file=sys.stderr)
        print(f"  Executable: {sys.executable}", file=sys.stderr)
        print(f"  Version: {sys.version.split()[0]}", file=sys.stderr)
        print("\nInstall (Debian/Ubuntu):", file=sys.stderr)
        print("  sudo apt install -y python3-gi gir1.2-ayatanaappindicator3-0.1", file=sys.stderr)
        print("  # or: gir1.2-appindicator3-0.1", file=sys.stderr)
        print("  Fedora:        sudo dnf install -y python3-gobject gtk3 libayatana-appindicator-gtk3", file=sys.stderr)
        print("  RHEL/Rocky/Alma (EPEL): sudo dnf install -y epel-release && sudo dnf install -y python3-gobject gtk3 libayatana-appindicator-gtk3", file=sys.stderr)
        print("\nTip:", file=sys.stderr)
        print("  If you use pyenv/conda/venv, run with the system Python:", file=sys.stderr)
        print("    /usr/bin/python3 ./jbl_quantum_810_tray.py", file=sys.stderr)
        sys.exit(1)


def _parse_hid_id_hex(text: str) -> Optional[tuple[str, str]]:
    """Parse 'HID_ID=0003:00000ECB:00002069' into ('0ecb', '2069')."""
    for line in text.splitlines():
        if line.startswith("HID_ID="):
            parts = line.split("=", 1)[1].split(":")
            if len(parts) == 3:
                try:
                    return f"{int(parts[1], 16):04x}", f"{int(parts[2], 16):04x}"
                except ValueError:
                    return None
    return None


def find_hidraw_device() -> Optional[str]:
    """Find the first hidraw device matching a supported JBL Quantum dongle.

    Scans /sys/class/hidraw/*/device/uevent and matches HID_ID
    (e.g. 'HID_ID=0003:00000ECB:00002069' for the Quantum 810).
    """
    base = "/sys/class/hidraw"
    if not os.path.isdir(base):
        return None
    for entry in sorted(os.listdir(base)):
        uevent_path = os.path.join(base, entry, "device", "uevent")
        try:
            with open(uevent_path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        ids = _parse_hid_id_hex(text)
        if ids is None:
            continue
        vendor_hex, product_hex = ids
        if vendor_hex == VENDOR_ID_HEX and product_hex in KNOWN_PRODUCT_IDS_HEX:
            return os.path.join("/dev", entry)
    return None


def detect_model_name() -> Optional[str]:
    """HID name of a supported JBL Quantum device, e.g.
    'Harman International Inc JBL Quantum810 Wireless'."""
    base = "/sys/class/hidraw"
    if not os.path.isdir(base):
        return None
    for entry in sorted(os.listdir(base)):
        uevent_path = os.path.join(base, entry, "device", "uevent")
        try:
            with open(uevent_path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        ids = _parse_hid_id_hex(text)
        if ids is None:
            continue
        vendor_hex, product_hex = ids
        if vendor_hex != VENDOR_ID_HEX or product_hex not in KNOWN_PRODUCT_IDS_HEX:
            continue
        for line in text.splitlines():
            if line.startswith("HID_NAME="):
                name = line.split("=", 1)[1].strip()
                if name:
                    return name
    return None


def parse_battery_from_packet(packet: bytes) -> Optional[int]:
    """Parse battery percent from a single packet (strict known pattern)."""
    if len(packet) >= 2 and packet[0] == 0x08:
        b = packet[1]
        if 0 <= b <= 100:
            return int(b)
    return None


def parse_mute_from_packet(packet: bytes) -> Optional[tuple[bool, bool]]:
    """
    Parse mute status from a packet.
    - 0x06 0x00/0x01 = mic off/on events (Quantum 810; confirmed in the
      HeadsetControl #357 USB captures) -> authoritative state.
    - 0x2f 0x02 = mute toggle (button/arm, 810) -> toggle marker.
    - 0x2f 0x00 = toggle release (810) -> NOT a state; the actual mic
      state follows via 0x06 (arm) / 0x67 (read-back). Ignore it so the
      trailing release of a mute/unmute does not flip the state back.
    Returns (is_toggle, is_muted) or None if not a mute packet.
    """
    if len(packet) >= 2 and packet[0] == 0x06:
        # Quantum 810 mic events: 0 = mic off (muted), 1 = mic on.
        # Authoritative; 0x2f is only a toggle/release marker.
        if packet[1] in (0x00, 0x01):
            return (False, packet[1] == 0x00)
    if len(packet) >= 2 and packet[0] == 0x2f:
        if packet[1] == 0x02:
            return (True, True)  # Toggle - flip the state (button/arm)
        elif packet[1] == 0x00:
            return None  # Release marker - not a state; ignore.
    return None


def parse_status_from_packet(packet: bytes) -> Optional[StatusSample]:
    """
    Parse extra vendor state (Quantum 810 event map, confirmed via the
    HeadsetControl #357 captures):
      0x02 <v>  ANC: 0=off, 1=on, 2=talk-through
      0x07 <v>  Lights: 0=off, 1=on
      0x10 <v>  Game/chat mix: 0x00=chat ... 0x10=game
      0x03/0x09 Power-on markers (followed by a full state burst)
    """
    if len(packet) < 2:
        return None
    rid, b1 = packet[0], packet[1]
    raw = " ".join(f"{b:02x}" for b in packet[:8])
    now = time.time()
    if rid == 0x02 and b1 in (0, 1, 2):
        return StatusSample(anc=int(b1), source="hidraw", raw_hex=raw, ts=now)
    if rid == 0x07 and b1 in (0, 1):
        return StatusSample(lights=bool(b1), source="hidraw", raw_hex=raw, ts=now)
    if rid == 0x10 and 0 <= b1 <= 16:
        return StatusSample(mix=int(b1), source="hidraw", raw_hex=raw, ts=now)
    if rid in (0x03, 0x09) and not (rid == 0x09 and b1 == 0):  # 0x09 00 = headset gone
        return StatusSample(power_marker=True, source="hidraw", raw_hex=raw, ts=now)
    return None


def build_lighting_reports(colors, element: int = 0, tempo: int = LIGHT_TEMPO,
                           mode: Optional[int] = None,
                           segments: Optional[int] = None) -> list:
    """Feature reports that write one or more colors to a lighting element.

    Decoded from the HeadsetControl #357 USB captures and verified live on
    a Quantum 810 (see docs/HID_REPORTS.md). Element 0 = logo, 1 = ring.

    `colors` is either a single ``(r, g, b)`` tuple (written as `segments`
    identical frames, the plain breathing shape) or a sequence of per-segment
    ``(r, g, b)`` tuples (one frame per segment, so distinct colors per
    segment are possible). When `segments` is None it defaults to the
    QuantumENGINE count (5) for a single color, or to ``len(colors)`` for a
    sequence. The headset renders the result with its breathing-style effect
    (QuantumENGINE distributes colors over tempo intervals).

    Writing more than the QuantumENGINE-default 5 segments overwrites the
    whole device table (a full reset: stale segments from earlier colors
    otherwise keep cycling in the effect).

    Returns the report payloads in send order: one 0x4c header followed by
    `segments` 0x4d frames. The sequence only takes effect after the
    LIGHT_ARM_GET_RIDS GET round and a lights off->on transition.

    Segment count, speed/tempo byte and mode (M) byte are hard-clamped to the
    ranges observed in the QuantumENGINE captures (pcaps/): 1..5 segments,
    speed 0x28/0x32/0x3c/0x46/0x4b/0x50/0x64 (0x19 = 2x is excluded), mode
    M 0x00..0x06. Counts above 5 wedge the lighting MCU (the old 16-segment
    "reset" locked the RGB into a strobe).
    """
    # Normalize: a bare 3-element integer sequence is a single color;
    # otherwise treat `colors` as a per-segment color sequence.
    if len(colors) == 3 and all(isinstance(c, int) for c in colors):
        if segments is None:
            segments = LIGHT_SEGMENTS
        segments = max(1, min(int(segments), LIGHT_MAX_SEGMENTS))
        frame_colors = [tuple(colors)] * segments
    else:
        seq = [tuple(c) for c in colors]
        if segments is None:
            segments = len(seq)
        segments = max(1, min(int(segments), LIGHT_MAX_SEGMENTS))
        frame_colors = seq[:segments]
        while len(frame_colors) < segments:
            frame_colors.append(frame_colors[-1] if frame_colors else (0, 0, 0))
    tempo = _clamp_light_tempo(tempo)
    if mode is None:
        mode = LIGHT_MODES.get(element, 0x02)
    mode = _clamp_light_mode(mode)
    reports = [bytes([FEAT_LIGHT_HEADER, element, tempo, segments])]
    for i in range(segments):
        r, g, b = frame_colors[i]
        reports.append(bytes([FEAT_LIGHT_FRAME, element, i, r, g, b, mode, i * 2]))
    return reports


def _clamp_light_tempo(tempo: int) -> int:
    """Clamp the 0x4c tempo/speed byte to the safe values QuantumENGINE sends.

    0x19 (the 2x / fastest speed) is intentionally left out of
    LIGHT_SAFE_TEMPOS: it reads as a strobe on a wedged lighting MCU, so it is
    pinned to the nearest safe tempo (0x28) instead of being sent.
    """
    tempo = int(tempo)
    return tempo if tempo in LIGHT_SAFE_TEMPOS else min(LIGHT_SAFE_TEMPOS, key=lambda v: abs(v - tempo))


def _clamp_light_mode(mode: int) -> int:
    """Clamp the 0x4d mode (M) byte to the safe values QuantumENGINE sends."""
    mode = int(mode)
    return mode if mode in LIGHT_SAFE_MODES else min(LIGHT_SAFE_MODES, key=lambda v: abs(v - mode))


# --- In-call lights: pure helpers (no HID, no GTK - unit-testable) -------------

def parse_call_color(text: Optional[str]) -> tuple:
    """Parse an in-call color (`RRGGBB` / `#RRGGBB`); fall back to bright red."""
    if not text:
        return CALL_LIGHT_COLOR
    s = str(text).strip().lstrip("#")
    if len(s) != 6:
        return CALL_LIGHT_COLOR
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return CALL_LIGHT_COLOR


def build_call_lighting_table(color: Optional[tuple] = None) -> dict:
    """Lighting table for the in-call color: both elements, 5 identical segments."""
    rgb = tuple(color) if color else CALL_LIGHT_COLOR
    return {element: [rgb] * LIGHT_SEGMENTS for element in LIGHT_ELEMENTS}


def pactl_env() -> dict:
    """Environment for `pactl` calls: force the C locale.

    `pactl` translates its field names ("Quellen-Ausgabe #426", "Unterbrochen:
    nein", "Eigenschaften:" on a German locale), so the output is pinned to
    English for parsing (the parser also tolerates the German names).
    """
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANGUAGE"] = "C"
    return env


def parse_pactl_source_outputs(text: str) -> list:
    """Parse `pactl list source-outputs` into capture-stream dicts.

    Returns [{"index", "client", "source", "corked", "state", "props"}] where
    props maps lowercased property names (application.name, media.name, ...)
    to their unquoted values. Plain text output of `pactl` (the pipewire-pulse
    server here reports protocol 35, which has no JSON output yet). Tolerates
    translated output (block header = any "...#<n>" line, `Properties:` /
    `Eigenschaften:`, `Corked:` / `Unterbrochen:`, `Source:` / `Quelle:`).
    """
    streams = []
    cur = None
    props_indent = None
    for raw in (text or "").splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        expanded = raw.expandtabs(8)
        indent = len(expanded) - len(expanded.lstrip())
        head = stripped.rsplit("#", 1)
        is_block_header = ("#" in stripped and len(head) == 2
                           and head[1].strip().isdigit()
                           and "=" not in stripped and ":" not in stripped)
        if is_block_header:
            cur = {"index": head[1].strip(), "client": None,
                   "source": None, "corked": False, "state": None, "props": {}}
            streams.append(cur)
            props_indent = None
            continue
        if cur is None:
            continue
        if stripped.endswith(":") and "=" not in stripped:
            # "Properties:" / "Eigenschaften:" (the only field line with an
            # empty value; a property line can also end with ':' but has '=')
            props_indent = indent
            continue
        if props_indent is not None and indent > props_indent:
            if "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] == '"':
                val = val[1:-1]
            cur["props"][key.strip().lower()] = val
            continue
        props_indent = None
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if key == "client":
            # "Client: 56" (same in German) or "Client: 56 (application.name)"
            cur["client"] = val.split()[0].lstrip("#") if val else None
        elif key in ("source", "quelle"):
            cur["source"] = val.split()[0].lstrip("#") if val else None
        elif key in ("corked", "unterbrochen"):
            cur["corked"] = val.lower() in ("yes", "true", "1", "ja")
        elif key in ("state", "zustand"):
            cur["state"] = val.upper()
    return streams


def source_output_is_call(stream: dict, patterns=DEFAULT_CALL_APP_PATTERNS,
                          any_mic: bool = False) -> bool:
    """Does a parsed capture stream belong to a call app?

    Corked streams (stream open but paused - e.g. a browser page that released
    the mic) never count, nor do streams whose State is not RUNNING. With
    `any_mic=True` (--call-any-mic) every remaining capture stream counts;
    otherwise the lowercased stream properties are matched against the
    allowlist substrings.
    """
    if not stream:
        return False
    if stream.get("corked"):
        return False
    state = stream.get("state")
    if state and state != "RUNNING":
        return False
    props = stream.get("props") or {}
    # pipewire-pulse has no `Corked:` field line - it exposes pulse.corked as a
    # property instead (live-verified against PipeWire 1.6).
    if str(props.get("pulse.corked", "")).strip().lower() in ("true", "1", "yes"):
        return False
    if any_mic:
        return True
    haystack = " ".join(str(props.get(key, "")) for key in CALL_STREAM_MATCH_PROPS).lower()
    if not haystack.strip():
        return False
    return any(p and str(p).lower() in haystack for p in patterns)


def call_app_label(stream: Optional[dict]) -> str:
    """Human-readable app name for the menu/tooltip/log (best effort)."""
    props = (stream or {}).get("props") or {}
    for key in CALL_STREAM_LABEL_PROPS:
        val = props.get(key)
        if val:
            return str(val)
    return "call"


def _log(msg: str) -> None:
    # Journald/systemd friendly: timestamp + flush
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


HID_LOCK_PATH = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "jbl-quantum-hid.lock")


def acquire_hid_lock() -> Optional[int]:
    """Cross-process advisory lock: the tray holds it while running so that tools/*.py
    (which would interleave HID requests with the tray's) refuse to start. None = held."""
    try:
        fd = os.open(HID_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        return None


def _poll_due(last: float, interval: float) -> bool:
    """True on the first call (last == 0.0), then every `interval` s.

    interval <= 0 means event-driven: never again after the first call.
    """
    if last == 0.0:
        return True
    if interval <= 0:
        return False
    return time.monotonic() - last >= interval


# --- Desktop notifications -----------------------------------------------------


class Notifier:
    """Desktop notifications via libnotify (GObject), notify-send fallback.

    Passive-only: notifications never change device state. Degrades to a
    no-op (with a single log line) when neither libnotify nor notify-send
    is available.
    """

    def __init__(self, app_name: str, enabled: bool = True):
        self.enabled = enabled
        self._app_name = app_name
        self._notify = None  # gi.repository.Notify when available
        self._fallback_ok: Optional[bool] = None  # None = notify-send not tried yet
        if not enabled:
            return
        try:
            import gi  # type: ignore

            gi.require_version("Notify", "0.7")
            from gi.repository import Notify  # type: ignore

            if Notify.init(app_name):
                self._notify = Notify
        except Exception:
            self._notify = None  # try the notify-send CLI later

    def send(self, summary: str, body: str = "", icon: str = "battery-caution-symbolic") -> bool:
        if not self.enabled:
            return False
        if self._notify is not None:
            try:
                self._notify.Notification.new(summary, body, icon).show()
                return True
            except Exception:
                self._notify = None  # daemon gone; fall back to notify-send
        if self._fallback_ok is False:
            return False
        try:
            import subprocess  # type: ignore

            subprocess.run(
                ["notify-send", "-a", self._app_name, "-i", icon, summary, body or ""],
                check=False,
                timeout=5,
            )
            self._fallback_ok = True
            return True
        except Exception as e:
            if self._fallback_ok is None:
                _log(f"Desktop notifications unavailable ({e}); continuing without them")
            self._fallback_ok = False
            return False


# --- Numeric tray icon ------------------------------------------------------
# Some desktops (e.g. GNOME with the AppIndicator extension) hide the
# indicator label and tooltips, so the battery percentage is drawn directly
# into the tray icon: a Breeze-style battery outline with a charge bar and
# the percentage inside, on a transparent background.

ICON_DIR = os.path.expanduser("~/.cache/jbl-quantum-tray/icons")

# Small tag drawn at the bottom of the badge icon so the JBL tray icon is
# distinguishable from other battery icons in the panel.
BADGE_LABEL = "JBL"

# Bump whenever the badge drawing code changes. The version is part of the
# generated PNG filename: panels (KDE/Plasma via KIconLoader) cache tray icons
# by name, so reusing the same filename with new pixels keeps showing the old
# icon. A new name forces the panel to load the updated image.
BADGE_ICON_VERSION = 2
BADGE_PNG_PREFIX = f"jbl-quantum-batt-v{BADGE_ICON_VERSION}-"
SVG_CACHE_PREFIX = "jbl-quantum-svg"

# --- Hand-editable SVG assets ------------------------------------------------
# All icons the tray draws itself live as plain SVG files in assets/ so
# maintainers can edit them by hand:
#   assets/tray-badge.svg     template for the generated tray icon
#   assets/icons/*.svg        menu icons for the quick popup / advanced menu
#   assets/app-icon.svg       launcher icon (installed into the icon theme)
# The folder sits next to this script (install.sh copies it alongside);
# JBL_TRAY_ASSETS_DIR overrides the lookup location (tests / portable runs).
# If an asset is missing the code falls back to built-in defaults, so a
# single-file copy without assets/ still works.
FALLBACK_BADGE_SVG_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" '
    'viewBox="0 0 128 128">'
    '<g color="{{INK}}">{{DIGITS}}'
    '<rect x="10" y="76" width="100" height="44" rx="10" fill="none" '
    'stroke="{{INK}}" stroke-width="7"/>'
    '<rect x="113" y="88" width="9" height="20" rx="3" fill="{{INK}}"/>'
    '<rect x="17" y="83" width="{{BAR_WIDTH}}" height="30" rx="5" '
    'fill="{{FILL}}"/>'
    '</g></svg>\n'
)


def _assets_dir() -> str:
    """Directory holding the hand-editable SVG assets."""
    override = os.environ.get("JBL_TRAY_ASSETS_DIR")
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


def _asset_path(*parts: str) -> str:
    return os.path.join(_assets_dir(), *parts)


def _read_asset_text(relpath: str) -> Optional[str]:
    """Read a text asset from assets/ (None when missing/unreadable)."""
    try:
        with open(_asset_path(relpath), "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _load_app_icon_pixbuf(size: int = 128):
    """Load assets/app-icon.svg as a GdkPixbuf (None when unavailable).

    Used to give GTK windows a real icon instead of the theme fallback; the
    SVG loader comes with GdkPixbuf (librsvg). Local import keeps the tray's
    gi dependency list unchanged.
    """
    try:
        import gi  # type: ignore
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf  # type: ignore
        path = _asset_path("app-icon.svg")
        if os.path.exists(path):
            return GdkPixbuf.Pixbuf.new_from_file_at_size(path, size, size)
    except Exception:
        pass
    return None


def _badge_template() -> str:
    """Tray badge SVG template (assets/tray-badge.svg, else built-in copy)."""
    template = _read_asset_text("tray-badge.svg")
    if template and "{{DIGITS}}" in template and "{{INK}}" in template:
        return template
    return FALLBACK_BADGE_SVG_TEMPLATE


def _badge_template_hash() -> str:
    """Short hash of the badge template (part of the cached SVG filename).

    Hand edits to assets/tray-badge.svg therefore invalidate the panel's icon
    cache immediately instead of showing the old cached SVG.
    """
    return hashlib.sha1(_badge_template().encode("utf-8")).hexdigest()[:8]


def _badge_png_path(icon_dir: str, percent: int) -> str:
    """Path of the cached badge PNG for a percentage (version-tagged)."""
    return os.path.join(icon_dir, f"{BADGE_PNG_PREFIX}{percent}.png")


def _prune_stale_badge_pngs(icon_dir: str) -> None:
    """Delete badge PNG/SVG files from older naming schemes/versions.

    The panel caches tray icons by filename, so files from a previous badge
    version or from an older tray-badge.svg template are never reused and
    would only clutter the cache directory.
    """
    current_svg_prefix = f"{SVG_CACHE_PREFIX}-v{_badge_template_hash()}-"
    try:
        names = os.listdir(icon_dir)
    except OSError:
        return
    for name in names:
        stale = False
        if (name.startswith("jbl-quantum-batt") and name.endswith(".png")
                and not name.startswith(BADGE_PNG_PREFIX)):
            stale = True
        if (name.startswith(SVG_CACHE_PREFIX) and name.endswith(".svg")
                and not name.startswith(current_svg_prefix)):
            stale = True
        if stale:
            try:
                os.remove(os.path.join(icon_dir, name))
            except OSError:
                pass


_DIGIT_FONT = {
    "0": "111101101101111",
    "1": "010110010010111",
    "2": "111001111100111",
    "3": "111001111001111",
    "4": "101101111001001",
    "5": "111100111001111",
    "6": "111100111101111",
    "7": "111001010010010",
    "8": "111101111101111",
    "9": "111101111001111",
}

# 3x5 pixel glyphs for the bottom badge label (e.g. "JBL"), used only in the
# no-Pillow fallback path. The Pillow path renders the label with a real font.
_LABEL_FONT = {
    "J": "001001001101010",
    "B": "110101110101110",
    "L": "100100100100111",
}


def _badge_pixels(
    percent: int, size: int = 64, supersample: int = 3, draw_digits: bool = True,
    label: Optional[str] = None,
) -> bytes:
    """Build RGBA pixels for a battery badge icon showing the percentage.

    Transparent background with a Breeze-style battery outline, a colored
    charge bar and the percentage centered inside the body, so the icon
    blends in with the monochrome system tray icons. Rendered large
    (64x64) and anti-aliased; the panel scales it down crisply.
    """
    big = size * supersample
    buf = bytearray(big * big * 4)

    def in_rrect(x, y, x0, y0, x1, y1, r):
        if x < x0 or x > x1 or y < y0 or y > y1:
            return False
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        dx = x - cx
        dy = y - cy
        return dx * dx + dy * dy <= r * r

    if percent >= 60:
        fill_rgba = (46, 204, 113, 255)   # green
    elif percent >= 20:
        fill_rgba = (241, 196, 15, 255)   # amber
    else:
        fill_rgba = (231, 76, 60, 255)    # red
    stroke_rgba = (208, 213, 220, 240)    # light gray outline (Breeze-like)
    digit_rgba = (244, 247, 250, 255)     # near-white digits
    digit_shadow_rgba = (20, 24, 28, 255)  # dark outline behind digits

    # Geometry in 64x64 final-pixel design coordinates.
    body = (3, 15, 54, 48)     # battery outline rounded rect
    rad = 5.0                  # corner radius
    stroke = 3                 # outline thickness
    nub = (54, 27, 60, 36)     # battery terminal on the right

    bx0, by0 = body[0] * supersample, body[1] * supersample
    bx1, by1 = body[2] * supersample, body[3] * supersample
    ix0, iy0 = bx0 + stroke * supersample, by0 + stroke * supersample
    ix1, iy1 = bx1 - stroke * supersample, by1 - stroke * supersample
    inner_r = max(1.0, rad - stroke) * supersample
    nx0, ny0 = nub[0] * supersample, nub[1] * supersample
    nx1, ny1 = nub[2] * supersample, nub[3] * supersample

    # The charge fill covers the full inner body, growing left-to-right.
    fill_x0, fill_y0 = ix0, iy0
    fill_x1, fill_y1 = ix1, iy1
    fill_w = round((fill_x1 - fill_x0) * max(0, min(100, percent)) / 100)
    fill_w = max(supersample, fill_w) if percent > 0 else 0

    # Digits (pixel font), scaled up, centered inside the battery body.
    text = str(percent)
    dscale = 3  # 3x5 font at 3x; fits even for "100" inside the body
    blk = dscale * supersample           # one font mask cell, in big px
    cell = 3 * blk
    gap = blk
    row_h = 5 * blk
    total_w = len(text) * cell + (len(text) - 1) * gap
    digit_x0 = (bx0 + bx1) // 2 - total_w // 2
    digit_y0 = (by0 + by1) // 2 - row_h // 2

    for y in range(big):
        fy = y + 0.5
        row = y * big
        for x in range(big):
            fx = x + 0.5
            rgba = None
            if in_rrect(fx, fy, nx0, ny0, nx1, ny1, 1.5 * supersample):
                rgba = stroke_rgba
            elif in_rrect(fx, fy, bx0, by0, bx1, by1, rad * supersample):
                if not in_rrect(fx, fy, ix0, iy0, ix1, iy1, inner_r):
                    rgba = stroke_rgba
                elif fill_w and fill_x0 <= fx < fill_x0 + fill_w and fill_y0 <= fy <= fill_y1:
                    rgba = fill_rgba
            if rgba is not None:
                i = (row + x) * 4
                buf[i : i + 4] = bytes(rgba)

    def put(x: int, y: int, rgba) -> None:
        if 0 <= x < big and 0 <= y < big:
            i = (y * big + x) * 4
            buf[i : i + 4] = bytes(rgba)

    if draw_digits:
        def draw_text(x0: int, y0: int, rgba) -> None:
            for idx, char in enumerate(text):
                rows = _DIGIT_FONT.get(char)
                if not rows:
                    continue
                x_off = x0 + idx * (cell + gap)
                for r in range(5):
                    for c in range(3):
                        if rows[r * 3 + c] == "1":
                            for yy in range(blk):
                                py = y0 + r * blk + yy
                                for xx in range(blk):
                                    put(x_off + c * blk + xx, py, rgba)

        # Dark outline so the digits stay readable across the fill/empty edge.
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                if ox or oy:
                    draw_text(digit_x0 + ox * supersample, digit_y0 + oy * supersample, digit_shadow_rgba)
        draw_text(digit_x0, digit_y0, digit_rgba)

    # Bottom label (e.g. "JBL"), smaller than the digits, centered in the
    # free space below the battery body (used only in the no-Pillow fallback).
    if label and draw_digits:
        ltext = str(label).upper()
        ldscale = 2
        lblk = ldscale * supersample
        lcell = 3 * lblk
        lgap = lblk
        lrow_h = 5 * lblk
        ltotal_w = len(ltext) * lcell + (len(ltext) - 1) * lgap
        label_x0 = (bx0 + bx1) // 2 - ltotal_w // 2
        label_y0 = (by1 + big) // 2 - lrow_h // 2
        for idx, char in enumerate(ltext):
            rows = _LABEL_FONT.get(char)
            if not rows:
                continue
            x_off = label_x0 + idx * (lcell + lgap)
            for r in range(5):
                for c in range(3):
                    if rows[r * 3 + c] == "1":
                        for yy in range(lblk):
                            py = label_y0 + r * lblk + yy
                            for xx in range(lblk):
                                put(x_off + c * lblk + xx, py, digit_rgba)

    # Box-downscale to the final size.
    out = bytearray(size * size * 4)
    n = supersample * supersample
    for y in range(size):
        for x in range(size):
            r = g = b = a = 0
            for dy in range(supersample):
                for dx in range(supersample):
                    i = ((y * supersample + dy) * big + (x * supersample + dx)) * 4
                    r += buf[i]
                    g += buf[i + 1]
                    b += buf[i + 2]
                    a += buf[i + 3]
            j = (y * size + x) * 4
            out[j : j + 4] = bytes((r // n, g // n, b // n, a // n))
    return bytes(out)


_BADGE_FONT_CANDIDATES = (
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/ubuntu/Ubuntu-B.ttf",
)


def _load_badge_font(sz: int):
    """Load a bold TrueType font for the badge digits (None if unavailable)."""
    from PIL import ImageFont  # type: ignore

    for cand in _BADGE_FONT_CANDIDATES:
        try:
            return ImageFont.truetype(cand, sz)
        except Exception:
            continue
    try:
        # Pillow >= 10.1 ships a scalable default font
        return ImageFont.load_default(size=sz)
    except TypeError:
        return None


def _draw_badge_digits(img, percent: int) -> None:
    """Draw the percentage into the badge with an anti-aliased font."""
    from PIL import ImageDraw  # type: ignore

    text = str(percent)
    draw = ImageDraw.Draw(img)
    sz = 24
    while sz > 12:
        font = _load_badge_font(sz)
        if font is None:
            return  # keep the blocky pixel-font digits from _badge_pixels
        if draw.textlength(text, font=font) <= 40:
            break
        sz -= 2
    # Centered inside the battery body, over the charge fill. A dark outline
    # keeps the digits readable across the fill/empty boundary.
    try:
        draw.text((29, 32), text, font=font, fill=(244, 247, 250, 255),
                  stroke_width=2, stroke_fill=(20, 24, 28, 255), anchor="mm")
    except TypeError:  # Pillow < 8 without anchor support
        bbox = draw.textbbox((0, 0), text, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((29 - w // 2, 32 - h // 2), text, font=font, fill=(244, 247, 250, 255),
                  stroke_width=2, stroke_fill=(20, 24, 28, 255))


def _draw_badge_label(img, label: str) -> None:
    """Draw a small tag (e.g. "JBL") at the bottom of the badge icon."""
    from PIL import ImageDraw  # type: ignore

    text = str(label)
    draw = ImageDraw.Draw(img)
    sz = 16
    while sz > 8:
        font = _load_badge_font(sz)
        if font is None:
            return  # no font available; leave the badge without a label
        if draw.textlength(text, font=font) <= 40:
            break
        sz -= 2
    # Centered in the free space below the battery body.
    try:
        draw.text((29, 55), text, font=font, fill=(244, 247, 250, 255), anchor="mm")
    except TypeError:  # Pillow < 8 without anchor support
        bbox = draw.textbbox((0, 0), text, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((29 - w // 2, 55 - h // 2), text, font=font, fill=(244, 247, 250, 255))


# --- SVG tray icon (battery level bar + percentage digits, light/dark aware) ----

USE_SVG_ICON = os.environ.get("JBL_TRAY_PNG_ICON") != "1"
_THEME_TTL = 30.0
_theme_cache = (0.0, True)  # (checked_at monotonic, panel_is_dark)

# 7-segment digit map: a=top b=top-right c=bottom-right d=bottom e=bottom-left f=top-left g=middle
_SEGMENTS = {
    "0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg",
    "5": "acdfg", "6": "acdefg", "7": "abc", "8": "abcdefg", "9": "abcdfg",
}


def _detect_dark_panel() -> bool:
    """Best-effort: is the desktop (panel) theme dark? GNOME color-scheme, then KDE
    kdeglobals window background luminance, then GTK theme name. Unknown -> dark."""
    global _theme_cache
    now = time.monotonic()
    if _theme_cache[0] and now - _theme_cache[0] < _THEME_TTL:
        return _theme_cache[1]
    dark: Optional[bool] = None
    try:
        import subprocess
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
            capture_output=True, text=True, timeout=1).stdout.strip()
        if "prefer-dark" in out:
            dark = True
        elif "prefer-light" in out:
            dark = False
    except Exception:
        pass
    if dark is None:
        try:
            import configparser
            cfg = configparser.ConfigParser(interpolation=None, strict=False)
            cfg.optionxform = str  # keep KDE's CamelCase keys
            cfg.read(os.path.expanduser("~/.config/kdeglobals"))
            rgb = [int(v) for v in cfg.get("Colors:Window", "BackgroundNormal").split(",")[:3]]
            dark = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) < 128
        except Exception:
            pass
    if dark is None:
        try:
            import subprocess
            out = subprocess.run(
                ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
                capture_output=True, text=True, timeout=1).stdout.lower()
            if out.strip():
                dark = "dark" in out
        except Exception:
            pass
    dark = True if dark is None else dark
    _theme_cache = (now, dark)
    return dark


def _svg_digit_paths(text: str, y: float, h: float, w: float, gap: float, sw: float) -> str:
    """Stroked 7-segment digits centred on x=64 (font independent)."""
    total = len(text) * w + (len(text) - 1) * gap
    x0 = 64 - total / 2
    d = []
    for i, ch in enumerate(text):
        x = x0 + i * (w + gap)
        l, r, t, m, b = x, x + w, y, y + h / 2, y + h
        seg = {"a": (l, t, r, t), "b": (r, t, r, m), "c": (r, m, r, b), "d": (l, b, r, b),
               "e": (l, m, l, b), "f": (l, t, l, m), "g": (l, m, r, m)}
        for k in _SEGMENTS.get(ch, ""):
            x1, y1, x2, y2 = seg[k]
            d.append(f"M{x1:.1f} {y1:.1f}L{x2:.1f} {y2:.1f}")
    return (f'<path d="{"".join(d)}" fill="none" stroke="currentColor" '
            f'stroke-width="{sw}" stroke-linecap="round"/>')


def _build_badge_svg(percent: int, dark: bool) -> str:
    """Square 128x128 icon: percentage digits above a battery whose fill tracks the level.

    The SVG body comes from assets/tray-badge.svg (hand-editable) with the
    {{INK}}, {{FILL}}, {{BAR_WIDTH}} and {{DIGITS}} placeholders filled in.
    Falls back to a built-in copy of the default template when the assets
    folder is missing.
    """
    percent = max(0, min(100, int(percent)))
    ink = "#f2f2f2" if dark else "#2b2b2b"
    fill = "#3fbf5a" if percent >= 50 else ("#f0a500" if percent >= 20 else "#e5484d")
    bar_w = 86.0 * percent / 100.0
    digits = _svg_digit_paths(str(percent), y=12, h=48, w=30 if percent < 100 else 22,
                              gap=14 if percent < 100 else 12, sw=8)
    return (_badge_template()
            .replace("{{INK}}", ink)
            .replace("{{FILL}}", fill)
            .replace("{{BAR_WIDTH}}", f"{bar_w:.1f}")
            .replace("{{DIGITS}}", digits))


def _badge_svg_path(icon_dir: str, percent: int, dark: bool) -> str:
    """Cached SVG path; the template hash forces a new name after asset edits."""
    return os.path.join(
        icon_dir,
        f"{SVG_CACHE_PREFIX}-v{_badge_template_hash()}-"
        f"{'dark' if dark else 'light'}-{percent}.svg",
    )


def _write_badge_svg(percent: int, path: str, dark: bool) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_build_badge_svg(percent, dark))
        return True
    except OSError:
        return False


def _write_badge_png(percent: int, path: str, label: Optional[str] = None) -> bool:
    """Write the numeric badge icon as a PNG file. Returns True on success."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    size = 64
    try:
        from PIL import Image  # type: ignore

        # Battery outline + charge bar; digits drawn with a real font below.
        rgba = _badge_pixels(percent, size, draw_digits=False)
        img = Image.frombytes("RGBA", (size, size), rgba)
        _draw_badge_digits(img, percent)
        if label:
            _draw_badge_label(img, label)
        img.save(path)
        return True
    except ImportError:
        pass

    # Fallback: blocky pixel-font digits + minimal PNG writer (zlib + struct).
    rgba = _badge_pixels(percent, size, label=label)
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    raw = b""
    for y in range(size):
        raw += b"\x00" + rgba[y * size * 4 : (y + 1) * size * 4]
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", ihdr))
        f.write(chunk(b"IDAT", zlib.compress(raw, 9)))
        f.write(chunk(b"IEND", b""))
    return True


# --- Battery history + runtime estimate ----------------------------------------


def _fmt_hours(hours: float) -> str:
    """Compact duration for estimates: 45m, 2h 05m, 3d."""
    minutes = max(0, int(round(hours * 60)))
    if minutes >= 60 * 48:
        return f"{minutes // (60 * 24)}d"
    h, m = divmod(minutes, 60)
    if h == 0:
        return f"{m}m"
    if h >= 10:
        return f"{h}h"
    return f"{h}h {m:02d}m"


class BatteryHistory:
    """Battery percentage history: CSV log + drain-rate runtime estimate.

    The CSV (HISTORY_CSV) gets one row per percentage change, so it stays
    small while still capturing the discharge curve. The runtime estimate
    is a least-squares slope of percent over time across the recent
    window; it needs a few minutes of data before it appears.
    """

    WINDOW_SECONDS = 30 * 60  # regression window
    MIN_SPAN_SECONDS = 5 * 60  # minimum data span for an estimate
    MIN_RATE = 0.5  # |%/h| below this counts as "no clear trend"
    CHARGING_WINDOW_SECONDS = 15 * 60  # short trend window for charging inference

    def __init__(self, csv_path: str = HISTORY_CSV, enabled: bool = True):
        self.csv_path = csv_path
        self.enabled = enabled
        self._samples: list = []  # (unix_ts, percent), newest last
        self._last_percent: Optional[int] = None
        self._log_error_reported = False
        if self.enabled:
            try:
                os.makedirs(os.path.dirname(self.csv_path), exist_ok=True)
            except OSError:
                pass
            self._load_recent_tail()

    def _load_recent_tail(self) -> None:
        """Seed the in-memory samples from a previous session (recent rows)."""
        try:
            cutoff = time.time() - 2 * self.WINDOW_SECONDS
            with open(self.csv_path, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.strip().split(",")
                    if len(parts) < 3 or not parts[0][:1].isdigit():
                        continue  # header or malformed line
                    try:
                        ts, percent = float(parts[0]), int(parts[2])
                    except ValueError:
                        continue
                    if ts >= cutoff:
                        self._samples.append((ts, percent))
            if self._samples:
                self._last_percent = self._samples[-1][1]
                _log(f"Battery history: {len(self._samples)} recent samples loaded from {self.csv_path}")
        except OSError:
            pass  # no history yet

    def record(self, percent: int) -> None:
        """Record a battery reading; appends a CSV row on every change."""
        now = time.time()
        if self._last_percent != percent:
            self._append_csv(now, percent)
            self._last_percent = percent
        self._samples.append((now, percent))
        if len(self._samples) > 4096:
            cutoff = now - 4 * self.WINDOW_SECONDS
            self._samples = [s for s in self._samples if s[0] >= cutoff] or self._samples[-1:]

    def _append_csv(self, ts: float, percent: int) -> None:
        if not self.enabled:
            return
        try:
            new_file = not os.path.exists(self.csv_path)
            with open(self.csv_path, "a", encoding="utf-8") as f:
                if new_file:
                    f.write("unix_timestamp,iso_time,percent\n")
                iso = datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%S")
                f.write(f"{ts:.0f},{iso},{percent}\n")
        except OSError as e:
            if not self._log_error_reported:
                _log(f"Cannot write battery history {self.csv_path}: {e}")
                self._log_error_reported = True

    def drain_rate_per_hour(self) -> Optional[float]:
        """Least-squares battery slope in %/hour over the recent window.

        Negative = discharging, positive = charging. None when there is
        not enough data yet.
        """
        now = time.time()
        window = [s for s in self._samples if s[0] >= now - self.WINDOW_SECONDS]
        if len(window) < 2:
            return None
        t0 = window[0][0]
        if window[-1][0] - t0 < self.MIN_SPAN_SECONDS:
            return None
        xs = [(t - t0) / 3600.0 for t, _ in window]
        ys = [p for _, p in window]
        n = float(len(xs))
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        denom = sum((x - mean_x) ** 2 for x in xs)
        if denom <= 0:
            return None
        return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom

    def charging_inferred(self) -> Optional[bool]:
        """Inferred charging state from the battery trend.

        The dongle does not expose a charging flag over HID (verified, see
        docs/HID_Reports.md), so charging is inferred: True = charging
        (battery rising), False = on battery (falling), None = not enough
        data / no clear trend yet.
        """
        rate = self.drain_rate_per_hour()
        if rate is not None:
            if rate >= self.MIN_RATE:
                return True
            if rate <= -self.MIN_RATE:
                return False
        # Short-window fallback before the regression window has enough span:
        # any net change of >= 1 % within the recent window counts as a trend.
        now = time.time()
        window = [s for s in self._samples if s[0] >= now - self.CHARGING_WINDOW_SECONDS]
        if len(window) >= 2 and window[-1][0] > window[0][0]:
            delta = window[-1][1] - window[0][1]
            if delta >= 1:
                return True
            if delta <= -1:
                return False
        return None

    def summary(self, percent: Optional[int]) -> tuple:
        """(menu_line, tooltip_line) derived from the current drain rate."""
        rate = self.drain_rate_per_hour()
        if rate is None:
            return None, None
        if rate <= -self.MIN_RATE and percent is not None:
            left = _fmt_hours(percent / -rate)
            return (f"Est. remaining: ~{left} ({rate:+.1f}%/h)",
                    f"Drain rate: {rate:+.1f}%/h -> est. ~{left} left")
        if rate >= self.MIN_RATE:
            # Charging is shown in the quick popup from the battery trend (no
            # HID flag exists); keep the Advanced estimate row neutral while
            # charging so it does not repeat "Charging".
            return None, None
        return None, f"Drain rate: {rate:+.1f}%/h"


@dataclass
class BatterySample:
    percent: int
    source: str
    raw_hex: str
    ts: float


@dataclass
class MuteSample:
    is_toggle: bool  # True if it's a toggle (0x02), False if it's a state (0x00)
    muted: bool  # True if muted, False if unmuted
    source: str
    raw_hex: str
    ts: float


@dataclass
class StatusSample:
    """Extra headset state from vendor event reports (Quantum 810 map)."""

    anc: Optional[int] = None  # 0=off, 1=on, 2=talk-through
    mic_muted: Optional[bool] = None
    mix: Optional[int] = None  # 0..16, 0=full chat, 0x10=full game
    lights: Optional[bool] = None
    sidetone: Optional[int] = None  # 0=off, 1=low, 2=mid, 3=high
    auto_power_off: Optional[int] = None  # 5-min units: 0=off, 6=30 min, 12=1 h, 24=2 h
    power_marker: bool = False  # 0x03/0x09 power-on markers
    source: str = ""
    raw_hex: str = ""
    ts: float = 0.0

    ANC_NAMES = {0: "off", 1: "on", 2: "talk-through"}
    SIDETONE_NAMES = {0: "off", 1: "low", 2: "mid", 3: "high"}
    AUTO_POWER_OFF_NAMES = {0: "off", 6: "30 min", 12: "1 h", 24: "2 h"}

    def anc_label(self) -> Optional[str]:
        if self.anc is None:
            return None
        return self.ANC_NAMES.get(self.anc, f"0x{self.anc:02x}")

    def mix_label(self) -> Optional[str]:
        if self.mix is None:
            return None
        m = max(0, min(16, self.mix))
        if m <= 2:
            return f"chat ({m}/16)"
        if m >= 14:
            return f"game ({m}/16)"
        return f"balanced ({m}/16)"


class HidrawBatteryReader:
    # HIDIOCGFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x07, len);
    # used to poll the Quantum 810 battery via feature report 0x49.
    _HIDIOCGFEATURE = (3 << 30) | (0x48 << 8) | 0x07
    # HIDIOCSFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x06, len);
    # used to send commands (ANC 0x46, lights 0x4b, sidetone 0x5d).
    _HIDIOCSFEATURE = (3 << 30) | (0x48 << 8) | 0x06

    def __init__(self, path: str):
        self.path = path
        self._fd: Optional[int] = None
        self._can_feature_read = False  # set when the node is opened read/write
        self._feature_poll_ok: Optional[bool] = None  # None = not tried yet
        self._last_battery_poll = 0.0
        self._force_battery_poll = False  # set on headset power-on (event-driven mode)
        # One request in flight, like QuantumENGINE's per-device lock. RLock so a lighting
        # burst can hold it across all of its SETs while the nested calls re-enter.
        self._io_lock = threading.RLock()

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except Exception:
                pass
        self._fd = None
        self._armed_at = 0.0  # fresh node: lighting arming must run again

    def _ioctl_locked(self, request: int, buf, blocking: bool = True):
        """Serialize every HID control request (SET/GET feature)."""
        if not self._io_lock.acquire(blocking):
            raise BlockingIOError(errno.EAGAIN, "HID request in flight")
        try:
            return fcntl.ioctl(self._fd, request, buf, True)
        finally:
            self._io_lock.release()

    def _ensure_open(self) -> None:
        if self._fd is not None:
            return
        # Read/write access is required for the GET_FEATURE ioctl used to poll
        # the battery on the Quantum 810; fall back to read-only (then polling
        # stays disabled).
        try:
            self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
            self._can_feature_read = True
        except PermissionError:
            self._fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
            self._can_feature_read = False
            _log(f"No write access to {self.path}; battery polling disabled")
        except FileNotFoundError:
            # Node vanished (dongle replugged / kernel driver detached):
            # drop the stale path so the app re-scans for a new node.
            self.path = None
            raise

    def poll(self) -> Optional[BatterySample]:
        """Poll for battery updates. Also checks for mute in the same read."""
        try:
            self._ensure_open()
        except Exception:
            self.close()
            return None

        last_battery: Optional[BatterySample] = None
        # Drain available packets (non-blocking) to get the latest updates.
        for _ in range(32):
            try:
                data = os.read(self._fd, 64)  # type: ignore[arg-type]
                if not data:
                    break
                # Check for battery
                percent = parse_battery_from_packet(data)
                if percent is not None:
                    last_battery = BatterySample(
                        percent=percent,
                        source=f"hidraw:{self.path}",
                        raw_hex=" ".join(f"{b:02x}" for b in data[:8]),
                        ts=time.time(),
                    )
                # Also check for mute (but don't return it here, handled separately)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                # Device went away / permission error / etc. Reopen next time.
                self.close()
                return None
            except Exception:
                self.close()
                return None

        # Quantum 810: the battery can also be polled directly with feature
        # report 0x49, so fresh data arrives even when the headset is quiet.
        if last_battery is None:
            percent = self._poll_feature_battery()
            if percent is not None:
                last_battery = BatterySample(
                    percent=percent,
                    source=f"hidraw-feat:{self.path}",
                    raw_hex="feature 0x49",
                    ts=time.time(),
                )

        return last_battery

    def _poll_feature_battery(self) -> Optional[int]:
        """GET_REPORT(Feature 0x49): direct battery % (JBL Quantum 810).

        The node must echo the requested report ID. Some reports on this
        device do not answer GET_REPORT and the kernel then leaves stale data
        in the buffer, so a mismatching echo disables polling.
        """
        if not (self._can_feature_read and self._fd is not None):
            return None
        if self._feature_poll_ok is False:
            return None
        now = time.monotonic()
        if BATTERY_POLL_INTERVAL > 0:
            if now - self._last_battery_poll < BATTERY_POLL_INTERVAL:
                return None
        elif self._last_battery_poll != 0.0 and not self._force_battery_poll:
            return None  # event-driven: 0x08 events carry the level; GET once per attach/power-on
        prev_poll = self._last_battery_poll
        self._last_battery_poll = now
        buf = bytearray(2)
        buf[0] = BATTERY_FEATURE_REPORT_ID
        request = self._HIDIOCGFEATURE | (len(buf) << 16)
        try:
            self._ioctl_locked(request, buf, blocking=False)
        except BlockingIOError:
            self._last_battery_poll = prev_poll  # another request in flight; try next tick
            return None
        except OSError as e:
            if self._feature_poll_ok is not False:
                _log(f"Feature 0x49 poll failed on {self.path} ({e}); direct battery polling disabled")
            self._feature_poll_ok = False
            return None
        if buf[0] != BATTERY_FEATURE_REPORT_ID:
            if self._feature_poll_ok is not False:
                _log(f"Feature 0x49 echo mismatch on {self.path} (got 0x{buf[0]:02x}); direct battery polling disabled")
            self._feature_poll_ok = False
            return None
        if self._feature_poll_ok is not True:
            _log("Direct battery polling active (feature report 0x49)")
        self._feature_poll_ok = True
        self._force_battery_poll = False
        percent = buf[1]
        if 0 <= percent <= 100:
            return int(percent)
        return None

    def poll_all(self) -> tuple[Optional[BatterySample], Optional[MuteSample], Optional[StatusSample]]:
        """Poll for battery, mute and extra status in a single read pass."""
        try:
            self._ensure_open()
        except Exception:
            self.close()
            return None, None, None

        last_battery: Optional[BatterySample] = None
        last_mute: Optional[MuteSample] = None
        last_status: Optional[StatusSample] = None
        saw_power_marker = False
        # Drain available packets (non-blocking) to get the latest updates.
        for _ in range(32):
            try:
                data = os.read(self._fd, 64)  # type: ignore[arg-type]
                if not data:
                    break
                # Check for battery
                percent = parse_battery_from_packet(data)
                if percent is not None:
                    last_battery = BatterySample(
                        percent=percent,
                        source=f"hidraw:{self.path}",
                        raw_hex=" ".join(f"{b:02x}" for b in data[:8]),
                        ts=time.time(),
                    )
                # Check for mute
                mute_info = parse_mute_from_packet(data)
                if mute_info is not None:
                    is_toggle, is_muted = mute_info
                    last_mute = MuteSample(
                        is_toggle=is_toggle,
                        muted=is_muted,
                        source=f"hidraw:{self.path}",
                        raw_hex=" ".join(f"{b:02x}" for b in data[:8]),
                        ts=time.time(),
                    )
                # Extra state: ANC / lights / game-chat mix / power markers
                status_info = parse_status_from_packet(data)
                if status_info is not None:
                    last_status = status_info
                    if status_info.power_marker:
                        saw_power_marker = True
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                self.close()
                return None, None, None
            except Exception:
                self.close()
                return None, None, None

        # Quantum 810: rate-limited direct battery poll (feature 0x49).
        if last_battery is None:
            percent = self._poll_feature_battery()
            if percent is not None:
                last_battery = BatterySample(
                    percent=percent,
                    source=f"hidraw-feat:{self.path}",
                    raw_hex="feature 0x49",
                    ts=time.time(),
                )

        if saw_power_marker:
            # The power-on burst (02,03,06,07,08,09,10) ends with 0x10: don't let a later
            # event overwrite the marker.
            if last_status is None:
                last_status = StatusSample(source=f"hidraw:{self.path}", ts=time.time())
            last_status.power_marker = True

        return last_battery, last_mute, last_status

    # -- controls / extras -------------------------------------------------------

    def send_feature(self, rid: int, value: int) -> bool:
        """SET_REPORT(Feature, [rid, value]). CHANGES DEVICE STATE.

        Known commands (Quantum 810, confirmed in HeadsetControl #357
        captures): 0x46 ANC (0=off/1=on/2=talk-through), 0x4b lights,
        0x5d sidetone (0=off/1=low/2=mid/3=high), 0x75 auto power off
        (0=off/6=30 min/12=1 h/24=2 h; pcaps/07).
        """
        if self._fd is None:
            try:
                self._ensure_open()
            except Exception:
                return False
        if not self._can_feature_read or self._fd is None:
            _log("hidraw not opened read/write; cannot send feature report")
            return False
        buf = bytes([rid, value])
        try:
            self._ioctl_locked(self._HIDIOCSFEATURE | (len(buf) << 16), buf)
            return True
        except OSError as e:
            _log(f"SET feature 0x{rid:02x} failed on {self.path}: {e}")
            return False

    def send_feature_bytes(self, data: bytes, delay: float = 0.0) -> bool:
        """SET_REPORT(Feature, data) with data[0] = report ID (raw length).

        Used by the lighting table writes (0x4c/0x4d are 4/8-byte reports).
        `delay` pauses after the write: the lighting sequence must not be
        sent back-to-back or the dongle/2.4 GHz link can drop reports.
        CHANGES DEVICE STATE.
        """
        if self._fd is None:
            try:
                self._ensure_open()
            except Exception:
                return False
        if self._fd is None or not self._can_feature_read:
            _log("hidraw not opened read/write; cannot send feature report")
            return False
        try:
            self._ioctl_locked(self._HIDIOCSFEATURE | (len(data) << 16), bytes(data))
            if delay > 0:
                time.sleep(delay)
            return True
        except OSError as e:
            _log(f"SET feature 0x{data[0]:02x} failed on {self.path}: {e}")
            return False

    def arm_lighting(self, force: bool = False) -> bool:
        """Run the QuantumENGINE connect-time GET round that enables lighting.

        Verified live: without this round the dongle accepts the lighting
        SETs but the headset ignores them. The GETs are read-only; the armed
        state persists for at least several minutes, so the round is skipped
        while fresh (LIGHT_ARM_TTL) to keep color changes snappy - `force`
        re-runs it regardless.
        """
        if self._fd is None:
            try:
                self._ensure_open()
            except Exception:
                return False
        if self._fd is None or not self._can_feature_read:
            return False
        now = time.time()
        if not force and now - getattr(self, "_armed_at", 0.0) < LIGHT_ARM_TTL:
            return True
        answered = 0
        for rid in LIGHT_ARM_GET_RIDS:
            if self.read_feature(rid, LIGHT_ARM_GET_LENGTHS.get(rid, 2)) is not None:
                answered += 1
        if answered > 0:
            self._armed_at = now
        return answered > 0

    def read_feature(self, rid: int, length: int = 16) -> Optional[bytes]:
        """GET_REPORT(Feature, rid) - read-only."""
        if self._fd is None:
            try:
                self._ensure_open()
            except Exception:
                return None
        if self._fd is None or not self._can_feature_read:
            return None
        buf = bytearray(length)
        buf[0] = rid
        try:
            n = self._ioctl_locked(self._HIDIOCGFEATURE | (length << 16), buf)
        except OSError:
            return None
        if n and n > 0:
            return bytes(buf[:n])
        return None

    def read_serial(self) -> Optional[str]:
        """ASCII part/serial string from feature 0x61 (Quantum 810)."""
        feat = self.read_feature(0x61, 32)
        if feat and len(feat) > 2:
            text = feat[1:].rstrip(b"\x00").decode("ascii", errors="replace").strip()
            if text and any(c.isalnum() for c in text):
                return text
        return None

    def read_state(self) -> Optional[StatusSample]:
        """Read the current headset state via feature reports.

        All mappings verified live (GET report id = SET id - 1):
          0x45 -> ANC      [0x45, 0=off/1=on/2=talk-through] (mirrors SET 0x46)
          0x4a -> lights   [0x4a, 0=off/1=on]                (mirrors SET 0x4b)
          0x62 -> mix      [0x62, 0..16]                     (mirrors event 0x10)
          0x67 -> mic      [0x67, 1=on, 0=muted]             (mirrors event 0x06)
          0x5c -> sidetone [0x5c, 0=off/1=low/2=mid/3=high]  (mirrors SET 0x5d)
          0x75 -> auto-power-off [0x75, 0=off/6=30min/12=1h/24=2h] (same id GET/SET)
        Returns a StatusSample; individual fields stay None when a read
        fails or the echoed report id does not match.
        """
        if self._fd is None:
            try:
                self._ensure_open()
            except Exception:
                return None
        if self._fd is None or not self._can_feature_read:
            return None

        sample = StatusSample(
            source=f"hidraw-feat:{self.path}",
            raw_hex="features 0x45/0x67/0x4a/0x62/0x5c/0x75",
            ts=time.time(),
        )
        feat = self.read_feature(0x45, 2)
        if feat and feat[0] == 0x45 and feat[1] in (0, 1, 2):
            sample.anc = int(feat[1])
        feat = self.read_feature(0x67, 2)
        if feat and feat[0] == 0x67 and feat[1] in (0, 1):
            # 0x67 mirrors event 0x06 exactly: 1 = mic on, 0 = mic off (muted).
            sample.mic_muted = (feat[1] == 0)
        feat = self.read_feature(0x4A, 2)
        if feat and feat[0] == 0x4A and feat[1] in (0, 1):
            sample.lights = (feat[1] == 1)
        feat = self.read_feature(0x62, 2)
        if feat and feat[0] == 0x62 and 0 <= feat[1] <= 16:
            sample.mix = int(feat[1])
        feat = self.read_feature(0x5C, 2)
        if feat and feat[0] == 0x5C and feat[1] in (0, 1, 2, 3):
            sample.sidetone = int(feat[1])
        feat = self.read_feature(0x75, 2)
        if feat and feat[0] == 0x75 and feat[1] in (0x00, 0x06, 0x0C, 0x18):
            sample.auto_power_off = int(feat[1])
            _log(f"GET 0x75 auto power off: {StatusSample.AUTO_POWER_OFF_NAMES.get(feat[1], feat[1])}")
        return sample


class PyUsbBatteryReader:
    """
    PyUSB reader intentionally mirrors the known-good logic from `jbl_battery_simple.py`:
    - find device by VID/PID
    - (best-effort) detach kernel driver on interface 3
    - claim interface 3
    - read endpoint device[0][(3,0)][0] with timeout
    """

    def __init__(self, timeout_ms: int = 1000):
        self.timeout_ms = timeout_ms
        self._usb = None
        self._device = None
        self._endpoint = None
        self._claimed = False
        self._interface_num: int = 3  # vendor HID interface on the 810
        self.last_error: Optional[str] = None
        self._claim_logged = False

    def close(self) -> None:
        if self._usb is not None and self._device is not None and self._claimed:
            try:
                self._usb.util.release_interface(self._device, self._interface_num)
            except Exception:
                pass
        self._usb = None
        self._device = None
        self._endpoint = None
        self._claimed = False
        self.last_error = None

    def _ensure_ready(self) -> bool:
        if self._device is not None and self._endpoint is not None:
            return True
        try:
            import usb.core  # type: ignore
            import usb.util  # type: ignore

            self._usb = type("USB", (), {"core": usb.core, "util": usb.util})
            # Quantum 810 (0x2069) dongle.
            dev = None
            for pid in KNOWN_PRODUCT_IDS:
                dev = usb.core.find(idVendor=VENDOR_ID, idProduct=pid)
                if dev is not None:
                    break
            if dev is None:
                self.last_error = "Device not found"
                return False
            # Vendor HID interface on the Quantum 810.
            self._interface_num = 5

            try:
                # Mirror `jbl_battery_simple.py`: best-effort detach if active.
                # Never on the 810: detaching removes its hidraw node (the
                # only reader that works there) until the dongle is replugged.
                if dev.idProduct != 0x2069 and dev.is_kernel_driver_active(self._interface_num):
                    dev.detach_kernel_driver(self._interface_num)
            except Exception:
                pass

            # Mirror `jbl_battery_simple.py`: claim the vendor HID interface.
            try:
                usb.util.claim_interface(dev, self._interface_num)
            except Exception as e:
                self.last_error = f"Error claiming interface {self._interface_num}: {e}"
                self._claimed = False
                return False

            self._claimed = True

            endpoint = dev[0][(self._interface_num, 0)][0]
            self._device = dev
            self._endpoint = endpoint
            self.last_error = None
            if not self._claim_logged:
                self._claim_logged = True
                _log(
                    f"pyusb: claimed interface {self._interface_num}; battery updates when the headset sends traffic"
                    " (tip: replug the dongle once so its hidraw node returns and direct polling activates)"
                )
            return True
        except Exception:
            self.last_error = "Failed to initialize pyusb"
            self.close()
            return False

    def poll(self) -> Optional[BatterySample]:
        if not self._ensure_ready():
            return None

        try:
            dev = self._device
            ep = self._endpoint
            if dev is None or ep is None:
                return None
            data = dev.read(ep.bEndpointAddress, ep.wMaxPacketSize, self.timeout_ms)
            data_bytes = bytes(data)
            percent = parse_battery_from_packet(data_bytes)
            if percent is None:
                return None
            return BatterySample(
                percent=percent,
                source="pyusb",
                raw_hex=" ".join(f"{b:02x}" for b in data_bytes[:8]),
                ts=time.time(),
            )
        except Exception as e:
            # Treat timeouts like "no new data yet", and reset on other errors.
            try:
                if hasattr(e, "errno") and e.errno == 110:  # ETIMEDOUT in PyUSB
                    return None
            except Exception:
                pass
            # Re-init next time.
            self.last_error = str(e)
            self.close()
            return None

    def poll_all(self) -> tuple[Optional[BatterySample], Optional[MuteSample]]:
        """Poll for both battery and mute updates, draining multiple packets like hidraw."""
        try:
            if not self._ensure_ready():
                return None, None

            last_battery: Optional[BatterySample] = None
            last_mute: Optional[MuteSample] = None
            
            # Drain multiple packets (non-blocking) to get the latest updates
            # Similar to hidraw implementation, but with reasonable timeout
            # Read a few packets with short timeout, then one with longer timeout
            for i in range(5):
                try:
                    dev = self._device
                    ep = self._endpoint
                    if dev is None or ep is None:
                        break
                    # Use shorter timeout for first few reads (non-blocking)
                    timeout_ms = 50 if i < 4 else self.timeout_ms
                    data = dev.read(ep.bEndpointAddress, ep.wMaxPacketSize, timeout_ms)
                    data_bytes = bytes(data)
                    
                    # Check for battery
                    percent = parse_battery_from_packet(data_bytes)
                    if percent is not None:
                        last_battery = BatterySample(
                            percent=percent,
                            source="pyusb",
                            raw_hex=" ".join(f"{b:02x}" for b in data_bytes[:8]),
                            ts=time.time(),
                        )
                    
                    # Check for mute
                    mute_info = parse_mute_from_packet(data_bytes)
                    if mute_info is not None:
                        is_toggle, is_muted = mute_info
                        last_mute = MuteSample(
                            is_toggle=is_toggle,
                            muted=is_muted,
                            source="pyusb",
                            raw_hex=" ".join(f"{b:02x}" for b in data_bytes[:8]),
                            ts=time.time(),
                        )
                except Exception as e:
                    # Timeout is expected when no more data
                    try:
                        if hasattr(e, "errno") and e.errno == 110:  # ETIMEDOUT
                            # On timeout, return what we have so far
                            if last_battery is not None or last_mute is not None:
                                return last_battery, last_mute
                            # If no data yet and it's the last read, break
                            if i >= 4:
                                break
                            # Otherwise continue to next read
                            continue
                    except Exception:
                        pass
                    # Other errors - stop reading and return what we have
                    break
            
            return last_battery, last_mute
        except Exception as e:
            try:
                if hasattr(e, "errno") and e.errno == 110:  # ETIMEDOUT
                    return None, None
            except Exception:
                pass
            self.last_error = str(e)
            self.close()
            return None, None


class CallMonitor:
    """Watch PulseAudio/PipeWire-pulse capture streams for call apps.

    Event-driven like the rest of the tray: a `pactl subscribe` child process
    signals source-output changes, which are coalesced
    (CALL_CAPTURE_QUERY_DEBOUNCE) into one `pactl list source-outputs` query on
    a worker thread. Falls back to polling when `pactl subscribe` is unusable,
    restarts the child when the audio server goes away (PipeWire restart), and
    disables itself with one log line when `pactl` is missing.

    Results are delivered as `on_change(active, label)` on the GTK main loop
    via `glib_idle_add` (the same pattern the lighting worker uses).
    """

    def __init__(self, on_change, patterns=DEFAULT_CALL_APP_PATTERNS,
                 any_mic: bool = False, glib_idle_add=None):
        self.on_change = on_change
        self.patterns = tuple(patterns)
        self.any_mic = bool(any_mic)
        self._glib_idle_add = glib_idle_add
        self._stop = threading.Event()
        self._proc = None
        self._thread: Optional[threading.Thread] = None
        self._last_active = False
        self._last_label: Optional[str] = None

    # -- public API ---------------------------------------------------------
    def start(self) -> bool:
        """Start watching; returns False (with one log line) when `pactl` is missing."""
        if not self._pactl_available():
            _log("Call lights: pactl not found (PulseAudio/PipeWire-pulse CLI); "
                 "call detection disabled")
            return False
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="jbl-call-watch")
        self._thread.start()
        return True

    def stop(self) -> None:
        """Stop watching and terminate the `pactl subscribe` child."""
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    # -- internals ----------------------------------------------------------
    @staticmethod
    def _pactl_available() -> bool:
        if shutil.which("pactl"):
            return True
        try:  # minimal PATHs can hide it from shutil.which
            return subprocess.run(["pactl", "--version"], capture_output=True,
                                  timeout=2).returncode == 0
        except Exception:
            return False

    def _query_streams(self) -> Optional[list]:
        """One `pactl list source-outputs` query; None when the query failed."""
        try:
            out = subprocess.run(["pactl", "list", "source-outputs"],
                                 capture_output=True, text=True, timeout=2,
                                 env=pactl_env())
        except Exception:
            return None
        if out.returncode != 0:
            return None
        return parse_pactl_source_outputs(out.stdout)

    def _evaluate(self) -> None:
        """Recompute the call state from the live capture streams."""
        streams = self._query_streams()
        if streams is None:
            return  # query failed: keep the last known state
        calls = [s for s in streams
                 if source_output_is_call(s, self.patterns, self.any_mic)]
        active = bool(calls)
        labels = sorted({call_app_label(s) for s in calls})
        label = ", ".join(labels) if labels else None
        if active == self._last_active and label == self._last_label:
            return
        self._last_active = active
        self._last_label = label
        _log(f"Call lights: {'call started' if active else 'call ended'}"
             + (f" ({label})" if label else ""))
        if self._glib_idle_add is not None:
            try:
                self._glib_idle_add(self.on_change, active, label)
            except Exception:
                pass
        else:
            self.on_change(active, label)


    def _watch_subscription(self, proc) -> bool:
        """Read `pactl subscribe` events until EOF / stop.

        Returns True when at least one source-output event was seen (the audio
        server went away afterwards -> caller retries), False when the stream
        produced nothing usable (-> caller falls back to polling).
        """
        saw_output = False
        deadline = None
        while not self._stop.is_set():
            timeout = 0.25
            if deadline is not None:
                timeout = max(0.0, min(timeout, deadline - time.monotonic()))
            try:
                ready, _, _ = select.select([proc.stdout], [], [], timeout)
            except Exception:
                ready = []
            if ready:
                try:
                    line = proc.stdout.readline()
                except Exception:
                    line = ""
                if not line:
                    return saw_output
                if "source-output" in line:
                    saw_output = True
                    deadline = time.monotonic() + CALL_CAPTURE_QUERY_DEBOUNCE
                continue
            if proc.poll() is not None:
                return saw_output
            if deadline is not None and time.monotonic() >= deadline:
                deadline = None
                self._evaluate()
        return saw_output

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            self._evaluate()
            self._stop.wait(CALL_POLL_FALLBACK_SECONDS)

    def _run(self) -> None:
        # Initial query so a call already running at tray start is caught.
        self._evaluate()
        while not self._stop.is_set():
            try:
                proc = subprocess.Popen(
                    ["pactl", "subscribe"], stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, bufsize=1,
                    env=pactl_env())
            except Exception as e:
                _log(f"Call lights: pactl subscribe unavailable ({e}); "
                     f"polling every {CALL_POLL_FALLBACK_SECONDS:.0f}s")
                self._poll_loop()
                return
            self._proc = proc
            subscribed = self._watch_subscription(proc)
            self._proc = None
            try:
                proc.terminate()
            except Exception:
                pass
            if self._stop.is_set():
                return
            if not subscribed:
                _log("Call lights: pactl subscribe gave no events; "
                     f"polling every {CALL_POLL_FALLBACK_SECONDS:.0f}s")
                self._poll_loop()
                return
            # The audio server went away (PipeWire restart): retry after a pause.
            self._stop.wait(2.0)
            if not self._stop.is_set():
                self._evaluate()


class BatteryTrayApp:
    def __init__(self, refresh_seconds: float, prefer_pyusb: bool, pyusb_detach: bool, numeric_icon: bool = True, enable_controls: bool = True, notifications: bool = True, notify_mute: bool = False, lighting_delay: float = LIGHT_SET_DELAY, lighting_reset_segments: int = LIGHT_RESET_SEGMENTS, lights_off_threshold: int = LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT, call_lights: bool = True, call_color: tuple = CALL_LIGHT_COLOR, call_apps: Optional[tuple] = None, call_any_mic: bool = False, call_hangover: float = CALL_HANGOVER_SECONDS, call_lights_only: bool = False, call_lights_keep_off: bool = False, call_lights_min_battery: int = 0):
        self.refresh_seconds = max(0.2, refresh_seconds)
        self.prefer_pyusb = prefer_pyusb

        self.Gtk, self.GLib, self.Gdk, self.AppIndicator = _import_appindicator()

        # Match the installed desktop entry / icon ("jbl-quantum810-tray") so
        # Wayland/X11 compositors resolve the app icon for our windows instead
        # of falling back to the default theme icon.
        try:
            self.GLib.set_prgname("jbl-quantum810-tray")
        except Exception:
            pass
        try:
            self.Gdk.set_program_class("jbl-quantum810-tray")
        except Exception:
            pass

        self.last_sample: Optional[BatterySample] = None
        self.last_mute_sample: Optional[MuteSample] = None
        self.last_status_sample: Optional[StatusSample] = None
        self._last_label: Optional[str] = None
        self._last_logged_error: Optional[str] = None
        self._last_logged_percent: Optional[int] = None
        self._is_muted: bool = False

        # Extra headset state (Quantum 810 event map):
        self.enable_controls: bool = enable_controls
        self._anc: Optional[int] = None        # 0=off, 1=on, 2=talk-through
        self._mix: Optional[int] = None        # 0..16
        self._lights_on: Optional[bool] = None
        self._serial: Optional[str] = None
        self._serial_tried: bool = False
        self._last_logged_anc: Optional[int] = None
        self._last_logged_mix: Optional[int] = None
        self._sidetone: Optional[int] = None  # 0=off, 1=low, 2=mid, 3=high
        self._last_logged_sidetone: Optional[int] = None
        self._auto_power_off: Optional[int] = None  # 5-min units: 0=off, 6=30 min, 12=1 h, 24=2 h
        self._last_logged_auto_power_off: Optional[int] = None

        # Lighting write tuning (see --lighting-delay / --lighting-reset-
        # segments) + worker state (rapid clicks are coalesced, a lights
        # toggle aborts an in-flight write so the toggle stays authoritative).
        self.lighting_delay = max(0.0, float(lighting_delay))
        self.lighting_reset_segments = max(1, int(lighting_reset_segments))
        self._lighting_busy = False
        self._lighting_pending: Optional[dict] = None
        self._lighting_abort = False
        # In-memory lighting table (element 0 = logo, 1 = ring -> list of
        # LIGHT_SEGMENTS colors). There is no read-back for the table, so it
        # is session-only; initialized to the QuantumENGINE factory table.
        self._lighting_table = self._factory_lighting_table()
        # Selected lighting speed (0x4c tempo byte) and mode (0x4d M byte).
        # mode None = factory per-element default (logo 0x02 / ring 0x05).
        self._lighting_tempo = LIGHT_TEMPO
        self._lighting_mode: Optional[int] = None
        # Lighting Editor window state (None while closed; dict while open).
        self._lighting_editor: Optional[dict] = None

        # In-call lights (on by default; --no-call-lights / Lighting Editor
        # toggle): the headset lights up in
        # call_color while a call app captures the microphone and goes back to
        # the snapshot taken at call start when the call ends (see
        # docs/RGB_Lighting.md). `_call_suspended` = the user toggled the
        # lights off during this call; `_call_suppressed` = the in-call color
        # was never applied for this call (keep-off / min-battery / no reader).
        self.call_lights = bool(call_lights)
        self.call_color = tuple(call_color) if call_color else CALL_LIGHT_COLOR
        self.call_apps = tuple(call_apps) if call_apps else DEFAULT_CALL_APP_PATTERNS
        self.call_any_mic = bool(call_any_mic)
        self.call_hangover = max(0.0, float(call_hangover))
        self.call_lights_only = bool(call_lights_only)
        self.call_lights_keep_off = bool(call_lights_keep_off)
        self.call_lights_min_battery = max(0, min(100, int(call_lights_min_battery)))
        self._call_active = False
        self._call_app: Optional[str] = None
        self._call_restore: Optional[dict] = None
        self._call_suspended = False
        self._call_suppressed = False
        self._call_leave_source = 0
        self._call_only_idle_off_done = False
        self._reapply_call_lights_after_refresh = False
        self.call_monitor: Optional[CallMonitor] = None

        # Desktop notifications (low battery, dongle connect/disconnect;
        # mute changes only with --notify-mute) + battery history/estimate.
        self.notifier = Notifier("jbl-quantum810-battery", enabled=notifications)
        self.notify_mute = notify_mute
        self._alerted_levels: set = set()
        self.history = BatteryHistory()
        # Inferred charging state (True = charging, False = on battery,
        # None = no clear trend yet). Sticky: only replaced by a new trend.
        self._charging_inferred: Optional[bool] = None

        # Automatic lights-off on low battery (feature 0x4b; default 15%,
        # 0 disables). Fires once per downward crossing and re-arms once the
        # battery recovers LIGHTS_OFF_REARM_MARGIN above the threshold.
        self.lights_off_threshold = max(0, min(100, int(lights_off_threshold)))
        self._lights_off_fired = False
        # Last non-zero threshold: the Lighting Editor slider position while
        # the feature is disabled (0 = disabled keeps the remembered value).
        self._lights_off_threshold_last = (self.lights_off_threshold
                                           if self.lights_off_threshold > 0
                                           else LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT)

        self.hidraw_reader: Optional[HidrawBatteryReader] = None
        # Keep `pyusb_detach` for CLI compatibility, but the default behavior
        # now mirrors `jbl_battery_simple.py` (best-effort detach if active).
        self.pyusb_reader = PyUsbBatteryReader(timeout_ms=1000)

        # Model name for the tray label/title, e.g. "JBL Quantum810 Wireless".
        self._model_name = detect_model_name() or "JBL Quantum"
        self._last_state_poll = 0.0
        self._last_mic_poll = 0.0
        self._refresh_at = 0.0           # scheduled post power-on GET round (monotonic)
        self._lighting_last_end = 0.0    # end of the last lighting burst (monotonic)
        self._hid_lock_fd = acquire_hid_lock()
        if self._hid_lock_fd is None:
            _log("Warning: another JBL tool/tray holds the HID lock; concurrent HID requests possible")
        hidraw = find_hidraw_device()
        if hidraw:
            self._attach_hidraw_reader(hidraw)

        # Numeric badge icon state: the percentage is drawn into the tray icon
        # (some desktops hide the AppIndicator label).
        self._icon_dir = ICON_DIR
        os.makedirs(self._icon_dir, exist_ok=True)
        _prune_stale_badge_pngs(self._icon_dir)
        self._badge_label: str = BADGE_LABEL
        self._last_badge_percent: Optional[tuple] = None  # (percent, dark)
        self._last_icon: Optional[str] = None
        self._numeric_icons_ok = None if numeric_icon else False  # None = not tried yet

        self.indicator = self.AppIndicator.Indicator.new(
            "jbl-quantum810-battery",
            "battery-missing-symbolic",
            self.AppIndicator.IndicatorCategory.HARDWARE,
        )
        self.indicator.set_status(self.AppIndicator.IndicatorStatus.ACTIVE)

        self.menu = self._build_menu()
        self.indicator.set_menu(self.menu)

        # First render
        self._render()
        _log(f"Tray started. prefer_pyusb={self.prefer_pyusb} hidraw={hidraw!s}")

        # Periodic updates
        self.GLib.timeout_add(int(self.refresh_seconds * 1000), self._tick)
        self._watch_system_sleep()

        # In-call lights: watch microphone capture streams (on by default).
        if self.call_lights:
            self._start_call_monitor()

    def _watch_system_sleep(self) -> None:
        """QuantumENGINE re-reads the headset state on PC wake; do the same via logind."""
        try:
            from gi.repository import Gio  # type: ignore
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager",
                                 "PrepareForSleep", "/org/freedesktop/login1", None,
                                 Gio.DBusSignalFlags.NONE, self._on_prepare_for_sleep)
            self._sleep_bus = bus
        except Exception as e:
            _log(f"Suspend/resume watch unavailable ({e})")

    def _on_prepare_for_sleep(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        if params.unpack()[0]:
            return  # going to sleep
        _log("System resumed from sleep")
        self._on_power_on_marker()

    def _attach_hidraw_reader(self, hidraw: str) -> None:
        """Attach a hidraw reader and adapt the reader priority.

        On the Quantum 810 hidraw is strictly better: it supports direct
        battery polling (feature 0x49), while the pyusb interface number is
        a guess. Prefer hidraw when it is available.
        """
        if self.hidraw_reader is not None:
            self.hidraw_reader.close()
        self.hidraw_reader = HidrawBatteryReader(hidraw)
        self._last_state_poll = 0.0  # fresh node: read the state once
        model = detect_model_name()
        if model:
            self._model_name = model
        if "810" in self._model_name:
            self.prefer_pyusb = False
        _log(f"hidraw reader attached: {hidraw} ({self._model_name})")

    def _rescan_hidraw(self) -> None:
        """Keep the hidraw reader pointed at the current matching node.

        - pyusb sessions detach the kernel driver from the dongle's vendor
          interface, which removes its hidraw node until the dongle is
          replugged: scan each tick until it shows up again.
        - hidraw node numbers can shift when other HID devices (docks,
          receivers) are unplugged: switch nodes whenever the match moves.
        """
        current = self.hidraw_reader.path if self.hidraw_reader else None
        hidraw = find_hidraw_device()
        if hidraw == current:
            return
        if hidraw:
            was_connected = current is not None
            self._attach_hidraw_reader(hidraw)
            if not was_connected:
                # Real hotplug transition: the initial device is attached
                # in __init__, so this never fires for the first detection.
                self.notifier.send(
                    f"{self._model_name} connected",
                    "USB dongle detected.",
                    icon="audio-headset-symbolic",
                )
        elif self.hidraw_reader is not None:
            _log(f"hidraw node {current} is gone; waiting for it to reappear")
            self.hidraw_reader = None
            self.notifier.send(
                f"{self._model_name} disconnected",
                "USB dongle no longer visible.",
                icon="audio-headset-symbolic",
            )

    def _menu_icon(self, name: str):
        """Gtk.Image from assets/icons/<name>.svg, or None when unavailable."""
        path = _asset_path("icons", f"{name}.svg")
        if not os.path.exists(path):
            return None
        try:
            return self.Gtk.Image.new_from_file(path)
        except Exception:
            return None

    def _make_menu_item(self, label: str, icon: Optional[str] = None):
        """MenuItem, optionally with an icon from assets/icons/<icon>.svg.

        Falls back to a plain Gtk.MenuItem when ImageMenuItem or the asset is
        unavailable, so the menu works without the assets folder.
        """
        if icon is not None:
            try:
                item = self.Gtk.ImageMenuItem(label=label)
                image = self._menu_icon(icon)
                if image is not None:
                    item.set_image(image)
                    try:
                        item.set_always_show_image(True)
                    except Exception:
                        pass
                return item
            except Exception:
                pass
        return self.Gtk.MenuItem(label=label)

    def _build_menu(self):
        menu = self.Gtk.Menu()

        # --- Quick popup -----------------------------------------------------
        # Only what is checked at a glance: battery %, charging state,
        # game/chat balance, mic/mute state and (with --enable-controls) the
        # two most-used quick actions. Everything else lives in Advanced.
        self._status_item = self._make_menu_item("Battery: --%", icon="battery")
        self._status_item.set_sensitive(False)
        menu.append(self._status_item)

        # Charging state (inferred from the battery trend - the dongle does
        # not expose a charging flag over HID, see docs/HID_Reports.md).
        self._menu_charging_item = self._make_menu_item("Charging: --", icon="charging")
        self._menu_charging_item.set_sensitive(False)
        menu.append(self._menu_charging_item)

        self._menu_mix_item = self._make_menu_item("Game/Chat: --", icon="game-chat")
        self._menu_mix_item.set_sensitive(False)
        menu.append(self._menu_mix_item)

        self._menu_mic_item = self._make_menu_item("Microphone: --", icon="microphone")
        self._menu_mic_item.set_sensitive(False)
        menu.append(self._menu_mic_item)

        if self.enable_controls:
            # Quick actions (state-changing, on by default, --no-controls hides them).
            menu.append(self.Gtk.SeparatorMenuItem())

            anc_item = self._make_menu_item("Cycle ANC (off -> on -> talk-through)", icon="anc")
            anc_item.connect("activate", lambda *_: self._cycle_anc())
            menu.append(anc_item)

            self._menu_lights_toggle_item = self._make_menu_item("Lights: toggle", icon="lights")
            self._menu_lights_toggle_item.connect("activate", lambda *_: self._toggle_lights())
            menu.append(self._menu_lights_toggle_item)

        menu.append(self.Gtk.SeparatorMenuItem())

        # --- Advanced submenu (QuantumENGINE-style categories) ----------------
        advanced_menu = self.Gtk.Menu()

        # Status read-out for everything the quick popup leaves out. Battery %,
        # charging, mic and game/chat are already in the quick popup (no
        # duplicates here) - only the last-check freshness is kept.
        self._adv_updated_item = self.Gtk.MenuItem(label="Last update: --")
        self._adv_updated_item.set_sensitive(False)
        advanced_menu.append(self._adv_updated_item)

        # Estimated runtime left (from the battery drain history; stays at
        # "--" until enough data has been collected).
        self._menu_estimate_item = self.Gtk.MenuItem(label="Est. remaining: --")
        self._menu_estimate_item.set_sensitive(False)
        advanced_menu.append(self._menu_estimate_item)

        # Extra headset state (Quantum 810 event map):
        self._menu_anc_item = self.Gtk.MenuItem(label="ANC: --")
        self._menu_anc_item.set_sensitive(False)
        advanced_menu.append(self._menu_anc_item)

        self._menu_lights_item = self.Gtk.MenuItem(label="Lights: --")
        self._menu_lights_item.set_sensitive(False)
        advanced_menu.append(self._menu_lights_item)

        self._menu_sidetone_item = self.Gtk.MenuItem(label="Sidetone: --")
        self._menu_sidetone_item.set_sensitive(False)
        advanced_menu.append(self._menu_sidetone_item)

        self._menu_auto_power_off_item = self.Gtk.MenuItem(label="Auto power off: --")
        self._menu_auto_power_off_item.set_sensitive(False)
        advanced_menu.append(self._menu_auto_power_off_item)

        # Auto lights-off threshold info row (feature 0x4b on low battery).
        self._menu_auto_lights_off_item = self.Gtk.MenuItem(label="Auto lights off: --")
        self._menu_auto_lights_off_item.set_sensitive(False)
        advanced_menu.append(self._menu_auto_lights_off_item)

        # In-call lights status row (only when --call-lights is active).
        if getattr(self, "call_lights", False):
            self._menu_call_lights_item = self.Gtk.MenuItem(label="Call lights: --")
            self._menu_call_lights_item.set_sensitive(False)
            advanced_menu.append(self._menu_call_lights_item)

        if self.enable_controls:
            # State-changing controls (on by default, --no-controls hides them), grouped
            # like QuantumENGINE: Audio, Lighting, Power.
            advanced_menu.append(self.Gtk.SeparatorMenuItem())

            # Audio: ANC cycle + sidetone level.
            audio_menu = self.Gtk.Menu()
            audio_anc_item = self.Gtk.MenuItem(label="Cycle ANC (off -> on -> talk-through)")
            audio_anc_item.connect("activate", lambda *_: self._cycle_anc())
            audio_menu.append(audio_anc_item)

            # Radio items so the submenu marks the level read back via 0x5c.
            sidetone_menu = self.Gtk.Menu()
            self._sidetone_radio_items = {}
            group_leader = None
            for level, value in (("off", 0), ("low", 1), ("mid", 2), ("high", 3)):
                sub = self.Gtk.RadioMenuItem(label=f"Sidetone: {level}")
                if group_leader is not None:
                    sub.join_group(group_leader)
                else:
                    group_leader = sub
                sub.connect("activate", lambda _w, v=value: self._on_sidetone_radio(v))
                sidetone_menu.append(sub)
                self._sidetone_radio_items[value] = sub
            sidetone_item = self.Gtk.MenuItem(label="Sidetone")
            sidetone_item.set_submenu(sidetone_menu)
            self._sidetone_menu_item = sidetone_item
            audio_menu.append(sidetone_item)
            audio_item = self.Gtk.MenuItem(label="Audio")
            audio_item.set_submenu(audio_menu)
            self._audio_menu_item = audio_item
            advanced_menu.append(audio_item)

            # Auto power off / power saving: radio items (Off/30 min/1 h/2 h)
            # written as feature 0x75 (value = timeout in 5-minute units).
            auto_menu = self.Gtk.Menu()
            self._auto_power_off_radio_items = {}
            auto_group_leader = None
            for label, value in AUTO_POWER_OFF_OPTIONS:
                sub = self.Gtk.RadioMenuItem(label=f"Auto power off: {label}")
                if auto_group_leader is not None:
                    sub.join_group(auto_group_leader)
                else:
                    auto_group_leader = sub
                sub.connect("activate", lambda _w, v=value: self._on_auto_power_off_radio(v))
                auto_menu.append(sub)
                self._auto_power_off_radio_items[value] = sub
            # (the Power submenu wrapping auto_menu is appended after Lighting)

            # Lighting: opens the Lighting Editor window (presets,
            # per-segment colors for logo + ring, preview, effect mode/speed,
            # reset to factory) - one clean window instead of nested submenus.
            lighting_item = self._make_menu_item("Lighting Editor…", icon="lights")
            lighting_item.connect("activate", lambda *_: self._open_lighting_editor())
            self._lighting_editor_item = lighting_item
            advanced_menu.append(lighting_item)

            # Power: auto power off / power saving timeout.
            power_item = self.Gtk.MenuItem(label="Power")
            power_item.set_submenu(auto_menu)
            self._power_menu_item = power_item
            advanced_menu.append(power_item)

        advanced_menu.append(self.Gtk.SeparatorMenuItem())

        item_refresh = self._make_menu_item("Refresh now", icon="refresh")
        item_refresh.connect("activate", lambda *_: self._force_refresh())
        advanced_menu.append(item_refresh)

        advanced_item = self._make_menu_item("Advanced", icon="advanced")
        advanced_item.set_submenu(advanced_menu)
        self._advanced_menu_item = advanced_item
        menu.append(advanced_item)

        menu.append(self.Gtk.SeparatorMenuItem())

        item_quit = self._make_menu_item("Quit")
        item_quit.connect("activate", lambda *_: self._quit())
        menu.append(item_quit)

        menu.show_all()
        return menu

    # -- controls (only wired up with --enable-controls) -------------------------

    def _cycle_anc(self) -> None:
        if self.hidraw_reader is None:
            return
        nxt = 1 if self._anc is None else (self._anc + 1) % 3
        if self.hidraw_reader.send_feature(0x46, nxt):
            self._anc = nxt
            _log(f"ANC set to {StatusSample.ANC_NAMES.get(nxt, nxt)} (feature 0x46)")
            self._render()

    def _write_lights_state(self, on: bool, reason: str = "") -> bool:
        """Send the lights on/off command (0x4b) and verify via the 0x4a read-back."""
        reader = self.hidraw_reader
        if reader is None:
            return False
        if not reader.send_feature(0x4B, 1 if on else 0):
            return False
        self._lights_on = on
        state = reader.read_feature(0x4A, 2)
        echoed = state[1] if state and len(state) > 1 else None
        _log(f"Lights {'on' if on else 'off'} (feature 0x4b"
             + (f", {reason}" if reason else "")
             + f"; read-back 0x4a: {echoed})")
        return True

    def _toggle_lights(self) -> None:
        if self.hidraw_reader is None:
            return
        new_state = not (self._lights_on or False)
        if self._lighting_busy:
            # An in-flight lighting write ends with its own lights-on commit,
            # which would override this toggle: abort the write (when turning
            # the lights off) or let it finish (when turning them on).
            if new_state:
                _log("Lights: lighting write in progress; it commits lights on")
            else:
                self._lighting_abort = True
                self._lighting_pending = None
                _log("Lights: aborting the in-flight lighting write (lights off requested)")
        if (getattr(self, "_call_active", False)
                and not getattr(self, "_call_suppressed", False)
                and getattr(self, "_call_restore", None) is not None):
            # In a call the manual toggle yields to the user for this call:
            # off suspends the in-call color, on brings it back (the dongle
            # still holds the in-call table and applies it on the off->on edge).
            was_suspended = self._call_suspended
            self._call_suspended = not new_state
            if self._call_suspended and not was_suspended:
                _log("Call lights: lights turned off during the call; "
                     "in-call color yielded for this call")
            elif not self._call_suspended and was_suspended:
                _log("Call lights: lights turned back on during the call")
        if self._write_lights_state(new_state):
            self._render()

    def _set_sidetone(self, value: int) -> None:
        if self.hidraw_reader is None:
            return
        if value != 0:
            # Do not trust a possibly stale cached mute state (turning sidetone on while muted
            # wedged the dongle before): one 2-byte GET of 0x67 right before the SET.
            feat = self.hidraw_reader.read_feature(0x67, 2)
            if feat and len(feat) > 1 and feat[0] == 0x67 and feat[1] in (0, 1):
                self._is_muted = (feat[1] == 0)
        if self._is_muted and value != 0:
            # Mirror QuantumENGINE: sidetone is greyed out while the mic is
            # muted. Turning it on then can wedge/restart the dongle, so
            # refuse to send a non-off level until the mic is unmuted.
            name = StatusSample.SIDETONE_NAMES.get(value, str(value))
            _log(f"Sidetone: skipped {name} while microphone is muted "
                 f"(mirrors QuantumENGINE grey-out)")
            return
        if self.hidraw_reader.send_feature(0x5D, value):
            name = StatusSample.SIDETONE_NAMES.get(value, str(value))
            _log(f"Sidetone set to {name} (feature 0x5d)")
            self._sidetone = value
            self._update_sidetone_radios()

    def _on_sidetone_radio(self, value: int) -> None:
        """Menu handler; ignores the programmatic radio sync.

        GTK3 RadioMenuItems emit "activate" not only on user clicks but also
        from set_active(True) during _update_sidetone_radios() - without
        this guard the startup sync would re-send the current sidetone
        value to the headset on every app start.
        """
        if getattr(self, "_sidetone_radios_syncing", False):
            return
        self._set_sidetone(value)

    def _update_sidetone_radios(self) -> None:
        """Reflect the current sidetone level in the radio menu items."""
        items = getattr(self, "_sidetone_radio_items", None)
        if not items:
            return
        self._sidetone_radios_syncing = True
        try:
            for value, item in items.items():
                try:
                    item.set_active(value == self._sidetone)
                except Exception:
                    pass
        finally:
            self._sidetone_radios_syncing = False

    def _set_auto_power_off(self, value: int) -> None:
        if self.hidraw_reader is None:
            return
        if self.hidraw_reader.send_feature(FEAT_AUTO_POWER_OFF, value):
            name = StatusSample.AUTO_POWER_OFF_NAMES.get(value, str(value))
            _log(f"Auto power off set to {name} (feature 0x75)")
            self._auto_power_off = value
            self._update_auto_power_off_radios()

    def _on_auto_power_off_radio(self, value: int) -> None:
        """Menu handler; ignores the programmatic radio sync."""
        if getattr(self, "_auto_power_off_radios_syncing", False):
            return
        self._set_auto_power_off(value)

    def _update_auto_power_off_radios(self) -> None:
        """Reflect the current auto-power-off timeout in the radio menu items."""
        items = getattr(self, "_auto_power_off_radio_items", None)
        if not items:
            return
        self._auto_power_off_radios_syncing = True
        try:
            for value, item in items.items():
                try:
                    item.set_active(value == self._auto_power_off)
                except Exception:
                    pass
        finally:
            self._auto_power_off_radios_syncing = False

    def _factory_lighting_table(self) -> dict:
        """Build a fresh factory-default lighting table (logo + ring)."""
        return {
            element: [LIGHT_FACTORY_FRAMES[element][i % LIGHT_SEGMENTS]
                      for i in range(LIGHT_SEGMENTS)]
            for element in LIGHT_ELEMENTS
        }

    # -- Lighting Editor (GTK window; only reachable with --enable-controls) --

    def _lighting_editor_schedule_apply(self) -> None:
        """Debounce live applies so a burst of edits results in one write."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        try:
            if editor.get("apply_source"):
                self.GLib.source_remove(editor["apply_source"])
        except Exception:
            pass
        editor["apply_source"] = self.GLib.timeout_add(
            LIGHTING_EDITOR_DEBOUNCE_MS, self._lighting_editor_flush)

    def _lighting_editor_flush(self):
        """Debounced live apply: stage the window state to the headset."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return False
        editor["apply_source"] = 0
        if editor.get("loading"):
            return False
        self._apply_lighting_editor_state()
        return False

    def _lighting_editor_mode_toggled(self, *_args) -> None:
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        self._lighting_editor_update_speed_sensitive()
        self._lighting_editor_schedule_apply()

    def _lighting_editor_speed_toggled(self, *_args) -> None:
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        self._lighting_editor_schedule_apply()

    def _lighting_editor_color_changed(self, element: int, index: int) -> None:
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        self._lighting_editor_request_preview_redraw()
        self._lighting_editor_schedule_apply()

    def _lighting_editor_update_speed_sensitive(self) -> None:
        """Grey out the Speed radios when Solid is selected (speed no-op)."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        solid = self._lighting_editor_selected_mode() == LIGHT_MODE_SOLID
        for rb in editor["speed_radios"].values():
            try:
                rb.set_sensitive(not solid)
            except Exception:
                pass

    def _lighting_editor_selected_mode(self) -> Optional[int]:
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return self._lighting_mode
        for value, rb in editor["mode_radios"].items():
            try:
                if rb.get_active():
                    return value
            except Exception:
                pass
        return self._lighting_mode

    def _lighting_editor_selected_tempo(self) -> int:
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return self._lighting_tempo
        for value, rb in editor["speed_radios"].items():
            try:
                if rb.get_active():
                    return value
            except Exception:
                pass
        return self._lighting_tempo

    def _lighting_editor_read_table(self) -> dict:
        """Read the 2 x 5 color buttons into a lighting table."""
        editor = self._lighting_editor
        table = {}
        for el in LIGHT_ELEMENTS:
            table[el] = []
            for i in range(LIGHT_SEGMENTS):
                btn = editor["color_buttons"].get((el, i))
                if btn is None:
                    table[el].append(tuple(self._lighting_table[el][i]))
                    continue
                rgba = btn.get_rgba()
                table[el].append((int(round(rgba.red * 255)),
                                  int(round(rgba.green * 255)),
                                  int(round(rgba.blue * 255))))
        return table

    def _apply_lighting_editor_state(self) -> None:
        """Push the Lighting Editor window's state to the headset."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        table = self._lighting_editor_read_table()
        tempo = _clamp_light_tempo(self._lighting_editor_selected_tempo())
        mode = self._lighting_editor_selected_mode()
        mode = None if mode is None else _clamp_light_mode(mode)
        if (getattr(self, "_call_active", False)
                and getattr(self, "_call_restore", None) is not None
                and not getattr(self, "_call_suppressed", False)):
            # A call is showing the in-call color: keep it until the call ends
            # and apply the edit when restoring (the edit becomes the target).
            self._call_restore["table"] = {el: [tuple(c) for c in table.get(el) or [(0, 0, 0)]]
                                           for el in LIGHT_ELEMENTS}
            self._call_restore["tempo"] = tempo
            self._call_restore["mode"] = mode
            _log("Call lights: edit saved for after the call (in-call color stays)")
            return
        self._lighting_tempo = tempo
        self._lighting_mode = mode
        self._set_lighting(table)

    def _set_lighting(self, table: dict, end_lights_off: bool = False) -> None:
        """Write a per-element lighting table (logo + ring; each a list of
        LIGHT_SEGMENTS colors) to the device.

        CHANGES DEVICE STATE - only reachable with --enable-controls.
        Runs in a worker thread: the paced write sequence takes ~0.5 s and
        must not block the GTK main loop. Rapid changes are coalesced: the
        newest table is applied right after the in-flight write (nothing is
        dropped).

        Sequence (verified live): arm via the QuantumENGINE GET round
        (skipped while LIGHT_ARM_TTL fresh), lights off, clear the whole
        table, write the final table, lights back on (the table applies on
        the off->on transition). There is no read-back for the table, so
        nothing is tracked between restarts.

        `end_lights_off` (call lights): the burst commits lights ON, so the
        worker turns the lights back off right after the last burst when the
        restore target was "lights off" (same 0x4b 00 + 0x4a read-back as the
        manual toggle, but sequenced inside the burst worker so no other
        lighting op can interleave).
        """
        if self.hidraw_reader is None:
            return
        table = {el: [tuple(c) for c in table.get(el) or [(0, 0, 0)]]
                 for el in LIGHT_ELEMENTS}
        self._lighting_table = table
        self._lighting_end_lights_off = bool(end_lights_off)
        if self._lighting_busy:
            self._lighting_pending = table
            _log("Lighting: change in progress; queueing the new table")
            return
        self._lighting_pending = None
        self._lighting_busy = True
        self._lighting_abort = False
        _log("Lighting: applying a %d-element table" % len(table))

        def worker() -> None:
            pending = table
            try:
                while True:
                    self._apply_lighting(pending)
                    nxt = self._lighting_pending
                    self._lighting_pending = None
                    if nxt is None:
                        break
                    self._lighting_abort = False  # explicit new table
                    self._lighting_table = nxt
                    pending = nxt
                if self._lighting_end_lights_off and not self._lighting_abort:
                    self._lighting_end_lights_off = False
                    if self._write_lights_state(False, "call lights restore"):
                        self.GLib.idle_add(self._render)
            except Exception as e:  # never take the tray down
                _log(f"Lighting: error applying table: {e}")
            finally:
                self._lighting_busy = False

        threading.Thread(target=worker, daemon=True,
                         name="jbl-lighting").start()

    def _apply_lighting(self, table: dict) -> None:
        """Serialize a lighting burst: hold the HID lock for the whole burst and keep a
        minimum gap between bursts (QuantumENGINE: one request in flight, bursts >= 2.5 s)."""
        reader = self.hidraw_reader
        gap = LIGHT_MIN_BURST_GAP - (time.monotonic() - self._lighting_last_end)
        if gap > 0 and self._lighting_last_end and not self._lighting_abort:
            time.sleep(gap)
        if reader is None:
            return self._apply_lighting_locked(table)
        with reader._io_lock:
            try:
                self._apply_lighting_locked(table)
            finally:
                self._lighting_last_end = time.monotonic()

    def _apply_lighting_locked(self, table: dict) -> None:
        """Paced lighting table write (worker thread; no GTK calls here).

        `table` maps element (0 = logo, 1 = ring) to a list of colors (one
        per segment). Each element is cleared then written with its own
        colors, so logo and ring can differ and segments can be distinct.
        """
        delay = self.lighting_delay
        reset_segments = self.lighting_reset_segments
        reader = self.hidraw_reader
        tempo = self._lighting_tempo
        mode = self._lighting_mode
        if self._lighting_abort:
            # A lights toggle raced this write: the toggle wins - do not
            # rewrite the table (and never commit its lights-on).
            _log("Lighting: write skipped (lights were toggled meanwhile)")
            self.GLib.idle_add(self._render)
            return
        if not reader.arm_lighting():
            _log("Lighting: arming GET round failed; the headset may ignore the table")
        # Write the table while the lights are on (the dongle buffers it; the
        # table only takes effect on the lights off->on transition). The
        # off->on flick happens at the very end so the headset is dark for as
        # little time as possible.
        ok = True
        # Clearing pass: overwrite every slot (stale colors from earlier
        # changes or the factory table otherwise keep cycling). Each element
        # is cleared to its first segment color. (Legacy recipe only: QuantumENGINE has no clear
        # pass - it rewrites header + n frames of the element and that is all.)
        for element in (LIGHT_ELEMENTS if LIGHT_LEGACY_RECIPE else ()):
            colors = table.get(element) or [(0, 0, 0)]
            for rep in build_lighting_reports(colors[0], element,
                                              tempo=tempo, mode=mode,
                                              segments=reset_segments):
                if not reader.send_feature_bytes(rep, delay=delay):
                    ok = False
                    break
            if not ok:
                break
        # Final pass: QuantumENGINE-shape table (1..5 segments - the captures
        # show QuantumENGINE sends 1..5; counts above 5 wedge the lighting
        # MCU, and build_lighting_reports clamps to <= 5).
        if ok and not self._lighting_abort:
            for element in LIGHT_ELEMENTS:
                colors = table.get(element) or [(0, 0, 0)]
                for rep in build_lighting_reports(colors, element,
                                                  tempo=tempo, mode=mode):
                    if not reader.send_feature_bytes(rep, delay=delay):
                        ok = False
                        break
                if not ok:
                    break
        if not self._lighting_abort:
            # Commit: lights off -> on (the table applies on this transition).
            # The off->on is back-to-back at the very end so the headset is dark
            # for as little time as possible; the "on" is verified + retried.
            if LIGHT_LEGACY_RECIPE:
                reader.send_feature_bytes(bytes([0x4B, 0x00]), delay=delay)
                self._lights_on = self._commit_lights_on(reader, delay)
            else:
                # QuantumENGINE: the table is committed by a single 4b 01 (no 4b 00 flick, no
                # read-back/retry loop; state arrives as input 0x07).
                reader.send_feature_bytes(bytes([0x4B, 0x01]), delay=delay)
                self._lights_on = True
            if ok:
                if LIGHT_LEGACY_RECIPE:
                    _log("Lighting table applied (clear %d + final segments per element, applied via lights off->on)" % reset_segments)
                else:
                    _log("Lighting table applied (header + frames per element, committed with a single 4b 01)")
            else:
                _log("Lighting: some table frames failed, but the lights were restored")
        else:
            _log("Lighting: write aborted (lights toggled meanwhile)")
        self.GLib.idle_add(self._render)

    def _commit_lights_on(self, reader, delay: float, retries: int = 3) -> bool:
        """Turn the lights on and verify via the 0x4a read-back; retry if not.

        The lights-on commit is the last report in the lighting write burst and
        the one most likely to be dropped by the dongle/2.4 GHz link. A short
        settle delay is added before the read-back so the dongle has time to
        relay the command; a color/speed/mode change must not leave the headset
        dark.
        """
        for attempt in range(retries):
            reader.send_feature_bytes(bytes([0x4B, 0x01]), delay=delay)
            time.sleep(delay * 3)
            state = reader.read_feature(0x4A, 2)
            echoed = state[1] if state and len(state) > 1 else None
            if echoed == 1:
                return True
            _log(f"Lighting: lights-on commit not confirmed "
                 f"(attempt {attempt + 1}/{retries}, read-back 0x4a={echoed})")
        return False

    # -- In-call lights (on by default; see docs/RGB_Lighting.md) -------------

    def _start_call_monitor(self) -> None:
        """Start watching microphone capture streams for call apps."""
        monitor = CallMonitor(self._on_call_state, patterns=self.call_apps,
                              any_mic=self.call_any_mic,
                              glib_idle_add=self.GLib.idle_add)
        if not monitor.start():
            return
        self.call_monitor = monitor
        color_hex = "%02x%02x%02x" % tuple(self.call_color)
        _log(f"Call lights: watching microphone capture streams (color=#{color_hex}"
             + (", only in calls" if self.call_lights_only else "")
             + (", any app" if self.call_any_mic else "")
             + (f", keep-off" if self.call_lights_keep_off else "")
             + (f", min battery {self.call_lights_min_battery}%"
                if self.call_lights_min_battery > 0 else "")
             + ")")

    def _on_call_state(self, active: bool, label: Optional[str]) -> None:
        """CallMonitor callback (GTK main loop): a call started or ended."""
        if not getattr(self, "call_lights", False):
            return
        if active:
            self._call_app = label or "call"
            self._cancel_call_leave()
            if not self._call_active:
                self._call_active = True
                self._enter_call_mode()
            self._render()
            return
        if not self._call_active:
            return
        self._schedule_call_leave()

    def _cancel_call_leave(self) -> None:
        if self._call_leave_source:
            try:
                self.GLib.source_remove(self._call_leave_source)
            except Exception:
                pass
            self._call_leave_source = 0

    def _schedule_call_leave(self) -> None:
        """Restore after the hangover so a reconnect does not flicker the lights."""
        self._cancel_call_leave()
        if self.call_hangover <= 0:
            self._leave_call_mode()
            return
        self._call_leave_source = self.GLib.timeout_add(
            int(self.call_hangover * 1000), self._call_leave_timeout)

    def _call_leave_timeout(self):
        self._call_leave_source = 0
        self._leave_call_mode()
        return False

    def _call_lights_label(self) -> str:
        """Status text for the Advanced row / tooltip."""
        if self._call_active:
            state = "suppressed" if self._call_suppressed else "red"
            return f"{state} ({self._call_app or 'call'})"
        mode = "only in calls" if self.call_lights_only else "enabled"
        return f"{mode} (idle)"

    def _enter_call_mode(self) -> None:
        """A call started: snapshot the lighting state and switch to call_color.

        The snapshot is the session state the tray already tracks (table,
        tempo, mode, lights on/off) - there is no color read-back on the 810,
        so a tray restart mid-call restores the session default. The in-call
        color turns the lights ON even when they were off (manual off or the
        low-battery auto lights-off); --call-lights-keep-off and
        --call-lights-min-battery opt out of that.
        """
        self._call_suspended = False
        self._call_suppressed = False
        if self.hidraw_reader is None:
            _log("Call lights: no hidraw reader; in-call color skipped")
            self._call_suppressed = True
            return
        battery = self.last_sample.percent if self.last_sample else None
        if self.call_lights_keep_off and self._lights_on is False:
            _log("Call lights: lights are off and --call-lights-keep-off is set; "
                 "staying dark")
            self._call_suppressed = True
            return
        if (self.call_lights_min_battery > 0 and battery is not None
                and battery <= self.call_lights_min_battery):
            _log(f"Call lights: battery {battery}% <= "
                 f"{self.call_lights_min_battery}%; staying dark")
            self._call_suppressed = True
            return
        self._call_restore = {
            "table": {el: [tuple(c) for c in self._lighting_table.get(el) or [(0, 0, 0)]]
                      for el in LIGHT_ELEMENTS},
            "tempo": self._lighting_tempo,
            "mode": self._lighting_mode,
            "lights_on": self._lights_on,
        }
        color_hex = "%02x%02x%02x" % tuple(self.call_color)
        _log(f"Call lights: call started ({self._call_app or 'call'}); "
             f"lights #{color_hex} (Solid)")
        self._lighting_tempo = LIGHT_TEMPO
        self._lighting_mode = CALL_LIGHT_MODE
        self._set_lighting(build_call_lighting_table(self.call_color))

    def _leave_call_mode(self) -> None:
        """Call ended: restore the snapshot (table + tempo + mode + lights state)."""
        self._call_active = False
        self._cancel_call_leave()
        snapshot = self._call_restore
        self._call_restore = None
        app = self._call_app
        self._call_app = None
        suppressed = self._call_suppressed
        suspended = self._call_suspended
        self._call_suppressed = False
        self._call_suspended = False
        if suppressed or snapshot is None:
            _log(f"Call lights: call ended ({app or 'call'}); nothing to restore")
            self._render()
            return
        if self.hidraw_reader is None:
            _log("Call lights: call ended but no hidraw reader; restore skipped")
            self._render()
            return
        want_on = bool(snapshot.get("lights_on"))
        if self.call_lights_only or suspended:
            # --call-lights-only keeps the headset dark while idle; a manual
            # lights-off during the call also stays off after it.
            want_on = False
        _log(f"Call lights: call ended ({app or 'call'}); restoring the previous "
             f"lighting (lights {'on' if want_on else 'off'})")
        self._lighting_tempo = snapshot["tempo"]
        self._lighting_mode = snapshot["mode"]
        # The burst commits lights ON (the table applies on the off->on
        # transition); end_lights_off turns them off again inside the worker.
        self._set_lighting(snapshot["table"], end_lights_off=not want_on)

    def _reapply_call_lights(self) -> None:
        """Re-assert the in-call color after a headset power cycle / re-attach.

        The dongle keeps the color table, but the lights state and the
        lighting "armed" state do not survive a headset power cycle.
        """
        if not getattr(self, "call_lights", False):
            return
        if not self._call_active or self._call_suppressed or self.hidraw_reader is None:
            return
        _log("Call lights: re-applying the in-call color after a headset refresh")
        self._lighting_tempo = LIGHT_TEMPO
        self._lighting_mode = CALL_LIGHT_MODE
        self._set_lighting(build_call_lighting_table(self.call_color))

    def _render_safely(self) -> None:
        """Refresh the tray menu from a Lighting Editor handler (never raises)."""
        try:
            self._render()
        except Exception:
            pass

    def _set_call_lights_enabled(self, enabled: bool) -> None:
        """Runtime toggle for the in-call lights (Lighting Editor checkbox).

        Off: stop watching the capture streams and, when a call is showing the
        in-call color right now, restore the snapshot immediately. On: start
        watching (the idle lights-off of --call-lights-only re-arms, so the
        next tick turns them off while idle).
        """
        enabled = bool(enabled)
        if enabled == bool(getattr(self, "call_lights", False)):
            return
        self.call_lights = enabled
        if not enabled:
            monitor = getattr(self, "call_monitor", None)
            if monitor is not None:
                try:
                    monitor.stop()
                except Exception:
                    pass
                self.call_monitor = None
            if self._call_active:
                # Disabled mid-call: restore the snapshot right away.
                self._leave_call_mode()
            _log("Call lights disabled (Lighting Editor)")
            return
        self._call_only_idle_off_done = False
        _log("Call lights enabled (Lighting Editor)")
        self._start_call_monitor()

    def _open_lighting_editor(self) -> None:
        """Open the Lighting Editor window (or present the existing one)."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is not None:
            try:
                editor["dialog"].present()
                return
            except Exception:
                self._lighting_editor = None
        try:
            self._build_lighting_editor()
        except Exception as e:
            _log(f"Lighting Editor unavailable: {e}")

    def _lighting_editor_section_label(self, text: str):
        """Bold section heading for the Lighting Editor window."""
        lab = self.Gtk.Label()
        try:
            lab.set_markup(f"<b>{text}</b>")
        except Exception:
            lab.set_label(text)
        try:
            lab.set_xalign(0.0)
        except Exception:
            pass
        return lab

    def _build_lighting_editor(self) -> None:
        """Build the Lighting Editor window.

        Layout: presets row -> per-segment color swatches for logo + ring
        (with a ring/logo preview) -> effect mode/speed radios. Changes are
        staged in the window and live-applied after a short debounce through
        the existing _set_lighting() worker (coalesced, clamps applied).
        """
        Gtk = self.Gtk
        dialog = Gtk.Dialog(title=f"Lighting Editor - {self._model_name}", modal=False)
        try:
            dialog.set_default_size(560, 420)
        except Exception:
            pass
        self._set_window_icon(dialog)
        dialog.add_button("Reset to factory", 1)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)

        editor = {
            "dialog": dialog,
            "color_buttons": {},
            "preset_buttons": [],
            "mode_radios": {},
            "speed_radios": {},
            "auto_lights_check": None,
            "auto_lights_scale": None,
            "auto_lights_value": None,
            "call_lights_check": None,
            "call_lights_only_check": None,
            "call_lights_color": None,
            "serial_label": None,
            "preview": None,
            "loading": True,
            "apply_source": 0,
        }
        self._lighting_editor = editor

        box = dialog.get_content_area()
        box.set_border_width(16)
        box.set_spacing(12)

        self._lighting_editor_add_presets(box, editor)
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
        self._lighting_editor_add_colors(box, editor)
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
        self._lighting_editor_add_effect(box, editor)
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
        self._lighting_editor_add_auto_lights(box, editor)
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
        self._lighting_editor_add_call_lights(box, editor)
        self._lighting_editor_add_footer(box, editor)

        dialog.connect("response", self._on_lighting_editor_response)
        dialog.connect("delete-event", self._on_lighting_editor_delete)
        dialog.show_all()
        self._lighting_editor_load_state()

    def _lighting_editor_add_presets(self, box, editor: dict) -> None:
        """Presets row: solid-color buttons + custom color chooser."""
        Gtk = self.Gtk
        box.pack_start(self._lighting_editor_section_label("Presets"), False, False, 0)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for name, rgb in LIGHT_PRESETS:
            btn = Gtk.Button()
            lbl = Gtk.Label()
            hexcol = "#%02x%02x%02x" % tuple(rgb)
            try:
                lbl.set_markup(f'<span foreground="{hexcol}">●</span> {name}')
            except Exception:
                lbl.set_label(f"● {name}")
            btn.add(lbl)
            btn.set_tooltip_text(f"Apply {name} to logo and ring")
            btn.connect("clicked", lambda _w, c=rgb: self._lighting_editor_apply_preset(c))
            row.pack_start(btn, False, False, 0)
            editor["preset_buttons"].append(btn)
        custom_btn = Gtk.Button(label="Custom color…")
        custom_btn.set_tooltip_text("Pick one color for logo and ring")
        custom_btn.connect("clicked", lambda *_: self._lighting_editor_pick_both_color())
        row.pack_start(custom_btn, False, False, 0)
        box.pack_start(row, False, False, 0)

    def _lighting_editor_add_colors(self, box, editor: dict) -> None:
        """Color rows: 5 segment swatches per element + optional preview."""
        Gtk = self.Gtk
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)
        element_names = {0: "Logo", 1: "Ring"}
        for el in LIGHT_ELEMENTS:
            grid.attach(self._lighting_editor_section_label(element_names[el]), 0, el, 1, 1)
            for idx in range(LIGHT_SEGMENTS):
                btn = Gtk.ColorButton()
                btn.set_use_alpha(False)
                btn.set_tooltip_text(f"{element_names[el]} segment {idx + 1}")
                btn.connect("color-set",
                            lambda _b, e=el, i=idx: self._lighting_editor_color_changed(e, i))
                grid.attach(btn, idx + 1, el, 1, 1)
                editor["color_buttons"][(el, idx)] = btn
            all_btn = Gtk.Button(label="All segments…")
            all_btn.set_tooltip_text(f"Pick one color for all {element_names[el]} segments")
            all_btn.connect("clicked",
                            lambda _w, e=el: self._lighting_editor_pick_element_color(e))
            grid.attach(all_btn, LIGHT_SEGMENTS + 1, el, 1, 1)
        row.pack_start(grid, False, False, 0)
        try:
            import cairo  # noqa: F401  (GTK cairo bridge needed for DrawingArea)
            preview = Gtk.DrawingArea()
            preview.set_size_request(150, 150)
            preview.set_tooltip_text("Preview of logo (center) and ring segments")
            preview.connect("draw", self._lighting_editor_draw_preview)
            editor["preview"] = preview
            row.pack_end(preview, True, True, 0)
        except Exception:
            editor["preview"] = None
        box.pack_start(row, False, False, 0)

    def _lighting_editor_add_effect(self, box, editor: dict) -> None:
        """Effect section: mode radio row + speed radio row."""
        Gtk = self.Gtk
        box.pack_start(self._lighting_editor_section_label("Effect"), False, False, 0)

        mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        mode_title = Gtk.Label(label="Mode")
        try:
            mode_title.set_xalign(0.0)
        except Exception:
            pass
        mode_row.pack_start(mode_title, False, False, 0)
        mode_group = None
        for name, value in (("Default", None),) + LIGHT_MODE_NAMES:
            rb = Gtk.RadioButton(label=name)
            if mode_group is not None:
                rb.join_group(mode_group)
            else:
                mode_group = rb
            rb.connect("toggled", self._lighting_editor_mode_toggled)
            mode_row.pack_start(rb, False, False, 0)
            editor["mode_radios"][value] = rb
        box.pack_start(mode_row, False, False, 0)

        speed_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        speed_title = Gtk.Label(label="Speed")
        try:
            speed_title.set_xalign(0.0)
        except Exception:
            pass
        speed_row.pack_start(speed_title, False, False, 0)
        speed_group = None
        for name, value in LIGHT_SPEEDS:
            rb = Gtk.RadioButton(label=name)
            if speed_group is not None:
                rb.join_group(speed_group)
            else:
                speed_group = rb
            rb.connect("toggled", self._lighting_editor_speed_toggled)
            speed_row.pack_start(rb, False, False, 0)
            editor["speed_radios"][value] = rb
        box.pack_start(speed_row, False, False, 0)

    def _set_window_icon(self, window) -> None:
        """Give a GTK window the JBL app icon (assets/app-icon.svg).

        Several fallbacks: GTK's set_icon_from_file can fail silently (no SVG
        pixbuf loader) and Wayland compositors resolve the window icon from
        the app id (prgname / desktop file) rather than per-window icons.
        """
        pixbuf = _load_app_icon_pixbuf(128)
        if pixbuf is not None:
            for apply_icon in (lambda: window.set_icon(pixbuf),
                               lambda: self.Gtk.Window.set_default_icon(pixbuf)):
                try:
                    apply_icon()
                except Exception:
                    pass
        try:
            icon_path = _asset_path("app-icon.svg")
            if os.path.exists(icon_path):
                window.set_icon_from_file(icon_path)
        except Exception:
            pass
        try:
            window.set_icon_name("jbl-quantum810-tray")
        except Exception:
            pass
        try:
            self.Gtk.Window.set_default_icon_name("jbl-quantum810-tray")
        except Exception:
            pass

    def _lighting_editor_add_footer(self, box, editor: dict) -> None:
        """Bottom-left footer with the headset serial / part number."""
        Gtk = self.Gtk
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        serial = Gtk.Label(label=f"Serial: {getattr(self, '_serial', None) or '--'}")
        try:
            serial.set_xalign(0.0)
        except Exception:
            pass
        try:
            serial.set_tooltip_text("Headset serial / part number")
        except Exception:
            pass
        row.pack_start(serial, False, False, 0)
        editor["serial_label"] = serial
        box.pack_start(row, False, False, 0)

    def _lighting_editor_update_serial(self) -> None:
        """Refresh the editor's serial footer (e.g. after read_serial())."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        lab = editor.get("serial_label")
        if lab is None:
            return
        try:
            lab.set_label(f"Serial: {getattr(self, '_serial', None) or '--'}")
        except Exception:
            pass

    def _lighting_editor_add_auto_lights(self, box, editor: dict) -> None:
        """Auto lights-off section: enable toggle + 5..25% threshold slider."""
        Gtk = self.Gtk
        box.pack_start(self._lighting_editor_section_label("Auto lights off"), False, False, 0)

        check = Gtk.CheckButton(label="Turn lights off on low battery")
        check.set_tooltip_text("Turn the headset lights off once when the battery gets low")
        check.connect("toggled", self._lighting_editor_auto_lights_toggled)
        box.pack_start(check, False, False, 0)
        editor["auto_lights_check"] = check

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        title = Gtk.Label(label="Below")
        try:
            title.set_xalign(0.0)
        except Exception:
            pass
        row.pack_start(title, False, False, 0)

        try:
            scale = Gtk.Scale.new_with_range(
                Gtk.Orientation.HORIZONTAL,
                AUTO_LIGHTS_OFF_MIN_PERCENT, AUTO_LIGHTS_OFF_MAX_PERCENT,
                AUTO_LIGHTS_OFF_STEP_PERCENT)
        except Exception:
            scale = Gtk.Scale()
        try:
            scale.set_draw_value(False)
            scale.set_digits(0)
            scale.set_size_request(200, -1)
        except Exception:
            pass
        for mark in range(AUTO_LIGHTS_OFF_MIN_PERCENT,
                          AUTO_LIGHTS_OFF_MAX_PERCENT + 1,
                          AUTO_LIGHTS_OFF_STEP_PERCENT):
            try:
                scale.add_mark(mark, Gtk.PositionType.BOTTOM, str(mark))
            except Exception:
                pass
        scale.connect("value-changed", self._lighting_editor_auto_lights_value_changed)
        row.pack_start(scale, False, False, 0)
        editor["auto_lights_scale"] = scale

        value_lab = Gtk.Label(label="15%")
        try:
            value_lab.set_xalign(0.0)
        except Exception:
            pass
        row.pack_start(value_lab, False, False, 0)
        editor["auto_lights_value"] = value_lab

        box.pack_start(row, False, False, 0)

    @staticmethod
    def _auto_lights_off_snap(value) -> int:
        """Round a threshold to the nearest 5 % within the editor range (5..25)."""
        try:
            v = float(value)
        except (TypeError, ValueError):
            v = float(LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT)
        stepped = int(round(v / AUTO_LIGHTS_OFF_STEP_PERCENT)) * AUTO_LIGHTS_OFF_STEP_PERCENT
        return max(AUTO_LIGHTS_OFF_MIN_PERCENT,
                   min(AUTO_LIGHTS_OFF_MAX_PERCENT, stepped))

    def _lighting_editor_load_auto_lights_state(self, editor: dict) -> None:
        """Populate the auto lights-off toggle/slider from current state.

        Caller holds the loading guard (no signal handlers fire).
        """
        threshold = getattr(self, "lights_off_threshold", 0)
        last = getattr(self, "_lights_off_threshold_last",
                       LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT)
        enabled = threshold > 0
        shown = self._auto_lights_off_snap(threshold if enabled else last)
        check = editor.get("auto_lights_check")
        if check is not None:
            check.set_active(enabled)
        scale = editor.get("auto_lights_scale")
        if scale is not None:
            scale.set_value(shown)
        self._lighting_editor_update_auto_lights_widgets(editor, shown)

    def _lighting_editor_update_auto_lights_widgets(self, editor: dict, value: int) -> None:
        """Update the auto lights-off slider sensitivity + value label."""
        check = editor.get("auto_lights_check")
        enabled = bool(check.get_active()) if check is not None else False
        scale = editor.get("auto_lights_scale")
        if scale is not None:
            try:
                scale.set_sensitive(enabled)
            except Exception:
                pass
        lab = editor.get("auto_lights_value")
        if lab is not None:
            try:
                lab.set_label(f"{int(value)}%")
            except Exception:
                pass

    def _lighting_editor_auto_lights_toggled(self, *_args) -> None:
        """Enable/disable the automatic lights-off feature from the editor."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        check = editor.get("auto_lights_check")
        enabled = bool(check.get_active()) if check is not None else False
        scale = editor.get("auto_lights_scale")
        value = self._auto_lights_off_snap(
            scale.get_value() if scale is not None else LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT)
        self._lights_off_threshold_last = value
        if enabled:
            self.lights_off_threshold = value
            _log(f"Auto lights off enabled at {value}% (Lighting Editor)")
        else:
            self.lights_off_threshold = 0
            _log("Auto lights off disabled (Lighting Editor)")
        self._lighting_editor_update_auto_lights_widgets(editor, value)
        self._render_after_auto_lights_change()

    def _lighting_editor_auto_lights_value_changed(self, *_args) -> None:
        """Snap the threshold slider to 5% steps and apply it live."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        scale = editor.get("auto_lights_scale")
        raw = scale.get_value() if scale is not None else LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT
        value = self._auto_lights_off_snap(raw)
        if scale is not None and abs(scale.get_value() - value) > 1e-6:
            editor["loading"] = True
            try:
                scale.set_value(value)
            finally:
                editor["loading"] = False
        self._lights_off_threshold_last = value
        check = editor.get("auto_lights_check")
        enabled = bool(check.get_active()) if check is not None else False
        if enabled:
            self.lights_off_threshold = value
            _log(f"Auto lights off threshold set to {value}% (Lighting Editor)")
        self._lighting_editor_update_auto_lights_widgets(editor, value)
        if enabled:
            self._render_after_auto_lights_change()

    def _render_after_auto_lights_change(self) -> None:
        """Refresh the tray menu so the Auto lights off info row is current."""
        try:
            self._render()
        except Exception:
            pass

    def _lighting_editor_add_call_lights(self, box, editor: dict) -> None:
        """In-call lights section: enable toggle, in-call color, only-in-calls."""
        Gtk = self.Gtk
        box.pack_start(self._lighting_editor_section_label("In-call lights"), False, False, 0)

        check = Gtk.CheckButton(label="Red lights while Discord/Zoom/... is in a call")
        check.set_tooltip_text("Turn the headset lights on in the in-call color while a "
                              "call app captures the microphone (pactl)")
        check.connect("toggled", self._lighting_editor_call_lights_toggled)
        box.pack_start(check, False, False, 0)
        editor["call_lights_check"] = check

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        title = Gtk.Label(label="In-call color")
        try:
            title.set_xalign(0.0)
        except Exception:
            pass
        row.pack_start(title, False, False, 0)
        color_btn = Gtk.ColorButton()
        color_btn.set_use_alpha(False)
        color_btn.set_tooltip_text("Color used while a call is in progress (default: bright red)")
        color_btn.connect("color-set", self._lighting_editor_call_lights_color_set)
        row.pack_start(color_btn, False, False, 0)
        editor["call_lights_color"] = color_btn
        box.pack_start(row, False, False, 0)

        only_check = Gtk.CheckButton(label="Lights only in calls (off while idle)")
        only_check.set_tooltip_text("Keep the lights off while idle; a manual lights-on "
                                    "is respected until the next call ends")
        only_check.connect("toggled", self._lighting_editor_call_lights_only_toggled)
        box.pack_start(only_check, False, False, 0)
        editor["call_lights_only_check"] = only_check

    def _lighting_editor_load_call_lights_state(self, editor: dict) -> None:
        """Populate the in-call lights widgets from the current state.

        Caller holds the loading guard (no signal handlers fire).
        """
        check = editor.get("call_lights_check")
        if check is not None:
            check.set_active(bool(getattr(self, "call_lights", False)))
        only_check = editor.get("call_lights_only_check")
        if only_check is not None:
            only_check.set_active(bool(getattr(self, "call_lights_only", False)))
        color_btn = editor.get("call_lights_color")
        if color_btn is not None:
            r, g, b = getattr(self, "call_color", CALL_LIGHT_COLOR) or CALL_LIGHT_COLOR
            color_btn.set_rgba(self.Gdk.RGBA(r / 255.0, g / 255.0, b / 255.0, 1.0))
        self._lighting_editor_update_call_lights_widgets(editor)

    def _lighting_editor_update_call_lights_widgets(self, editor: dict) -> None:
        """Grey out the in-call color / only-in-calls widgets while disabled."""
        check = editor.get("call_lights_check")
        enabled = bool(check.get_active()) if check is not None else False
        for key in ("call_lights_color", "call_lights_only_check"):
            widget = editor.get(key)
            if widget is not None:
                try:
                    widget.set_sensitive(enabled)
                except Exception:
                    pass

    def _lighting_editor_call_lights_toggled(self, *_args) -> None:
        """Enable/disable the in-call lights from the editor (starts/stops the watch)."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        check = editor.get("call_lights_check")
        enabled = bool(check.get_active()) if check is not None else False
        self._set_call_lights_enabled(enabled)
        self._lighting_editor_update_call_lights_widgets(editor)
        self._render_safely()

    def _lighting_editor_call_lights_only_toggled(self, *_args) -> None:
        """Toggle 'lights only in calls' from the editor (re-arms the idle off)."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        check = editor.get("call_lights_only_check")
        only = bool(check.get_active()) if check is not None else False
        self.call_lights_only = only
        if only:
            # Re-arm the startup one-shot: the next tick turns the idle lights off.
            self._call_only_idle_off_done = False
        _log(f"Call lights: only in calls {'on' if only else 'off'} (Lighting Editor)")
        self._render_safely()

    def _lighting_editor_call_lights_color_set(self, *_args) -> None:
        """Set the in-call color from the editor; re-assert it during a live call."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None or editor.get("loading"):
            return
        btn = editor.get("call_lights_color")
        rgba = btn.get_rgba() if btn is not None else None
        if rgba is None:
            return
        color = (int(round(rgba.red * 255)), int(round(rgba.green * 255)),
                 int(round(rgba.blue * 255)))
        self.call_color = color
        _log("Call lights: in-call color #%02x%02x%02x (Lighting Editor)" % color)
        if self._call_active and not self._call_suppressed:
            # A call is showing the in-call color right now: apply the new one.
            self._reapply_call_lights()
        self._render_safely()

    def _lighting_editor_load_state(self) -> None:
        """Populate the window widgets from the current lighting state."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        table = self._lighting_table
        tempo, mode = self._lighting_tempo, self._lighting_mode
        restore = getattr(self, "_call_restore", None)
        if getattr(self, "_call_active", False) and restore is not None:
            # During a call the live state is the in-call color: populate the
            # editor from the restore target so an edit is not seeded with red.
            table = restore.get("table") or table
            tempo = restore.get("tempo", tempo)
            mode = restore.get("mode", mode)
        editor["loading"] = True
        try:
            for el in LIGHT_ELEMENTS:
                colors = list(table.get(el) or [(0, 0, 0)] * LIGHT_SEGMENTS)
                for idx in range(LIGHT_SEGMENTS):
                    r, g, b = colors[idx % len(colors)]
                    btn = editor["color_buttons"].get((el, idx))
                    if btn is not None:
                        btn.set_rgba(self.Gdk.RGBA(r / 255.0, g / 255.0, b / 255.0, 1.0))
            for value, rb in editor["mode_radios"].items():
                rb.set_active(value == mode)
            for value, rb in editor["speed_radios"].items():
                rb.set_active(value == tempo)
            self._lighting_editor_update_speed_sensitive()
            self._lighting_editor_load_auto_lights_state(editor)
            self._lighting_editor_load_call_lights_state(editor)
        finally:
            editor["loading"] = False
        self._lighting_editor_update_serial()
        self._lighting_editor_request_preview_redraw()

    def _lighting_editor_fill_color(self, rgb: tuple, element: Optional[int]) -> None:
        """Set every segment swatch of one element (None = both) - no apply."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        elements = LIGHT_ELEMENTS if element is None else (element,)
        r, g, b = rgb
        for el in elements:
            for idx in range(LIGHT_SEGMENTS):
                btn = editor["color_buttons"].get((el, idx))
                if btn is not None:
                    btn.set_rgba(self.Gdk.RGBA(r / 255.0, g / 255.0, b / 255.0, 1.0))

    def _lighting_editor_apply_preset(self, rgb: tuple) -> None:
        """Preset button: fill all segments of both elements with one color."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        editor["loading"] = True
        try:
            self._lighting_editor_fill_color(rgb, None)
        finally:
            editor["loading"] = False
        self._lighting_editor_request_preview_redraw()
        self._lighting_editor_schedule_apply()

    def _lighting_editor_pick_element_color(self, element: int) -> None:
        """All segments… button: one chooser color for a whole element."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        label = "logo" if element == 0 else "ring"
        rgb = self._lighting_editor_choose_color(f"Pick one color for all {label} segments")
        if rgb is None:
            return
        editor["loading"] = True
        try:
            self._lighting_editor_fill_color(rgb, element)
        finally:
            editor["loading"] = False
        self._lighting_editor_request_preview_redraw()
        self._lighting_editor_schedule_apply()

    def _lighting_editor_pick_both_color(self) -> None:
        """Custom color… button: one chooser color for logo and ring."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        rgb = self._lighting_editor_choose_color("Pick one color for logo and ring")
        if rgb is None:
            return
        editor["loading"] = True
        try:
            self._lighting_editor_fill_color(rgb, None)
        finally:
            editor["loading"] = False
        self._lighting_editor_request_preview_redraw()
        self._lighting_editor_schedule_apply()

    def _lighting_editor_choose_color(self, title: str) -> Optional[tuple]:
        """Open the GTK color chooser; returns (r, g, b) or None."""
        try:
            dialog = self.Gtk.ColorChooserDialog(title=title)
            dialog.set_use_alpha(False)
            try:
                if dialog.run() != self.Gtk.ResponseType.OK:
                    return None
                rgba = dialog.get_rgba()
                return (int(round(rgba.red * 255)),
                        int(round(rgba.green * 255)),
                        int(round(rgba.blue * 255)))
            finally:
                dialog.destroy()
        except Exception as e:
            _log(f"Lighting Editor color chooser unavailable: {e}")
            return None

    def _lighting_editor_reset_factory(self) -> None:
        """Reset the editor to factory colors, 0.5x speed, Default mode."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        factory = self._factory_lighting_table()
        editor["loading"] = True
        try:
            for el in LIGHT_ELEMENTS:
                for idx in range(LIGHT_SEGMENTS):
                    r, g, b = factory[el][idx]
                    btn = editor["color_buttons"].get((el, idx))
                    if btn is not None:
                        btn.set_rgba(self.Gdk.RGBA(r / 255.0, g / 255.0, b / 255.0, 1.0))
            for value, rb in editor["mode_radios"].items():
                rb.set_active(value is None)  # Default
            for value, rb in editor["speed_radios"].items():
                rb.set_active(value == LIGHT_TEMPO)  # 0.5x
            self._lighting_editor_update_speed_sensitive()
        finally:
            editor["loading"] = False
        self._lighting_editor_request_preview_redraw()
        self._apply_lighting_editor_state()
        _log("Lighting Editor: reset to factory defaults")

    def _on_lighting_editor_response(self, _dialog, response) -> None:
        if response == 1:  # Reset to factory
            self._lighting_editor_reset_factory()
            return
        self._close_lighting_editor()

    def _on_lighting_editor_delete(self, *_args) -> bool:
        self._close_lighting_editor()
        return True  # we destroyed the dialog ourselves

    def _close_lighting_editor(self) -> None:
        """Close the Lighting Editor window (flushing a pending change)."""
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        pending = False
        try:
            if editor.get("apply_source"):
                self.GLib.source_remove(editor["apply_source"])
                pending = True
        except Exception:
            pass
        editor["apply_source"] = 0
        if pending and not editor.get("loading"):
            try:
                self._apply_lighting_editor_state()
            except Exception:
                pass
        try:
            editor["dialog"].destroy()
        except Exception:
            pass
        self._lighting_editor = None

    def _lighting_editor_request_preview_redraw(self) -> None:
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return
        preview = editor.get("preview")
        if preview is not None:
            try:
                preview.queue_draw()
            except Exception:
                pass

    def _lighting_editor_draw_preview(self, widget, cr) -> bool:
        """Draw a ring/logo preview from the editor's segment colors."""
        import math
        editor = getattr(self, "_lighting_editor", None)
        if editor is None:
            return False
        table = self._lighting_editor_read_table()
        w = widget.get_allocated_width()
        h = widget.get_allocated_height()
        cx, cy = w / 2.0, h / 2.0
        outer = min(w, h) * 0.46
        ring_w = outer * 0.32
        logo_r = max(2.0, outer - ring_w - outer * 0.18)
        ring_colors = (table.get(1) or [(0, 0, 0)])[:LIGHT_SEGMENTS]
        logo_colors = (table.get(0) or [(0, 0, 0)])[:LIGHT_SEGMENTS]
        n_ring = max(1, len(ring_colors))
        for i, (r, g, b) in enumerate(ring_colors):
            a0 = -math.pi / 2 + i * (2 * math.pi / n_ring)
            a1 = a0 + (2 * math.pi / n_ring)
            cr.set_source_rgb(r / 255.0, g / 255.0, b / 255.0)
            cr.set_line_width(ring_w)
            cr.new_sub_path()
            cr.arc(cx, cy, max(1.0, outer - ring_w / 2.0), a0, a1)
            cr.stroke()
        n_logo = max(1, len(logo_colors))
        for i, (r, g, b) in enumerate(logo_colors):
            a0 = -math.pi / 2 + i * (2 * math.pi / n_logo)
            a1 = a0 + (2 * math.pi / n_logo)
            cr.set_source_rgb(r / 255.0, g / 255.0, b / 255.0)
            cr.move_to(cx, cy)
            cr.arc(cx, cy, logo_r, a0, a1)
            cr.close_path()
            cr.fill()
        return False

    def _quit(self):
        try:
            if getattr(self, "call_monitor", None) is not None:
                self.call_monitor.stop()
        except Exception:
            pass
        try:
            if self.hidraw_reader:
                self.hidraw_reader.close()
            self.pyusb_reader.close()
        finally:
            self.Gtk.main_quit()

    def _update_numeric_icon(self, percent: int) -> None:
        """Render the battery percentage into the tray icon.

        Writes a small PNG badge (cached per percentage) and points the
        AppIndicator at it, because some desktops hide the indicator label.
        """
        dark = _detect_dark_panel() if USE_SVG_ICON else None
        if self._last_badge_percent == (percent, dark):
            return
        os.makedirs(self._icon_dir, exist_ok=True)
        desc = f"{self._model_name} Battery {percent}%"
        if USE_SVG_ICON:
            svg_path = _badge_svg_path(self._icon_dir, percent, dark)
            if os.path.exists(svg_path) or _write_badge_svg(percent, svg_path, dark):
                self.indicator.set_icon_full(svg_path, desc)
                self._last_badge_percent = (percent, dark)
                return
        png_path = _badge_png_path(self._icon_dir, percent)
        if not _write_badge_png(percent, png_path, self._badge_label):
            self._numeric_icons_ok = False
            return
        # The absolute file path is supported by libappindicator: it loads
        # the PNG and passes it to the panel as a pixmap.
        self.indicator.set_icon_full(png_path, desc)
        self._last_badge_percent = (percent, dark)

    def _battery_icon_name(self, percent: Optional[int]) -> str:
        """Icon name for the battery level.

        Prefers the theme's fine-grained numeric battery series
        (battery-050-symbolic etc., the same icons the desktop battery
        widget uses) and falls back to the freedesktop standard names
        (battery-full/good/low/caution) when those are unavailable. Mute is
        shown in the label/tooltip instead of replacing the battery icon.
        """
        if percent is None:
            return "battery-missing-symbolic"

        percent = max(0, min(100, int(percent)))
        step = min(100, (percent + 5) // 10 * 10)  # nearest 10% step
        if percent >= 95:
            classic = "battery-full-symbolic"
        elif percent >= 40:
            classic = "battery-good-symbolic"
        elif percent >= 15:
            classic = "battery-low-symbolic"
        else:
            classic = "battery-caution-symbolic"
        candidates = (
            f"battery-{step:03d}-symbolic",
            f"battery-{step:03d}",
            classic,
        )
        try:
            theme = self.Gtk.IconTheme.get_default()
            for name in candidates:
                if theme.has_icon(name):
                    return name
        except Exception:
            pass
        return classic

    def _read_once(self) -> Optional[BatterySample]:
        # Choose reading order.
        readers = []
        if self.prefer_pyusb:
            readers = [("pyusb", self.pyusb_reader.poll), ("hidraw", (self.hidraw_reader.poll if self.hidraw_reader else None))]
        else:
            readers = [("hidraw", (self.hidraw_reader.poll if self.hidraw_reader else None)), ("pyusb", self.pyusb_reader.poll)]

        for name, fn in readers:
            if fn is None:
                continue
            # Never fall back to pyusb while the hidraw reader is attached:
            # claiming the USB interface via pyusb detaches the kernel driver
            # and destroys the hidraw node until the dongle is replugged.
            if name == "pyusb" and self.hidraw_reader is not None:
                continue
            try:
                sample = fn()
                if sample is not None:
                    return sample
            except Exception:
                continue
        return None

    def _read_all_once(self) -> tuple[Optional[BatterySample], Optional[MuteSample], Optional[StatusSample]]:
        """Read battery, mute and extra status from device."""
        # Priority: read battery using poll (original method that worked)
        # Then try to read mute/status separately if needed
        # With a hidraw node, drain the queue exactly once: poll() followed
        # by poll_all() lost every mute/status event to the first drain.
        if self.hidraw_reader is not None:
            try:
                return self.hidraw_reader.poll_all()
            except Exception:
                return None, None, None

        readers = []
        if self.prefer_pyusb:
            readers = [("pyusb", self.pyusb_reader.poll), ("hidraw", None)]
        else:
            readers = [("hidraw", None), ("pyusb", self.pyusb_reader.poll)]

        battery_sample = None
        for _, fn in readers:
            if fn is None:
                continue
            try:
                battery_sample = fn()
                if battery_sample is not None:
                    break
            except Exception:
                continue
        
        # Try to read mute + status using poll_all (non-blocking, won't interfere if no data)
        mute_sample = None
        status_sample = None
        try:
            # Only try hidraw for mute/status (less intrusive)
            if self.hidraw_reader:
                try:
                    _, mute, status = self.hidraw_reader.poll_all()
                    if mute is not None:
                        mute_sample = mute
                    if status is not None:
                        status_sample = status
                except Exception:
                    pass
            # Also try pyusb poll_all, but only without hidraw: claiming the
            # USB interface detaches the kernel driver, which destroys the
            # hidraw node that the (preferred) hidraw reader needs.
            # NOTE: never claim pyusb while a hidraw node exists - that is
            # what used to make the hidraw node disappear until replug.
            if mute_sample is None and self.hidraw_reader is None:
                try:
                    _, mute, _ = self.pyusb_reader.poll_all()
                    if mute is not None:
                        mute_sample = mute
                except Exception:
                    pass
        except Exception:
            pass
        
        return battery_sample, mute_sample, status_sample

    def _apply_status(self, status_sample: StatusSample) -> bool:
        """Fold a status sample (event or feature read-back) into app state.

        Returns True when something changed and a re-render is needed.
        """
        needs_render = False
        if status_sample.anc is not None and status_sample.anc != self._anc:
            self._anc = status_sample.anc
            if self._last_logged_anc != self._anc:
                _log(f"ANC: {StatusSample.ANC_NAMES.get(self._anc, self._anc)} (source={status_sample.source})")
                self._last_logged_anc = self._anc
            needs_render = True
        if status_sample.mix is not None and status_sample.mix != self._mix:
            self._mix = status_sample.mix
            if self._last_logged_mix != self._mix:
                _log(f"Game/Chat mix: {self._mix}/16 (source={status_sample.source})")
                self._last_logged_mix = self._mix
            needs_render = True
        if status_sample.lights is not None and status_sample.lights != self._lights_on:
            self._lights_on = status_sample.lights
            _log(f"Lights {'on' if self._lights_on else 'off'} (source={status_sample.source})")
            needs_render = True
        if status_sample.sidetone is not None and status_sample.sidetone != self._sidetone:
            self._sidetone = status_sample.sidetone
            if self._last_logged_sidetone != self._sidetone:
                _log(f"Sidetone: {StatusSample.SIDETONE_NAMES.get(self._sidetone, self._sidetone)} (source={status_sample.source})")
                self._last_logged_sidetone = self._sidetone
            needs_render = True
        if status_sample.auto_power_off is not None and status_sample.auto_power_off != self._auto_power_off:
            self._auto_power_off = status_sample.auto_power_off
            if self._last_logged_auto_power_off != self._auto_power_off:
                _log(f"Auto power off: {StatusSample.AUTO_POWER_OFF_NAMES.get(self._auto_power_off, self._auto_power_off)} (source={status_sample.source})")
                self._last_logged_auto_power_off = self._auto_power_off
            needs_render = True
        if status_sample.mic_muted is not None:
            # Make the mic state visible in the menu as soon as we know it.
            if self.last_mute_sample is None:
                self.last_mute_sample = MuteSample(
                    is_toggle=False,
                    muted=status_sample.mic_muted,
                    source=status_sample.source,
                    raw_hex=status_sample.raw_hex,
                    ts=status_sample.ts,
                )
            if status_sample.mic_muted != self._is_muted:
                self._is_muted = status_sample.mic_muted
                _log(f"Microphone {'MUTED' if self._is_muted else 'on'} (source={status_sample.source})")
                needs_render = True
        if (status_sample.anc is not None or status_sample.mix is not None
                or status_sample.lights is not None or status_sample.mic_muted is not None):
            self.last_status_sample = status_sample
        return needs_render

    def _on_power_on_marker(self) -> None:
        """Headset (re)connected (input 0x03/0x09): schedule one GET round.

        QuantumENGINE does exactly this - 100 ms after the wireless-connection report it
        refreshes every feature once - and never polls on a timer. The lighting "armed"
        state does not survive a headset power cycle either.
        """
        if self._refresh_at == 0.0:
            self._refresh_at = time.monotonic() + POWER_ON_REFRESH_DELAY
            _log("Headset power-on marker: scheduling one state refresh")
        if self.hidraw_reader is not None:
            self.hidraw_reader._armed_at = 0.0
        if getattr(self, "_call_active", False):
            # Re-assert the in-call color once the refresh round has run.
            self._reapply_call_lights_after_refresh = True

    def _force_refresh(self):
        sample, _mute, status = self._read_all_once()
        if sample is not None:
            self.last_sample = sample
        if status is not None:
            self._apply_status(status)
        if self.hidraw_reader is not None:
            try:
                state_sample = self.hidraw_reader.read_state()
                if state_sample is not None:
                    self._apply_status(state_sample)
            except Exception:
                pass
        self._render()

    def _check_low_battery(self, percent: int) -> None:
        """Notify when a low-battery threshold is crossed (once per crossing).

        When several thresholds are crossed at once, only the lowest one is
        notified. Thresholds re-arm once the battery recovers 3% above
        them, so a recharge cycle can trigger them again later.
        """
        newly_crossed = [lv for lv in LOW_BATTERY_LEVELS
                         if percent <= lv and lv not in self._alerted_levels]
        if newly_crossed:
            level = min(newly_crossed)
            self._alerted_levels.update(newly_crossed)
            self.notifier.send(
                f"{self._model_name} battery low",
                f"Battery is at {percent}% (threshold {level}%).",
                icon="battery-caution-symbolic",
            )
        for level in LOW_BATTERY_LEVELS:
            if percent > level + 3:
                self._alerted_levels.discard(level)

    def _maybe_auto_lights_off(self, percent: int) -> bool:
        """Turn the headset lights off once when the battery gets low.

        Fires when the battery drops to ``lights_off_threshold`` (default
        15%, the level where the headset itself starts emitting warning
        sounds) or below, and only once per downward crossing: the flag
        re-arms once the battery has recovered ``LIGHTS_OFF_REARM_MARGIN``
        above the threshold (e.g. after recharging), mirroring the
        low-battery notifications. ``lights_off_threshold == 0`` disables
        the feature.

        Uses the same race handling as ``_toggle_lights``: an in-flight
        lighting write is aborted so its lights-on commit cannot override
        this lights-off. Returns True when a lights-off command was sent.
        """
        threshold = self.lights_off_threshold
        if threshold <= 0:
            return False
        if percent > threshold + LIGHTS_OFF_REARM_MARGIN:
            self._lights_off_fired = False
            return False
        if percent > threshold or self._lights_off_fired:
            return False
        if self.hidraw_reader is None:
            return False
        if self._lights_on is False:
            # Lights are already off: nothing to save, just remember the
            # crossing so the tick does not re-check it every time.
            self._lights_off_fired = True
            return False
        if self._lighting_busy:
            # An in-flight lighting write ends with its own lights-on commit,
            # which would override this lights-off: abort it.
            self._lighting_abort = True
            self._lighting_pending = None
            _log("Low-battery lights-off: aborting the in-flight lighting write (lights off requested)")
        if not self.hidraw_reader.send_feature(0x4B, 0):
            # Send failed: leave the flag unset so the next tick retries.
            return False
        self._lights_off_fired = True
        self._lights_on = False
        if getattr(self, "_call_active", False) and not getattr(self, "_call_suppressed", False):
            # The battery guard wins over the in-call color: it yields for the
            # rest of this call, and the restore at call end keeps the lights
            # off (the snapshot's lights_on is updated accordingly).
            self._call_suspended = True
            restore = getattr(self, "_call_restore", None)
            if restore is not None:
                restore["lights_on"] = False
            _log("Call lights: low-battery lights-off wins; in-call color yielded")
        state = self.hidraw_reader.read_feature(0x4A, 2)
        echoed = state[1] if state and len(state) > 1 else None
        _log(f"Low-battery lights-off: battery {percent}% <= {threshold}%, "
             f"lights off (feature 0x4b; read-back 0x4a: {echoed})")
        self.notifier.send(
            f"{self._model_name} lights turned off",
            f"Battery is at {percent}% (auto lights-off threshold {threshold}%).",
            icon="battery-caution-symbolic",
        )
        return True

    def _tick(self):
        # Pick up a hidraw node that appeared after startup (e.g. after the
        # dongle was replugged following a pyusb session).
        self._rescan_hidraw()
        # Read battery, mute and extra status in a single pass
        battery_sample, mute_sample, status_sample = self._read_all_once()
        
        needs_render = False
        
        if battery_sample is not None:
            # Force render if battery changed
            if self.last_sample is None or self.last_sample.percent != battery_sample.percent:
                needs_render = True
            self.last_sample = battery_sample
            if self._last_logged_percent != battery_sample.percent:
                _log(f"Battery: {battery_sample.percent}% (source={battery_sample.source}, data={battery_sample.raw_hex})")
                self._last_logged_percent = battery_sample.percent
                self._last_logged_error = None
            # Battery history (drain-rate estimate) + low-battery alerts.
            self.history.record(battery_sample.percent)
            self._check_low_battery(battery_sample.percent)
            # Inferred charging state from the battery trend (no HID flag).
            charging = self.history.charging_inferred()
            if charging is not None:
                self._charging_inferred = charging
        else:
            # Surface pyusb errors (most common: permission / claim interface)
            err = getattr(self.pyusb_reader, "last_error", None)
            if err and err != self._last_logged_error:
                _log(f"No reading. pyusb error: {err}")
                self._last_logged_error = err
            # Even if no new battery data, keep rendering with last known value
        
        if mute_sample is not None:
            old_muted = self._is_muted
            self.last_mute_sample = mute_sample
            if mute_sample.is_toggle:
                # Code 0x2f 0x02 is a toggle - flip the state
                self._is_muted = not self._is_muted
                status = "MUTED" if self._is_muted else "UNMUTED"
                emoji = "🔇" if self._is_muted else "🎤"
                _log(f"Microphone {emoji} {status} (toggle detected, source={mute_sample.source}, data={mute_sample.raw_hex})")
            else:
                # 0x2f 0x00 = unmuted state, or 0x06 0x00/0x01 mic state (810)
                self._is_muted = bool(mute_sample.muted)
                status = "MUTED" if self._is_muted else "UNMUTED"
                _log(f"Microphone {'🔇' if self._is_muted else '🎤'} {status} (state received, source={mute_sample.source}, data={mute_sample.raw_hex})")
            
            # Force render if mute state changed
            if old_muted != self._is_muted:
                needs_render = True
                if self.notify_mute:
                    self.notifier.send(
                        f"Microphone {'muted' if self._is_muted else 'unmuted'}",
                        self._model_name,
                        icon="microphone-sensitivity-muted-symbolic" if self._is_muted else "audio-input-microphone-symbolic",
                    )
        
        if status_sample is not None:
            if self._apply_status(status_sample):
                needs_render = True
            if status_sample.power_marker:
                self._on_power_on_marker()
        
        # Read back the current state via feature reports (0x45/0x67/0x4a/0x62).
        # This fills in ANC/mic/mix/lights immediately after startup even when
        # the headset sends no events, and keeps them fresh if an event was
        # missed (e.g. the tray started while the headset was already on).
        if (self._refresh_at and time.monotonic() >= self._refresh_at
                and self.hidraw_reader is not None and not self._lighting_busy):
            self._refresh_at = 0.0
            self._last_state_poll = 0.0                  # -> state round below
            self.hidraw_reader._force_battery_poll = True
            self.hidraw_reader._last_battery_poll = 0.0
        if (self.hidraw_reader is not None and not self._lighting_busy
                and _poll_due(self._last_state_poll, STATE_POLL_INTERVAL)):
            self._last_state_poll = time.monotonic()
            try:
                state_sample = self.hidraw_reader.read_state()
                if state_sample is not None:
                    if self._apply_status(state_sample):
                        needs_render = True
            except Exception:
                pass

        # Call lights: re-assert the in-call color after the power-on refresh
        # round (the lights state and the lighting arming do not survive a
        # headset power cycle / dongle re-attach).
        if (self._reapply_call_lights_after_refresh and not self._lighting_busy
                and self.hidraw_reader is not None):
            self._reapply_call_lights_after_refresh = False
            if self._call_active and not self._call_suppressed:
                try:
                    self._reapply_call_lights()
                except Exception:
                    pass
        
        # Light mic-only read-back in case a mute event was missed.
        if (self.hidraw_reader is not None and not self._lighting_busy
                and _poll_due(self._last_mic_poll, MIC_POLL_INTERVAL)):
            self._last_mic_poll = time.monotonic()
            try:
                feat = self.hidraw_reader.read_feature(0x67, 2)
                if feat and feat[0] == 0x67 and feat[1] in (0, 1):
                    st = StatusSample(source=f"hidraw-feat:{self.hidraw_reader.path}",
                                      raw_hex="feature 0x67", ts=time.time())
                    st.mic_muted = (feat[1] == 0)
                    if self._apply_status(st):
                        needs_render = True
            except Exception:
                pass

        # Serial string: try once per hidraw reader lifetime (810 only).
        if not self._serial_tried and self.hidraw_reader is not None:
            self._serial_tried = True
            try:
                self._serial = self.hidraw_reader.read_serial()
                if self._serial:
                    _log(f"Device serial/part number: {self._serial}")
                    needs_render = True
            except Exception:
                pass
        # Automatic lights-off on low battery: evaluated after the event and
        # read-back round above, so a headset that is already below the
        # threshold when the tray starts is handled too (as soon as the
        # lights state is known).
        if self.last_sample is not None:
            try:
                if self._maybe_auto_lights_off(self.last_sample.percent):
                    needs_render = True
            except Exception:
                pass
        # Call lights (--call-lights-only): idle means lights off. One-shot as
        # soon as the reader works - a call in progress keeps the lights on,
        # and a manual lights-on while idle is respected until the next call
        # ends (startup + call transitions only, no fighting the user).
        if (self.call_lights and self.call_lights_only
                and not self._call_only_idle_off_done
                and self.hidraw_reader is not None and not self._lighting_busy
                and not self._call_active and self.last_sample is not None):
            self._call_only_idle_off_done = True
            if self._lights_on is not False:
                _log("Call lights: lights only in calls -> turning the idle lights off")
                try:
                    if self._write_lights_state(False, "call lights only"):
                        needs_render = True
                except Exception:
                    pass
        # Always render, but force update if something changed
        if needs_render or (battery_sample is not None and self._last_label == "--%"):
            self._last_label = None  # Force label update
        self._render()
        return True  # keep timer

    def _charging_label(self) -> str:
        """Quick-popup label for the inferred charging state."""
        charging = getattr(self, "_charging_inferred", None)
        if charging is True:
            return "Charging: yes (inferred)"
        if charging is False:
            return "Charging: no (inferred)"
        return "Charging: --"

    def _render(self):
        percent = self.last_sample.percent if self.last_sample else None
        icon = self._battery_icon_name(percent)

        # Some desktops (e.g. GNOME with the AppIndicator extension) hide the
        # indicator label and tooltips, so draw the percentage into the icon
        # itself (a small badge with the number).
        use_numeric = percent is not None and self._numeric_icons_ok is not False
        if use_numeric:
            try:
                self._update_numeric_icon(percent)
            except Exception as e:
                self._numeric_icons_ok = False
                _log(f"Numeric icon rendering unavailable: {e}")
                use_numeric = False
        if not use_numeric and icon != self._last_icon:
            # Native themed battery icons: crisp vector icons from the icon
            # theme (same family the desktop battery widget uses).
            self.indicator.set_icon_full(icon, f"{self._model_name} Battery")
            self.indicator.set_status(self.AppIndicator.IndicatorStatus.ACTIVE)
            self._last_icon = icon

        # Quick popup: guaranteed-visible numeric value (no age here - the
        # last-check timestamp lives in the Advanced menu).
        if getattr(self, "_status_item", None):
            try:
                if percent is not None:
                    self._status_item.set_label(f"Battery: {percent}%")
                else:
                    self._status_item.set_label("Battery: --%")
            except Exception:
                pass

        # Quick popup: charging state (inferred from the battery trend).
        if getattr(self, "_menu_charging_item", None):
            try:
                self._menu_charging_item.set_label(self._charging_label())
            except Exception:
                pass

        # Estimated runtime left from the battery drain history.
        est_menu, est_tip = None, None
        if getattr(self, "_menu_estimate_item", None):
            try:
                est_menu, est_tip = self.history.summary(percent)
                self._menu_estimate_item.set_label(est_menu or "Est. remaining: --")
            except Exception:
                pass

        err = getattr(self.pyusb_reader, "last_error", None)
        if percent is not None:
            mute_indicator = " 🔇" if self._is_muted else ""
            label = f"{percent}%{mute_indicator}"
        elif err:
            label = "ERR"
        else:
            label = "--%"
        
        # Always update label if we have battery data or if label changed
        # Force update if we have data but label is still showing "--%"
        should_update = (
            label != self._last_label or 
            self._last_label is None or
            (percent is not None and self._last_label == "--%")
        )
        
        if should_update:
            try:
                self.indicator.set_label(label, "")
                self._last_label = label
                # Log when label is updated for debugging
                if percent is not None:
                    _log(f"Tray label updated: {label}")
            except Exception as e:
                # Some tray implementations don't support set_label
                _log(f"Error updating label: {e}")
                pass

        # Menu items for the extra headset state (quick popup + advanced rows)
        try:
            if getattr(self, "_adv_updated_item", None) is not None:
                if percent is not None:
                    age_s = max(0.0, time.time() - self.last_sample.ts)
                    self._adv_updated_item.set_label(f"Last update: {age_s:.0f}s ago")
                else:
                    self._adv_updated_item.set_label("Last update: --")
            if getattr(self, "_menu_anc_item", None) is not None:
                anc_label = StatusSample.ANC_NAMES.get(self._anc, None) if self._anc is not None else None
                self._menu_anc_item.set_label(f"ANC: {anc_label or '--'}")
            # Show mic state only once we have received any mute/mic event:
            if self.last_mute_sample is not None:
                mic = "muted" if self._is_muted else "on"
            else:
                mic = "--"
            if getattr(self, "_menu_mic_item", None) is not None:
                self._menu_mic_item.set_label(f"Microphone: {mic}")
            tmp_mix = StatusSample(mix=self._mix)
            if getattr(self, "_menu_mix_item", None) is not None:
                self._menu_mix_item.set_label(f"Game/Chat: {tmp_mix.mix_label() or '--'}")
            if getattr(self, "_menu_lights_item", None) is not None:
                lights_txt = "--" if self._lights_on is None else ("on" if self._lights_on else "off")
                self._menu_lights_item.set_label(f"Lights: {lights_txt}")
            if getattr(self, "_menu_sidetone_item", None) is not None:
                side_txt = StatusSample.SIDETONE_NAMES.get(self._sidetone) if self._sidetone is not None else None
                self._menu_sidetone_item.set_label(f"Sidetone: {side_txt or '--'}")
            if getattr(self, "_menu_auto_power_off_item", None) is not None:
                apo_txt = StatusSample.AUTO_POWER_OFF_NAMES.get(self._auto_power_off) if self._auto_power_off is not None else None
                self._menu_auto_power_off_item.set_label(f"Auto power off: {apo_txt or '--'}")
            if getattr(self, "_menu_auto_lights_off_item", None) is not None:
                threshold = getattr(self, "lights_off_threshold", 0)
                self._menu_auto_lights_off_item.set_label(
                    f"Auto lights off: at {threshold}%" if threshold > 0
                    else "Auto lights off: disabled"
                )
            if getattr(self, "_menu_call_lights_item", None) is not None:
                self._menu_call_lights_item.set_label(
                    f"Call lights: {self._call_lights_label()}")
            if getattr(self, "_sidetone_menu_item", None) is not None:
                # Grey out the sidetone control while muted (mirrors the
                # QuantumENGINE behaviour of disabling sidetone on mute).
                self._sidetone_menu_item.set_sensitive(not self._is_muted)
            if getattr(self, "_menu_lights_toggle_item", None) is not None and self._lights_on is not None:
                self._menu_lights_toggle_item.set_label("Lights: turn off" if self._lights_on else "Lights: turn on")
            self._update_sidetone_radios()
            self._update_auto_power_off_radios()
        except Exception:
            pass
        # Keep an open Lighting Editor's serial footer in sync (the serial is
        # fetched once per reader lifetime and arrives via this render pass).
        if getattr(self, "_lighting_editor", None) is not None:
            try:
                self._lighting_editor_update_serial()
            except Exception:
                pass

        # Tooltip with freshness + source + mute status
        if self.last_sample:
            age_s = max(0.0, time.time() - self.last_sample.ts)
            mute_status = "🔇 MUTED" if self._is_muted else "🎤 Active"
            anc_status = StatusSample.ANC_NAMES.get(self._anc, "--") if self._anc is not None else "--"
            mix_status = StatusSample(mix=self._mix).mix_label() or "--"
            serial_status = self._serial or "--"
            lights_status = "--" if self._lights_on is None else ("on" if self._lights_on else "off")
            sidetone_status = StatusSample.SIDETONE_NAMES.get(self._sidetone) if self._sidetone is not None else "--"
            apo_status = StatusSample.AUTO_POWER_OFF_NAMES.get(self._auto_power_off) if self._auto_power_off is not None else "--"
            auto_lights_off_status = (f"at {self.lights_off_threshold}%"
                                      if getattr(self, "lights_off_threshold", 0) > 0 else "disabled")
            call_lights_status = (self._call_lights_label()
                                  if getattr(self, "call_lights", False) else None)
            call_lights_line = (f"Call lights: {call_lights_status}\n"
                                if call_lights_status else "")
            est_line = f"{est_tip}\n" if est_tip else ""
            charging = getattr(self, "_charging_inferred", None)
            charging_status = ("yes (inferred)" if charging is True
                               else "no (inferred)" if charging is False else "--")
            tip = (f"{self._model_name}: {self.last_sample.percent}%\n"
                   f"Charging: {charging_status}\n"
                   f"Microphone: {mute_status}\n"
                   f"ANC: {anc_status}\n"
                   f"Game/Chat mix: {mix_status}\n"
                   f"Lights: {lights_status}\n"
                   f"Auto lights off: {auto_lights_off_status}\n"
                   f"{call_lights_line}"
                   f"Sidetone: {sidetone_status}\n"
                   f"Auto power off: {apo_status}\n"
                   f"{est_line}"
                   f"Serial: {serial_status}\n"
                   f"Source: {self.last_sample.source}\n"
                   f"Updated: {age_s:.0f}s ago\n"
                   f"Data: {self.last_sample.raw_hex}")
        else:
            src = "hidraw" if self.hidraw_reader else "pyusb"
            extra = ""
            if src == "pyusb" and getattr(self.pyusb_reader, "last_error", None):
                extra = f"\nError: {self.pyusb_reader.last_error}"
            mute_status = "🔇 MUTED" if self._is_muted else "🎤 Active"
            tip = f"{self._model_name}: no reading yet\nMicrophone: {mute_status}\nTrying via: {src}{extra}\nTip: use the headset (volume/buttons) to generate traffic."
        try:
            title = f"{self._model_name} Battery {percent}%" if percent is not None else f"{self._model_name} Battery"
            self.indicator.set_title(title)
        except Exception:
            pass
        # Some implementations show tooltip via icon description:
        try:
            self.indicator.set_icon_desc(tip)
        except Exception:
            pass

    def run(self):
        # Handle Ctrl+C nicely when launched from terminal
        import signal

        signal.signal(signal.SIGINT, lambda *_: self._quit())
        signal.signal(signal.SIGTERM, lambda *_: self._quit())
        self.Gtk.main()


def build_arg_parser() -> argparse.ArgumentParser:
    """CLI parser (separate from main() so the flag defaults are testable)."""
    parser = argparse.ArgumentParser(description="JBL Quantum 810 tray battery monitor (AppIndicator)")
    parser.add_argument("--refresh", type=float, default=1.0, help="Refresh interval in seconds (default: 1.0)")
    parser.add_argument(
        "--prefer-pyusb",
        action="store_true",
        help="(default) Tries pyusb first (recommended for the Quantum 810)",
    )
    parser.add_argument(
        "--prefer-hidraw",
        action="store_true",
        help="Prefer hidraw first (recommended for the Quantum 810)",
    )
    parser.add_argument(
        "--pyusb-detach-kernel",
        action="store_true",
        help="(compat) Ignored: the default behavior already tries best-effort detach like jbl_battery_simple.py",
    )
    parser.add_argument(
        "--numeric-icon",
        action="store_true",
        help="Draw the percentage into the icon as a custom badge with a "
        "'JBL' tag (now the default)",
    )
    parser.add_argument(
        "--no-numeric-icon",
        action="store_true",
        help="Use native themed battery icons instead of the custom badge",
    )
    parser.add_argument(
        "--enable-controls",
        action="store_true",
        help="(compat) The headset controls are ON by default now; use "
        "--no-controls to turn them off.",
    )
    parser.add_argument(
        "--no-controls",
        action="store_true",
        help="Do not add the headset controls to the menu (ANC cycle, lights "
        "toggle, sidetone, auto power off, Lighting Editor). They are on by "
        "default and CHANGE device state via HID feature reports.",
    )
    parser.add_argument(
        "--lighting-delay",
        type=float,
        default=LIGHT_SET_DELAY,
        help="Pause between lighting SET reports in seconds (default: %.2f). "
             "Raise it if color mixing reappears, lower it for snappier "
             "changes." % LIGHT_SET_DELAY,
    )
    parser.add_argument(
        "--lighting-reset-segments",
        type=lambda s: 0 if int(s, 0) == 0 else max(1, min(int(s, 0), LIGHT_MAX_SEGMENTS)),
        default=LIGHT_RESET_SEGMENTS,
        help="Lighting clearing pass: segments written per element before "
             "the final 5-segment table (default: %d, clamped to 1..%d; 0 "
             "disables). QuantumENGINE never sends more than 5 - higher "
             "counts wedge the lighting MCU."
             % (LIGHT_RESET_SEGMENTS, LIGHT_MAX_SEGMENTS),
    )
    parser.add_argument(
        "--no-notifications",
        action="store_true",
        help="Disable desktop notifications (low battery, dongle "
        "connect/disconnect).",
    )
    parser.add_argument(
        "--notify-mute",
        action="store_true",
        help="Also send a desktop notification on every mute change.",
    )
    parser.add_argument(
        "--auto-lights-off",
        type=lambda s: max(0, min(100, int(s, 0))),
        default=LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT,
        metavar="PERCENT",
        help="Automatically turn the headset lights off once when the battery "
        "drops to PERCENT or below (default: %d - the level where the headset "
        "itself starts emitting warning sounds; 0 disables). This changes "
        "device state via feature report 0x4b and is independent of "
        "--enable-controls." % LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT,
    )
    parser.add_argument(
        "--call-lights",
        action="store_true",
        help="(compat) The in-call lights are ON by default now; use "
        "--no-call-lights to turn them off.",
    )
    parser.add_argument(
        "--no-call-lights",
        action="store_true",
        help="Disable the in-call lights (no red lights while Discord/Zoom/"
        "Teams/Slack/... captures the microphone). Toggleable at runtime in "
        "the Lighting Editor.",
    )
    parser.add_argument(
        "--call-color",
        default="ff0000",
        metavar="RRGGBB",
        help="In-call light color (default: ff0000 = bright red).",
    )
    parser.add_argument(
        "--call-apps",
        default=None,
        metavar="PATTERNS",
        help="Comma-separated app-name substrings that count as a call "
             "(replaces the built-in list: %s)."
             % ", ".join(DEFAULT_CALL_APP_PATTERNS),
    )
    parser.add_argument(
        "--call-any-mic",
        action="store_true",
        help="Count any app capturing the microphone as a call "
        "(--call-apps is then ignored).",
    )
    parser.add_argument(
        "--call-hangover",
        type=float,
        default=CALL_HANGOVER_SECONDS,
        metavar="SEC",
        help="Seconds to wait after the last call capture stream disappears "
             "before restoring the lighting (default: %.0f)."
             % CALL_HANGOVER_SECONDS,
    )
    parser.add_argument(
        "--call-lights-only",
        action="store_true",
        help="Keep the lights off while idle and only turn them on (in the "
        "in-call color) during a call. A manual lights-on while idle is "
        "respected until the next call ends.",
    )
    parser.add_argument(
        "--call-lights-keep-off",
        action="store_true",
        help="Never turn the lights on for a call: only recolor red when they "
        "happen to be on (strict power saving).",
    )
    parser.add_argument(
        "--call-lights-min-battery",
        type=lambda s: max(0, min(100, int(s, 0))),
        default=0,
        metavar="PERCENT",
        help="Do not light the in-call color at or below PERCENT battery "
        "(default: 0 = no guard).",
    )
    return parser


def main() -> int:
    args = build_arg_parser().parse_args()

    call_apps = None
    if args.call_apps:
        call_apps = tuple(p.strip() for p in args.call_apps.split(",") if p.strip())

    app = BatteryTrayApp(
        refresh_seconds=args.refresh,
        prefer_pyusb=(not args.prefer_hidraw),
        pyusb_detach=args.pyusb_detach_kernel,
        numeric_icon=(not args.no_numeric_icon),
        enable_controls=(not args.no_controls),
        notifications=(not args.no_notifications),
        notify_mute=args.notify_mute,
        lighting_delay=args.lighting_delay,
        lighting_reset_segments=args.lighting_reset_segments,
        lights_off_threshold=args.auto_lights_off,
        call_lights=(not args.no_call_lights),
        call_color=parse_call_color(args.call_color),
        call_apps=call_apps,
        call_any_mic=args.call_any_mic,
        call_hangover=args.call_hangover,
        call_lights_only=args.call_lights_only,
        call_lights_keep_off=args.call_lights_keep_off,
        call_lights_min_battery=args.call_lights_min_battery,
    )
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

