"""Behavioural tests for the QuantumENGINE-parity patch. usage: test_patch.py <module.py> [legacy]"""
import errno, importlib.util, os, sys, tempfile, threading, time, types
from unittest import mock

# --- platform stubs (Windows has no fcntl / O_NONBLOCK) -----------------------------------
os.O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
state = {"active": 0, "max": 0, "calls": [], "delay": 0.0, "reply": None}
st_lock = threading.Lock()

def fake_ioctl(fd, request, buf, mutate=True):
    with st_lock:
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
    try:
        time.sleep(state["delay"])
        length = (request >> 16) & 0x3FFF
        direction = "GET" if (request & 0xFF) == 0x07 else "SET"
        state["calls"].append((direction, bytes(buf[:1]), length))
        if direction == "GET" and isinstance(buf, bytearray) and state["reply"] is not None:
            r = state["reply"](bytes(buf[:1])[0])
            if r:
                buf[:len(r)] = r
        return len(buf)
    finally:
        with st_lock:
            state["active"] -= 1

import fcntl as _real_fcntl
sys.modules["fcntl"] = types.SimpleNamespace(ioctl=fake_ioctl, flock=_real_fcntl.flock,
                                             LOCK_EX=_real_fcntl.LOCK_EX, LOCK_NB=_real_fcntl.LOCK_NB)

def load(path, env=None):
    for k in ("JBL_TRAY_LEGACY_POLLING", "JBL_TRAY_LEGACY_LIGHTING"):
        os.environ.pop(k, None)
    os.environ.update(env or {})
    spec = importlib.util.spec_from_file_location("tray_mod_%d" % id(env), path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m

results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (("  [" + str(detail) + "]") if detail else ""))

def reset():
    state.update(active=0, max=0, calls=[], delay=0.0, reply=None)

def new_reader(m):
    tmp = tempfile.NamedTemporaryFile(delete=False); tmp.close()
    r = m.HidrawBatteryReader(tmp.name)
    r._ensure_open()
    return r

path = sys.argv[1]
m = load(path)
patched = hasattr(m, "_poll_due")
print("module:", path, "| patched:", patched)

# 1. concurrency: SET burst thread vs GET threads -------------------------------------------
reset(); state["delay"] = 0.01
r = new_reader(m)
def burst():
    for _ in range(10):
        r.send_feature_bytes(bytes([0x4D, 0, 0, 1, 2, 3, 2, 0]))
def getter():
    for _ in range(10):
        r.read_feature(0x67, 2)
ts = [threading.Thread(target=burst), threading.Thread(target=getter), threading.Thread(target=getter)]
[t.start() for t in ts]; [t.join() for t in ts]
check("one HID request in flight (max concurrent ioctls == 1)", state["max"] == 1, "max=%d" % state["max"])

if not patched:
    print("\n(original module: remaining checks apply to the patched file only)")
    sys.exit(0 if True else 1)

# 2. event-driven battery poll ---------------------------------------------------------------
reset()
r = new_reader(m)
state["reply"] = lambda rid: bytes([0x49, 77]) if rid == 0x49 else None
b1 = r._poll_feature_battery()
b2 = r._poll_feature_battery()
r._force_battery_poll = True
b3 = r._poll_feature_battery()
gets = [c for c in state["calls"] if c[0] == "GET"]
check("battery GET once at attach, none after", b1 == 77 and b2 is None, "b1=%s b2=%s" % (b1, b2))
check("forced GET after power-on, then quiet again", b3 == 77 and r._force_battery_poll is False and len(gets) == 2, "gets=%d" % len(gets))

# 3. non-blocking poll while a burst holds the lock -----------------------------------------
reset()
r = new_reader(m)
state["reply"] = lambda rid: bytes([0x49, 55])
r._last_battery_poll = 0.0
got = {}
def hold():
    with r._io_lock:
        time.sleep(0.4)
t = threading.Thread(target=hold); t.start(); time.sleep(0.05)
t0 = time.monotonic(); res = r._poll_feature_battery(); dt = time.monotonic() - t0
t.join()
check("poll returns immediately while lock is held", res is None and dt < 0.2, "dt=%.3f" % dt)
check("busy poll does not disable battery polling", r._feature_poll_ok is not False and r._last_battery_poll == 0.0,
      "ok=%s last=%s" % (r._feature_poll_ok, r._last_battery_poll))

# 4. poll_all keeps the power-on marker ------------------------------------------------------
def feed(packets):
    q = list(packets)
    def fake_read(fd, n):
        if q:
            return q.pop(0)
        raise OSError(errno.EAGAIN, "again")
    return fake_read

reset(); r = new_reader(m)
burst_pk = [b"\x02\x01", b"\x03\x00", b"\x06\x01", b"\x07\x01", b"\x08\x50", b"\x09\x01", b"\x10\x08"]
with mock.patch("os.read", feed(burst_pk)):
    batt, mute, status = r.poll_all()
check("power-on burst: marker survives trailing 0x10 event", status is not None and status.power_marker and status.mix == 8,
      "status=%s" % (status,))
reset(); r = new_reader(m)
with mock.patch("os.read", feed([b"\x09\x00"])):
    batt, mute, status = r.poll_all()
check("0x09 00 (headset gone) is not a power-on marker", status is None or not status.power_marker)
check("parse: 0x03 marker", m.parse_status_from_packet(b"\x03\x00").power_marker)

# 5. GET lengths on the wire -----------------------------------------------------------------
reset(); r = new_reader(m)
r._armed_at = 0.0
r.arm_lighting(force=True)
lens = {c[1][0]: c[2] for c in state["calls"] if c[0] == "GET"}
check("arming GETs are 2 bytes (13 for 0x51)", lens and all(v == 2 for k, v in lens.items() if k != 0x51) and lens.get(0x51) == 13,
      {hex(k): v for k, v in lens.items()})
check("arming GET order unchanged", [c[1][0] for c in state["calls"]] == list(m.LIGHT_ARM_GET_RIDS))

# 6. lighting recipe -------------------------------------------------------------------------
class Rec:
    def __init__(self):
        self.sent = []; self._io_lock = threading.RLock(); self.gets = []
    def arm_lighting(self, force=False): return True
    def send_feature_bytes(self, data, delay=0.0): self.sent.append(bytes(data)); return True
    def read_feature(self, rid, length=16): self.gets.append((rid, length)); return bytes([rid, 1])

def run_light(mod, table):
    rec = Rec()
    fake = types.SimpleNamespace(
        lighting_delay=0.0, lighting_reset_segments=5, hidraw_reader=rec, _lighting_tempo=0x64,
        _lighting_mode=None, _lighting_abort=False, _lights_on=None, _lighting_last_end=0.0,
        GLib=types.SimpleNamespace(idle_add=lambda *a, **k: None), _render=lambda: None)
    App = mod.BatteryTrayApp
    fake._apply_lighting_locked = App._apply_lighting_locked.__get__(fake)
    fake._commit_lights_on = App._commit_lights_on.__get__(fake)
    return rec, fake, App

col = (0x10, 0x20, 0x30)
table = {0: [col] * 5, 1: [col] * 5}
rec, fake, App = run_light(m, table)
App._apply_lighting(fake, table)
ids = [s[0] for s in rec.sent]
check("QE recipe: 12 table reports + single 4b 01", ids.count(0x4C) == 2 and ids.count(0x4D) == 10 and rec.sent[-1] == b"\x4b\x01"
      and b"\x4b\x00" not in rec.sent and len(rec.sent) == 13, "n=%d" % len(rec.sent))
check("QE recipe: no read-back GET", rec.gets == [])
check("segment counts within 1..5", all(s[3] <= 5 for s in rec.sent if s[0] == 0x4C))

t0 = time.monotonic(); App._apply_lighting(fake, table); dt = time.monotonic() - t0
check("second burst waits >= LIGHT_MIN_BURST_GAP", dt >= m.LIGHT_MIN_BURST_GAP - 0.05, "dt=%.2f" % dt)

abort_fake = types.SimpleNamespace(**{**fake.__dict__, "_lighting_abort": True, "_lighting_last_end": time.monotonic()})
abort_fake._apply_lighting_locked = App._apply_lighting_locked.__get__(abort_fake)
rec.sent.clear()
t0 = time.monotonic(); App._apply_lighting(abort_fake, table); dt = time.monotonic() - t0
check("aborted burst skips the gap and sends nothing", dt < 0.3 and rec.sent == [], "dt=%.2f n=%d" % (dt, len(rec.sent)))

ml = load(path, {"JBL_TRAY_LEGACY_LIGHTING": "1"})
rec2, fake2, App2 = run_light(ml, table)
fake2._lighting_last_end = 0.0
App2._apply_lighting(fake2, table)
ids2 = [s[0] for s in rec2.sent]
check("legacy recipe restored via env (clear pass + 4b 00 flick + read-back)",
      ids2.count(0x4C) == 4 and b"\x4b\x00" in rec2.sent and rec2.gets, "n=%d" % len(rec2.sent))

# 7. polling constants / helper --------------------------------------------------------------
check("default: all poll intervals 0", (m.BATTERY_POLL_INTERVAL, m.MIC_POLL_INTERVAL, m.STATE_POLL_INTERVAL) == (0.0, 0.0, 0.0))
mp = load(path, {"JBL_TRAY_LEGACY_POLLING": "1"})
check("legacy polling env restores 60/5/300", (mp.BATTERY_POLL_INTERVAL, mp.MIC_POLL_INTERVAL, mp.STATE_POLL_INTERVAL) == (60.0, 5.0, 300.0))
check("_poll_due semantics", m._poll_due(0.0, 0.0) and not m._poll_due(time.monotonic(), 0.0)
      and m._poll_due(time.monotonic() - 10, 5.0) and not m._poll_due(time.monotonic(), 5.0))

# 8. _tick: marker -> one refresh after delay, no timer polls --------------------------------
App = m.BatteryTrayApp
reader = mock.MagicMock()
reader.read_state.return_value = None
reader.read_feature.return_value = None
reader.path = "x"
marker = m.StatusSample(power_marker=True, source="t", ts=time.time())
tick_self = mock.MagicMock()
tick_self.hidraw_reader = reader
tick_self._lighting_busy = False
tick_self._refresh_at = 0.0
tick_self._last_state_poll = time.monotonic()   # attach round already done
tick_self._last_mic_poll = time.monotonic()
tick_self._serial_tried = True
tick_self._is_muted = False
tick_self.pyusb_reader = None
tick_self.last_sample = None
tick_self._last_label = "x"
tick_self._apply_status.return_value = False
tick_self._on_power_on_marker = App._on_power_on_marker.__get__(tick_self)
tick_self._read_all_once.return_value = (None, None, marker)
App._tick(tick_self)
check("tick: marker schedules a refresh, no GET yet", tick_self._refresh_at > 0 and reader.read_state.call_count == 0)
tick_self._read_all_once.return_value = (None, None, None)
App._tick(tick_self)
check("tick: still waiting inside the 100 ms window", reader.read_state.call_count == 0)
time.sleep(m.POWER_ON_REFRESH_DELAY + 0.05)
App._tick(tick_self)
check("tick: exactly one state round after the delay", reader.read_state.call_count == 1 and tick_self._refresh_at == 0.0
      and reader._force_battery_poll is True)
for _ in range(5):
    App._tick(tick_self)
check("tick: no further rounds (event-driven)", reader.read_state.call_count == 1,
      "state=%d mic=%d" % (reader.read_state.call_count, reader.read_feature.call_count))

tick_self._lighting_busy = True
tick_self._last_state_poll = 0.0
App._tick(tick_self)
check("tick: polls deferred while a lighting burst runs", reader.read_state.call_count == 1)

# 9. sidetone guard ---------------------------------------------------------------------------
def sidetone_case(reply):
    rd = mock.MagicMock()
    rd.read_feature.return_value = reply
    rd.send_feature.return_value = True
    s = types.SimpleNamespace(hidraw_reader=rd, _is_muted=False, _sidetone=0,
                              _update_sidetone_radios=lambda: None)
    App._set_sidetone(s, 2)
    return rd, s
rd, s = sidetone_case(bytes([0x67, 0x00]))
check("sidetone refused when fresh GET says muted (stale cache was 'unmuted')", rd.send_feature.call_count == 0 and s._is_muted is True)
rd, s = sidetone_case(bytes([0x67, 0x01]))
check("sidetone sent when fresh GET says unmuted", rd.send_feature.call_count == 1)


# 10. auto lights-off on low battery ---------------------------------------------------------
check("auto lights-off: default threshold 15% (headset warning level), 3% re-arm margin",
      m.LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT == 15 and m.LIGHTS_OFF_REARM_MARGIN == 3)

def auto_lights_case(threshold=15, lights_on=True, send_ok=True, busy=False):
    rd = mock.MagicMock()
    rd.send_feature.return_value = send_ok
    rd.read_feature.return_value = bytes([0x4A, 0])
    notifier = mock.MagicMock()
    s = types.SimpleNamespace(
        lights_off_threshold=threshold, _lights_off_fired=False, _lights_on=lights_on,
        hidraw_reader=rd, _lighting_busy=busy, _lighting_abort=False,
        _lighting_pending={"x": 1}, _model_name="JBL Quantum810 Wireless",
        notifier=notifier,
    )
    s._maybe_auto_lights_off = App._maybe_auto_lights_off.__get__(s)
    return s, rd, notifier

s, rd, nt = auto_lights_case()
fired = App._maybe_auto_lights_off(s, 20)
check("auto lights-off: nothing above the threshold", fired is False and rd.send_feature.call_count == 0)
fired = App._maybe_auto_lights_off(s, 15)
check("auto lights-off: fires at 15% (0x4b 0), flips state, notifies once",
      fired is True and rd.send_feature.call_args_list == [mock.call(0x4B, 0)]
      and s._lights_on is False and nt.send.call_count == 1)
fired = App._maybe_auto_lights_off(s, 10)
check("auto lights-off: does not repeat while still low", fired is False and rd.send_feature.call_count == 1)
App._maybe_auto_lights_off(s, 20)  # > threshold + margin -> re-arm
s._lights_on = True
fired = App._maybe_auto_lights_off(s, 14)
check("auto lights-off: re-arms after recovery and fires again",
      fired is True and rd.send_feature.call_count == 2 and nt.send.call_count == 2)

s, rd, nt = auto_lights_case(threshold=0)
check("auto lights-off: threshold 0 disables",
      App._maybe_auto_lights_off(s, 5) is False and rd.send_feature.call_count == 0)

s, rd, nt = auto_lights_case(lights_on=False)
fired = App._maybe_auto_lights_off(s, 10)
check("auto lights-off: skipped when lights already off (crossing remembered)",
      fired is False and rd.send_feature.call_count == 0 and s._lights_off_fired is True)

s, rd, nt = auto_lights_case(lights_on=None)
fired = App._maybe_auto_lights_off(s, 10)
check("auto lights-off: unknown lights state still turns lights off",
      fired is True and rd.send_feature.call_count == 1 and s._lights_on is False)

s, rd, nt = auto_lights_case(busy=True)
fired = App._maybe_auto_lights_off(s, 10)
check("auto lights-off: aborts an in-flight lighting write",
      fired is True and s._lighting_abort is True and s._lighting_pending is None)

s, rd, nt = auto_lights_case(send_ok=False)
fired = App._maybe_auto_lights_off(s, 10)
fired2 = App._maybe_auto_lights_off(s, 10)
check("auto lights-off: failed send leaves flag unset and retries",
      fired is False and fired2 is False and s._lights_off_fired is False
      and rd.send_feature.call_count == 2)

s, rd, nt = auto_lights_case()
s.hidraw_reader = None
check("auto lights-off: no hidraw reader -> no action",
      App._maybe_auto_lights_off(s, 10) is False and rd.send_feature.call_count == 0)

# --- HID lock (tray vs tools) -------------------------------------------------------------
import subprocess
lock_dir = tempfile.mkdtemp()
os.environ["XDG_RUNTIME_DIR"] = lock_dir
sys.modules["fcntl"] = _real_fcntl
m2 = load(sys.argv[1])
m2.HID_LOCK_PATH = os.path.join(lock_dir, "jbl-quantum-hid.lock")
fd = m2.acquire_hid_lock()
check("tray acquires HID lock", fd is not None)
check("second acquirer is refused while held", m2.acquire_hid_lock() is None)
tool = os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "tools", "jbl_status.py")
code = ("import sys; sys.path.insert(0, %r); import jbl_status as j; "
        "r = j.JblStatusReader(path='/dev/null-none'); r.open()" % os.path.dirname(tool))
p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                   env={**os.environ, "XDG_RUNTIME_DIR": lock_dir})
check("tool refuses while tray holds lock (exit 2)", p.returncode == 2 and "tray" in p.stderr, p.stderr[:80])
p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                   env={**os.environ, "XDG_RUNTIME_DIR": lock_dir, "JBL_TOOLS_FORCE": "1"})
check("JBL_TOOLS_FORCE=1 overrides", p.returncode != 2, p.stderr[:80])
os.close(fd)
p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                   env={**os.environ, "XDG_RUNTIME_DIR": lock_dir})
check("tool runs once tray released lock", p.returncode != 2, p.stderr[:80])
# --- SVG tray icon ------------------------------------------------------------------------
import xml.dom.minidom
for pct in (0, 5, 15, 67, 100):
    for dark in (True, False):
        xml.dom.minidom.parseString(m2._build_badge_svg(pct, dark))
check("badge SVG is well-formed XML for 0..100, both themes", True)
check("light/dark use different ink", "#f2f2f2" in m2._build_badge_svg(50, True)
      and "#2b2b2b" in m2._build_badge_svg(50, False))
check("level colour: green/amber/red", "#3fbf5a" in m2._build_badge_svg(80, True)
      and "#f0a500" in m2._build_badge_svg(30, True) and "#e5484d" in m2._build_badge_svg(10, True))
check("fill width tracks percent", 'width="43.0"' in m2._build_badge_svg(50, True))
svgdir = tempfile.mkdtemp()
pth = m2._badge_svg_path(svgdir, 42, True)
check("SVG badge written to cache", m2._write_badge_svg(42, pth, True) and os.path.getsize(pth) > 100)

# --- charging inference (battery trend; HID has no charging flag) ----------------------------
def hist_case(samples):
    h = m.BatteryHistory(csv_path=os.path.join(tempfile.mkdtemp(), "h.csv"), enabled=False)
    h._samples = list(samples)
    return h

now = time.time()
h = hist_case([(now - 900, 60), (now - 300, 62)])
check("charging inference: rising battery -> True", h.charging_inferred() is True)
h = hist_case([(now - 900, 60), (now - 300, 58)])
check("charging inference: falling battery -> False", h.charging_inferred() is False)
h = hist_case([(now - 900, 60), (now - 300, 60)])
check("charging inference: flat battery -> None", h.charging_inferred() is None)
h = hist_case([(now - 60, 60)])
check("charging inference: single sample -> None", h.charging_inferred() is None)
h = hist_case([(now - 1500, 50), (now - 300, 60)])
check("charging inference: regression slope wins for long spans", h.charging_inferred() is True)

h = hist_case([(now - 900, 60), (now - 300, 62)])
check("estimate summary: charging yields no menu/tooltip line (no Charging in Advanced)",
      h.summary(62) == (None, None))
h = hist_case([(now - 900, 62), (now - 300, 60)])
check("estimate summary: discharging still shows Est. remaining",
      (h.summary(60)[0] or "").startswith("Est. remaining:"))

cl = types.SimpleNamespace(_charging_inferred=None)
check("charging label: unknown -> --", App._charging_label(cl) == "Charging: --")
cl._charging_inferred = True
check("charging label: rising -> yes (inferred)", App._charging_label(cl) == "Charging: yes (inferred)")
cl._charging_inferred = False
check("charging label: falling -> no (inferred)", App._charging_label(cl) == "Charging: no (inferred)")

# --- hand-editable SVG assets ----------------------------------------------------------------
repo_root = os.path.dirname(os.path.abspath(sys.argv[1]))
asset_dir = os.path.join(repo_root, "assets")
asset_files = ["app-icon.svg", "tray-badge.svg", "icons/battery.svg", "icons/charging.svg",
               "icons/game-chat.svg", "icons/microphone.svg", "icons/anc.svg",
               "icons/lights.svg", "icons/advanced.svg", "icons/refresh.svg"]
missing = [rel for rel in asset_files if not os.path.exists(os.path.join(asset_dir, rel))]
check("assets/ contains all hand-editable SVG files", not missing, missing)
for rel in asset_files:
    xml.dom.minidom.parse(os.path.join(asset_dir, rel))
check("all SVG assets are well-formed XML", True)

tmp_assets = tempfile.mkdtemp()
with open(os.path.join(tmp_assets, "tray-badge.svg"), "w", encoding="utf-8") as f:
    f.write('<svg xmlns="http://www.w3.org/2000/svg"><!-- custom --><g color="{{INK}}">{{DIGITS}}'
            '<rect width="{{BAR_WIDTH}}" fill="{{FILL}}"/></g></svg>')
os.environ["JBL_TRAY_ASSETS_DIR"] = tmp_assets
try:
    svg = m2._build_badge_svg(50, True)
    check("badge SVG uses edited assets/tray-badge.svg template",
          "custom" in svg and 'width="43.0"' in svg and "#3fbf5a" in svg and "{{" not in svg)
finally:
    os.environ.pop("JBL_TRAY_ASSETS_DIR", None)
os.environ["JBL_TRAY_ASSETS_DIR"] = os.path.join(tmp_assets, "missing")
try:
    fb = m2._build_badge_svg(50, True)
    check("badge SVG falls back to built-in template when assets are missing",
          'width="43.0"' in fb and "#f2f2f2" in fb and "{{" not in fb)
finally:
    os.environ.pop("JBL_TRAY_ASSETS_DIR", None)
pth2 = m2._badge_svg_path(svgdir, 42, True)
check("SVG cache filename includes template hash",
      os.path.basename(pth2).startswith("jbl-quantum-svg-v") and pth2.endswith("-dark-42.svg"))

# --- menu structure (fake GTK; quick popup vs Advanced submenu) ------------------------------
class FakeWidget:
    def __init__(self, label="", **_kw):
        self.label = label
        self.children = []
        self.submenu = None
        self.image = None
        self.sensitive = True
        self.active = False
        self.handlers = {}
    def append(self, w): self.children.append(w)
    def set_label(self, s): self.label = s
    def set_sensitive(self, v): self.sensitive = v
    def set_submenu(self, m): self.submenu = m
    def set_image(self, img): self.image = img
    def set_always_show_image(self, v): pass
    def connect(self, sig, fn): self.handlers[sig] = fn
    def join_group(self, other): pass
    def set_active(self, v): self.active = v
    def show_all(self): pass

Noop = lambda *a, **k: None
def fake_menu_app(enable_controls):
    app = types.SimpleNamespace(
        Gtk=types.SimpleNamespace(
            Menu=FakeWidget, MenuItem=FakeWidget, SeparatorMenuItem=FakeWidget,
            RadioMenuItem=FakeWidget, ImageMenuItem=FakeWidget,
            Image=types.SimpleNamespace(new_from_file=lambda p: ("img", p)),
        ),
        enable_controls=enable_controls,
        _cycle_anc=Noop, _toggle_lights=Noop, _on_sidetone_radio=Noop,
        _on_auto_power_off_radio=Noop, _open_lighting_editor=Noop,
        _force_refresh=Noop, _quit=Noop,
    )
    app._menu_icon = App._menu_icon.__get__(app)
    app._make_menu_item = App._make_menu_item.__get__(app)
    app._build_menu = App._build_menu.__get__(app)
    return app

def by_label(widgets, label):
    return [w for w in widgets if w.label == label]

app = fake_menu_app(False)
quick = app._build_menu()
labels = [w.label for w in quick.children]
check("quick popup: battery/charging/game-chat/mic only (controls off)",
      labels[:4] == ["Battery: --%", "Charging: --", "Game/Chat: --", "Microphone: --"]
      and "Advanced" in labels and labels[-1] == "Quit"
      and not any("Cycle ANC" in l for l in labels) and not any("Lights" in l for l in labels))
adv = by_label(quick.children, "Advanced")[0].submenu
adv_labels = [w.label for w in adv.children]
check("advanced submenu: status rows + Refresh now, no controls when disabled",
      all(l in adv_labels for l in ("Last update: --", "Est. remaining: --", "ANC: --",
                                    "Lights: --", "Sidetone: --", "Auto power off: --",
                                    "Auto lights off: --", "Refresh now"))
      and "Audio" not in adv_labels and "Lighting Editor…" not in adv_labels
      and "Power" not in adv_labels)
check("advanced submenu: no duplicated battery/charging/mic/game-chat/serial rows",
      not any(l.startswith("Battery") or l.startswith("Charging")
              or l.startswith("Microphone") or l.startswith("Game/Chat")
              or l.startswith("Serial")
              for l in adv_labels))
batt_q = by_label(quick.children, "Battery: --%")[0]
check("quick popup rows carry SVG icons from assets/icons",
      batt_q.image == ("img", m._asset_path("icons", "battery.svg")))
check("quick popup does not show the last-check battery row",
      not any("updated" in l or "waiting" in l for l in labels))

app = fake_menu_app(True)
quick = app._build_menu()
labels = [w.label for w in quick.children]
check("quick popup: ANC + Lights quick actions with --enable-controls",
      "Cycle ANC (off -> on -> talk-through)" in labels and "Lights: toggle" in labels)
adv = by_label(quick.children, "Advanced")[0].submenu
adv_labels = [w.label for w in adv.children]
check("advanced submenu: QE-style Audio / Lighting Editor / Power categories",
      all(x in adv_labels for x in ("Audio", "Lighting Editor…", "Power"))
      and adv_labels.index("Audio") < adv_labels.index("Lighting Editor…") < adv_labels.index("Power"))
audio = by_label(adv.children, "Audio")[0].submenu
power = by_label(adv.children, "Power")[0].submenu
check("Audio: ANC cycle + Sidetone radio; Power: auto power off options",
      any("Cycle ANC" in w.label for w in audio.children)
      and any(w.label == "Sidetone" and w.submenu is not None for w in audio.children)
      and sum(1 for w in power.children if w.label.startswith("Auto power off:")) == len(m.AUTO_POWER_OFF_OPTIONS))
check("Lighting Editor menu item wired to open the editor window",
      by_label(adv.children, "Lighting Editor…")[0].handlers.get("activate") is not None)

# --- Lighting Editor window (fake GTK) --------------------------------------------------------
class RGBA:
    def __init__(self, r=0.0, g=0.0, b=0.0, a=1.0):
        self.red, self.green, self.blue, self.alpha = r, g, b, a

class GWidget:
    def __init__(self, *a, **kw):
        self.kw = kw
        self.label = kw.get("label", "")
        self.markup = None
        self.tooltip = None
        self.children = []
        self.handlers = {}
        self.sensitive = True
        self.active = False
        self.rgba = None
        self.submenu = None
        self.image = None
        self.presented = False
        self.destroyed = False
        self.value = 0.0
        self.icon = None
        self.icon_name = None
        self.icon_file = None
        self._group_leader = None
        self._group_members = []
    def add(self, w): self.children.append(w)
    def append(self, w): self.children.append(w)
    def attach(self, w, *a): self.children.append(w)
    def pack_start(self, w, *a): self.children.append(w)
    def pack_end(self, w, *a): self.children.append(w)
    def set_label(self, s): self.label = s
    def set_markup(self, s): self.markup = s
    def set_xalign(self, x): pass
    def set_halign(self, x): pass
    def set_tooltip_text(self, t): self.tooltip = t
    def set_sensitive(self, v): self.sensitive = v
    def set_submenu(self, m): self.submenu = m
    def set_image(self, img): self.image = img
    def set_always_show_image(self, v): pass
    def connect(self, sig, fn): self.handlers[sig] = fn
    def join_group(self, leader):
        self._group_leader = leader
        if self not in leader._group_members:
            leader._group_members.append(self)
    def set_active(self, v):
        if v and self._group_leader is not None:
            leader = self._group_leader
            for sib in [leader] + leader._group_members:
                if sib is not self:
                    sib.active = False
        changed = self.active != v
        self.active = v
        if changed:
            fn = self.handlers.get("toggled")
            if fn is not None:
                fn(self)
    def get_active(self): return self.active
    def set_rgba(self, rgba): self.rgba = rgba
    def get_rgba(self): return self.rgba
    def set_use_alpha(self, v): pass
    def set_draw_value(self, v): pass
    def set_digits(self, d): pass
    def add_mark(self, value, pos, text=None): pass
    def set_value(self, v): self.value = v
    def get_value(self): return self.value
    def queue_draw(self): pass
    def set_size_request(self, w, h): pass
    def set_default_size(self, w, h): pass
    def set_icon(self, pixbuf): self.icon = pixbuf
    def set_icon_name(self, name): self.icon_name = name
    def set_icon_from_file(self, p): self.icon_file = p
    def set_border_width(self, v): pass
    def set_spacing(self, v): pass
    def set_row_spacing(self, v): pass
    def set_column_spacing(self, v): pass
    def show_all(self): pass
    def present(self): self.presented = True
    def destroy(self): self.destroyed = True
    def get_allocated_width(self): return 150
    def get_allocated_height(self): return 150

class GScale(GWidget):
    @classmethod
    def new_with_range(cls, orientation, lo, hi, step):
        s = cls()
        s.range = (lo, hi, step)
        return s
    def set_value(self, v):
        changed = self.value != v
        self.value = v
        if changed:
            fn = self.handlers.get("value-changed")
            if fn is not None:
                fn(self)
    def get_value(self): return self.value

class GDialog(GWidget):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.buttons = []
        self.content = GWidget()
    def add_button(self, label, resp): self.buttons.append((label, resp))
    def get_content_area(self): return self.content

class GChooser(GDialog):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.result = -99
        self.rgba = RGBA(0, 0, 0, 1)
    def run(self): return self.result
    def get_rgba(self): return self.rgba

class FakeGLib:
    def __init__(self):
        self._next = 1
        self.pending = {}
    def timeout_add(self, ms, fn):
        i = self._next
        self._next += 1
        self.pending[i] = (ms, fn)
        return i
    def source_remove(self, i):
        self.pending.pop(i, None)

def flush_editor(app):
    for _, (_, fn) in list(app.GLib.pending.items()):
        fn()
    app.GLib.pending.clear()

def fake_editor_app():
    chooser_cfg = {"result": -99, "rgba": RGBA(0, 0, 0, 1)}
    choosers = []
    def make_chooser(*a, **kw):
        c = GChooser(*a, **kw)
        c.result = chooser_cfg["result"]
        c.rgba = chooser_cfg["rgba"]
        choosers.append(c)
        return c
    rtype = types.SimpleNamespace(OK=-5, CLOSE=-6, CANCEL=-6)
    default_icons = []
    default_icon_names = []
    Gtk = types.SimpleNamespace(
        Dialog=GDialog, Box=GWidget, Grid=GWidget, Label=GWidget, Button=GWidget,
        Separator=GWidget, ColorButton=GWidget, RadioButton=GWidget,
        CheckButton=GWidget, Scale=GScale,
        DrawingArea=GWidget, ColorChooserDialog=make_chooser, ResponseType=rtype,
        Orientation=types.SimpleNamespace(HORIZONTAL=0, VERTICAL=1),
        Align=types.SimpleNamespace(START=1, CENTER=2, END=3),
        PositionType=types.SimpleNamespace(BOTTOM=2, TOP=1),
        Window=types.SimpleNamespace(
            set_default_icon=lambda pb: default_icons.append(pb),
            set_default_icon_name=lambda n: default_icon_names.append(n),
        ),
    )
    factory = {el: [tuple(m.LIGHT_FACTORY_FRAMES[el][i % m.LIGHT_SEGMENTS])
                    for i in range(m.LIGHT_SEGMENTS)] for el in m.LIGHT_ELEMENTS}
    applied = []
    renders = []
    app = types.SimpleNamespace(
        Gtk=Gtk, Gdk=types.SimpleNamespace(RGBA=RGBA), GLib=FakeGLib(),
        _model_name="JBL Quantum810 Wireless",
        _lighting_table={el: list(factory[el]) for el in m.LIGHT_ELEMENTS},
        _lighting_tempo=m.LIGHT_TEMPO, _lighting_mode=None,
        _lighting_editor=None, _chooser_cfg=chooser_cfg, _choosers=choosers,
        _applied=applied, _factory=factory,
        lights_off_threshold=m.LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT,
        _lights_off_threshold_last=m.LIGHTS_OFF_BATTERY_THRESHOLD_DEFAULT,
        _renders=renders, _render=lambda: renders.append(1),
        _serial=None,
        _default_icons=default_icons, _default_icon_names=default_icon_names,
        call_lights=False, call_lights_only=False, call_color=m.CALL_LIGHT_COLOR,
        call_apps=m.DEFAULT_CALL_APP_PATTERNS, call_any_mic=False, call_hangover=0.0,
        call_lights_keep_off=False, call_lights_min_battery=0, call_monitor=None,
        _call_active=False, _call_app=None, _call_restore=None, _call_suspended=False,
        _call_suppressed=False, _call_leave_source=0, _call_only_idle_off_done=True,
        _reapply_call_lights_after_refresh=False,
        _lighting_busy=False, _lighting_abort=False, _lighting_pending=None,
        _lights_on=True,
        hidraw_reader=None, last_sample=None, notifier=mock.MagicMock(),
        _started_monitors=[],
    )
    def fake_set_lighting(table):
        app._lighting_table = table
        applied.append({el: list(cols) for el, cols in table.items()})
    app._set_lighting = fake_set_lighting
    app._start_call_monitor = lambda: app._started_monitors.append(1)
    for name in (
        "_open_lighting_editor", "_build_lighting_editor", "_lighting_editor_section_label",
        "_lighting_editor_add_presets", "_lighting_editor_add_colors",
        "_lighting_editor_add_effect", "_lighting_editor_load_state",
        "_lighting_editor_fill_color", "_lighting_editor_apply_preset",
        "_lighting_editor_pick_element_color", "_lighting_editor_pick_both_color",
        "_lighting_editor_choose_color", "_lighting_editor_reset_factory",
        "_on_lighting_editor_response", "_on_lighting_editor_delete",
        "_close_lighting_editor", "_lighting_editor_request_preview_redraw",
        "_lighting_editor_draw_preview", "_lighting_editor_schedule_apply",
        "_lighting_editor_flush", "_lighting_editor_mode_toggled",
        "_lighting_editor_speed_toggled", "_lighting_editor_color_changed",
        "_lighting_editor_update_speed_sensitive", "_lighting_editor_selected_mode",
        "_lighting_editor_selected_tempo", "_lighting_editor_read_table",
        "_apply_lighting_editor_state", "_factory_lighting_table",
        "_lighting_editor_add_auto_lights", "_lighting_editor_load_auto_lights_state",
        "_lighting_editor_update_auto_lights_widgets", "_lighting_editor_auto_lights_toggled",
        "_lighting_editor_auto_lights_value_changed", "_render_after_auto_lights_change",
        "_set_window_icon", "_lighting_editor_add_footer", "_lighting_editor_update_serial",
        "_lighting_editor_add_call_lights", "_lighting_editor_load_call_lights_state",
        "_lighting_editor_update_call_lights_widgets", "_lighting_editor_call_lights_toggled",
        "_lighting_editor_call_lights_only_toggled", "_lighting_editor_call_lights_color_set",
        "_set_call_lights_enabled", "_render_safely", "_leave_call_mode",
        "_cancel_call_leave", "_call_leave_timeout", "_reapply_call_lights",
    ):
        setattr(app, name, getattr(App, name).__get__(app))
    app._auto_lights_off_snap = App._auto_lights_off_snap
    return app

def rgba_ints(rgba):
    return (int(round(rgba.red * 255)), int(round(rgba.green * 255)), int(round(rgba.blue * 255)))

app = fake_editor_app()
app._open_lighting_editor()
ed = app._lighting_editor
check("Lighting Editor opens as one window with all sections",
      ed is not None
      and len(ed["color_buttons"]) == len(m.LIGHT_ELEMENTS) * m.LIGHT_SEGMENTS
      and len(ed["mode_radios"]) == 1 + len(m.LIGHT_MODE_NAMES)
      and len(ed["speed_radios"]) == len(m.LIGHT_SPEEDS)
      and len(ed["preset_buttons"]) == len(m.LIGHT_PRESETS))
check("Lighting Editor has Reset to factory + Close buttons",
      [b[0] for b in ed["dialog"].buttons] == ["Reset to factory", "Close"])
check("Lighting Editor load guard: opening never writes to the headset",
      app._applied == [] and ed["loading"] is False)
check("Lighting Editor populated from current table/mode/speed",
      all(rgba_ints(ed["color_buttons"][(el, i)].get_rgba()) == app._factory[el][i]
          for el in m.LIGHT_ELEMENTS for i in range(m.LIGHT_SEGMENTS))
      and ed["mode_radios"][None].get_active() is True
      and ed["speed_radios"][m.LIGHT_TEMPO].get_active() is True)

red_btn = ed["preset_buttons"][0]
red_btn.handlers["clicked"](red_btn)
check("Lighting Editor preset fills both elements and debounces the apply",
      len(app._applied) == 0 and len(app.GLib.pending) == 1
      and all(rgba_ints(ed["color_buttons"][(el, i)].get_rgba()) == (255, 0, 0)
              for el in m.LIGHT_ELEMENTS for i in range(m.LIGHT_SEGMENTS)))
flush_editor(app)
check("Lighting Editor debounced apply writes the 2x5 red table",
      len(app._applied) == 1
      and app._applied[-1] == {0: [(255, 0, 0)] * 5, 1: [(255, 0, 0)] * 5})

ed["mode_radios"][m.LIGHT_MODE_SOLID].set_active(True)
check("Lighting Editor: Solid disables the Speed radios",
      all(rb.sensitive is False for rb in ed["speed_radios"].values()))
ed["mode_radios"][None].set_active(True)  # back to Default
ed["speed_radios"][0x4B].set_active(True)  # 1x
flush_editor(app)
check("Lighting Editor: mode Default + speed 1x applied",
      app._lighting_tempo == 0x4B and app._lighting_mode is None
      and all(rb.sensitive is True for rb in ed["speed_radios"].values()))
ed["mode_radios"][0x02].set_active(True)  # Wave
flush_editor(app)
check("Lighting Editor: Wave mode applied", app._lighting_mode == 0x02)

app._chooser_cfg.update(result=app.Gtk.ResponseType.OK, rgba=RGBA(0.0, 0.0, 1.0, 1.0))
app._lighting_editor_pick_element_color(0)
flush_editor(app)
check("Lighting Editor: All segments… sets only the chosen element",
      app._applied[-1][0] == [(0, 0, 255)] * 5
      and app._applied[-1][1] == [(255, 0, 0)] * 5)

app._chooser_cfg.update(result=app.Gtk.ResponseType.OK, rgba=RGBA(0.0, 1.0, 0.0, 1.0))
app._lighting_editor_pick_both_color()
flush_editor(app)
check("Lighting Editor: Custom color… fills logo and ring",
      app._applied[-1] == {0: [(0, 255, 0)] * 5, 1: [(0, 255, 0)] * 5})

seg_btn = ed["color_buttons"][(1, 2)]
seg_btn.set_rgba(RGBA(1.0, 0.0, 0.0, 1.0))
seg_btn.handlers["color-set"](seg_btn)
flush_editor(app)
check("Lighting Editor: segment swatch change applies only that segment",
      app._applied[-1][1][2] == (255, 0, 0) and app._applied[-1][0] == [(0, 255, 0)] * 5
      and app._applied[-1][1][0] == (0, 255, 0))

ed["dialog"].handlers["response"](ed["dialog"], 1)  # Reset to factory
check("Lighting Editor: Reset to factory restores teal table + 0.5x + Default",
      app._applied[-1] == app._factory and app._lighting_tempo == m.LIGHT_TEMPO
      and app._lighting_mode is None
      and ed["mode_radios"][None].get_active() is True
      and ed["speed_radios"][m.LIGHT_TEMPO].get_active() is True)

app._open_lighting_editor()
check("Lighting Editor: re-open presents the existing window (single instance)",
      app._lighting_editor is ed and ed["dialog"].presented is True)

before = len(app._applied)
w_btn = ed["color_buttons"][(0, 0)]
w_btn.set_rgba(RGBA(1.0, 1.0, 1.0, 1.0))
w_btn.handlers["color-set"](w_btn)
ed["dialog"].handlers["response"](ed["dialog"], app.Gtk.ResponseType.CLOSE)
check("Lighting Editor: closing flushes a pending change and clears state",
      len(app._applied) == before + 1 and app._applied[-1][0][0] == (255, 255, 255)
      and app._lighting_editor is None and ed["dialog"].destroyed is True)

class FakeCr:
    def __init__(self): self.calls = []
    def __getattr__(self, name):
        def fn(*a, **kw): self.calls.append(name)
        return fn

app._open_lighting_editor()
cr = FakeCr()
widget = types.SimpleNamespace(get_allocated_width=lambda: 150, get_allocated_height=lambda: 150)
App._lighting_editor_draw_preview(app, widget, cr)
check("Lighting Editor preview draws ring arcs + logo wedges",
      cr.calls.count("arc") == 2 * m.LIGHT_SEGMENTS
      and "stroke" in cr.calls and "fill" in cr.calls)
app._close_lighting_editor()

# --- Lighting Editor: auto lights-off toggle + threshold slider ------------------------------
app2 = fake_editor_app()
app2._open_lighting_editor()
ed2 = app2._lighting_editor
check("Lighting Editor: auto lights-off section reflects the current threshold",
      ed2["auto_lights_check"].get_active() is True
      and ed2["auto_lights_scale"].get_value() == 15
      and ed2["auto_lights_scale"].sensitive is True
      and ed2["auto_lights_value"].label == "15%")
check("Lighting Editor: opening the window does not call _render/_set_lighting",
      app2._renders == [] and app2._applied == [])

ed2["auto_lights_check"].set_active(False)
check("Lighting Editor: unchecking disables auto lights off (threshold 0, slider greyed)",
      app2.lights_off_threshold == 0 and ed2["auto_lights_scale"].sensitive is False
      and app2._lights_off_threshold_last == 15 and len(app2._renders) >= 1)

ed2["auto_lights_check"].set_active(True)
check("Lighting Editor: re-checking restores the remembered threshold",
      app2.lights_off_threshold == 15 and ed2["auto_lights_scale"].sensitive is True)

ed2["auto_lights_scale"].set_value(18)
check("Lighting Editor: threshold slider snaps to 5% steps (18 -> 20)",
      app2.lights_off_threshold == 20 and ed2["auto_lights_scale"].get_value() == 20
      and ed2["auto_lights_value"].label == "20%")

ed2["auto_lights_scale"].set_value(12.4)
check("Lighting Editor: threshold slider snaps low values (12.4 -> 10)",
      app2.lights_off_threshold == 10 and ed2["auto_lights_scale"].get_value() == 10
      and ed2["auto_lights_value"].label == "10%")

ed2["auto_lights_scale"].set_value(2.0)
check("Lighting Editor: threshold slider clamps to the 5% minimum",
      app2.lights_off_threshold == 5 and ed2["auto_lights_scale"].get_value() == 5)
ed2["auto_lights_scale"].set_value(40.0)
check("Lighting Editor: threshold slider clamps to the 25% maximum",
      app2.lights_off_threshold == 25 and ed2["auto_lights_scale"].get_value() == 25)

ed2["auto_lights_check"].set_active(False)
ed2["auto_lights_scale"].set_value(15)
check("Lighting Editor: slider change while disabled keeps threshold 0 (remembers value)",
      app2.lights_off_threshold == 0 and app2._lights_off_threshold_last == 15)
ed2["auto_lights_check"].set_active(True)
check("Lighting Editor: re-enabling uses the slider's remembered value",
      app2.lights_off_threshold == 15)

ed2["auto_lights_scale"].set_value(20)
app2._lighting_editor_reset_factory()
check("Lighting Editor: Reset to factory leaves auto lights-off untouched",
      app2.lights_off_threshold == 20 and ed2["auto_lights_check"].get_active() is True)
app2._close_lighting_editor()

app3 = fake_editor_app()
app3.lights_off_threshold = 0
app3._lights_off_threshold_last = 15
app3._open_lighting_editor()
ed3 = app3._lighting_editor
check("Lighting Editor: disabled feature opens unchecked with remembered slider value",
      ed3["auto_lights_check"].get_active() is False
      and ed3["auto_lights_scale"].get_value() == 15
      and ed3["auto_lights_scale"].sensitive is False
      and ed3["auto_lights_value"].label == "15%")
app3._close_lighting_editor()

app4 = fake_editor_app()
app4.lights_off_threshold = 40
app4._lights_off_threshold_last = 40
app4._open_lighting_editor()
ed4 = app4._lighting_editor
check("Lighting Editor: CLI threshold above 25% shows clamped slider value",
      ed4["auto_lights_check"].get_active() is True
      and ed4["auto_lights_scale"].get_value() == 25
      and app4.lights_off_threshold == 40)
app4._close_lighting_editor()

# --- Lighting Editor: serial footer + window icon ---------------------------------------------
app5 = fake_editor_app()
app5._open_lighting_editor()
ed5 = app5._lighting_editor
check("Lighting Editor: serial footer starts as '--' until the serial is known",
      ed5["serial_label"].label == "Serial: --")
app5._serial = "MM0169-EM0015659"
app5._lighting_editor_update_serial()
check("Lighting Editor: serial footer updates when the serial arrives",
      ed5["serial_label"].label == "Serial: MM0169-EM0015659")
check("Lighting Editor: window icon uses assets/app-icon.svg + theme-icon fallbacks",
      ed5["dialog"].icon_file == m._asset_path("app-icon.svg")
      and ed5["dialog"].icon_name == "jbl-quantum810-tray"
      and "jbl-quantum810-tray" in app5._default_icon_names)
app5._close_lighting_editor()

app6 = fake_editor_app()
app6._serial = "SN-123"
app6._open_lighting_editor()
check("Lighting Editor: populated with a known serial on open",
      app6._lighting_editor["serial_label"].label == "Serial: SN-123")
app6._close_lighting_editor()

# --- In-call lights: capture-stream parsing + app allowlist ---------------------------------
PACTL_OUTPUT = (
    "Source Output #57\n"
    "\tDriver: PipeWire\n"
    "\tClient: 56\n"
    "\tSource: 42\n"
    "\tCorked: no\n"
    "\tProperties:\n"
    '\t\tapplication.name = "Discord"\n'
    '\t\tapplication.process.binary = "Discord"\n'
    '\t\tmedia.name = "record"\n'
    '\t\tmedia.role = "Phone"\n'
    "\n"
    "Source Output #58\n"
    "\tDriver: PipeWire\n"
    "\tClient: 60\n"
    "\tSource: 42\n"
    "\tCorked: yes\n"
    "\tProperties:\n"
    '\t\tapplication.name = "ZOOM VoiceEngine"\n'
    '\t\tmedia.name = "record"\n'
    "\n"
    "Source Output #59\n"
    "\tDriver: PipeWire\n"
    "\tClient: 61\n"
    "\tSource: 42\n"
    "\tCorked: no\n"
    "\tProperties:\n"
    '\t\tapplication.name = "mpv"\n'
    '\t\tmedia.name = "audio capture"\n'
)
streams = m.parse_pactl_source_outputs(PACTL_OUTPUT)
check("pactl parse: 3 streams with app/role/corked/client fields",
      len(streams) == 3
      and streams[0]["props"]["application.name"] == "Discord"
      and streams[0]["props"]["media.role"] == "Phone"
      and streams[0]["corked"] is False and streams[0]["client"] == "56"
      and streams[1]["corked"] is True
      and streams[2]["props"]["application.name"] == "mpv")
check("pactl parse: empty output yields no streams",
      m.parse_pactl_source_outputs("") == [] and m.parse_pactl_source_outputs(None) == [])
check("call allowlist: Discord capture stream counts as a call",
      m.source_output_is_call(streams[0]) is True and m.call_app_label(streams[0]) == "Discord")
check("call allowlist: corked Zoom stream is ignored",
      m.source_output_is_call(streams[1]) is False)
check("call allowlist: non-call app (mpv) is ignored",
      m.source_output_is_call(streams[2]) is False)
check("--call-any-mic: any non-corked capture stream counts (corked still ignored)",
      m.source_output_is_call(streams[2], any_mic=True) is True
      and m.source_output_is_call(streams[1], any_mic=True) is False)
check("--call-apps: custom allowlist replaces the built-in one",
      m.source_output_is_call(streams[2], patterns=("mpv",)) is True
      and m.source_output_is_call(streams[0], patterns=("mpv",)) is False)
check("call allowlist: non-RUNNING state is ignored",
      m.source_output_is_call({"corked": False, "state": "IDLE",
                               "props": {"application.name": "Discord"}}) is False)
check("call allowlist: default patterns cover Discord/Zoom/Teams/Slack/Signal/Telegram",
      all(p in m.DEFAULT_CALL_APP_PATTERNS
          for p in ("discord", "zoom", "teams", "slack", "signal", "telegram"))
      and "chrome" not in m.DEFAULT_CALL_APP_PATTERNS)
check("parse_call_color: RRGGBB / #RRGGBB / invalid fallback",
      m.parse_call_color("ff8800") == (255, 136, 0)
      and m.parse_call_color("#00ff00") == (0, 255, 0)
      and m.parse_call_color("nope") == m.CALL_LIGHT_COLOR
      and m.parse_call_color(None) == m.CALL_LIGHT_COLOR)
check("bright red in-call table: both elements, 5 segments, Solid mode constant",
      m.build_call_lighting_table() == {0: [(255, 0, 0)] * 5, 1: [(255, 0, 0)] * 5}
      and m.CALL_LIGHT_MODE == m.LIGHT_MODE_SOLID)

# The host locale here is de_DE: pactl translates its field names - the parser
# must cope with that, and pactl itself is pinned to the C locale.
GERMAN_PACTL = (
    "Quellen-Ausgabe #426\n"
    "\tTreiber: PipeWire\n"
    "\tClient: 425\n"
    "\tQuelle: 59\n"
    "\tUnterbrochen: nein\n"
    "\tEigenschaften:\n"
    '\t\tapplication.name = "Zoom"\n'
    '\t\tmedia.name = "record"\n'
    "\n"
    "Quellen-Ausgabe #427\n"
    "\tClient: 428\n"
    "\tQuelle: 59\n"
    "\tUnterbrochen: ja\n"
    "\tEigenschaften:\n"
    '\t\tapplication.name = "Discord"\n'
)
gstreams = m.parse_pactl_source_outputs(GERMAN_PACTL)
check("pactl parse: translated (German) output parses too",
      len(gstreams) == 2
      and gstreams[0]["props"]["application.name"] == "Zoom"
      and gstreams[0]["corked"] is False and gstreams[0]["client"] == "425"
      and gstreams[0]["source"] == "59"
      and gstreams[1]["corked"] is True
      and m.source_output_is_call(gstreams[0]) is True
      and m.source_output_is_call(gstreams[1]) is False)
check("pactl_env pins the C locale (no translated field names)",
      m.pactl_env().get("LC_ALL") == "C" and m.pactl_env().get("LANGUAGE") == "C")
check("pipewire-pulse: pulse.corked property is honoured as corked",
      m.source_output_is_call({"corked": False, "state": None,
                               "props": {"application.name": "Discord",
                                         "pulse.corked": "true"}}) is False
      and m.source_output_is_call({"corked": False, "state": None,
                                   "props": {"application.name": "Discord",
                                             "pulse.corked": "false"}}) is True)

# --- CallMonitor: one on_change per state change, deduped, missing pactl disables -------------
ev = []
mon = m.CallMonitor(lambda active, label: ev.append((active, label)), glib_idle_add=None)
with mock.patch.object(m.subprocess, "run",
                       return_value=types.SimpleNamespace(returncode=0, stdout=PACTL_OUTPUT)):
    mon._evaluate()
    mon._evaluate()
check("CallMonitor: one on_change for the Discord stream, duplicate queries deduped",
      ev == [(True, "Discord")], ev)
only_other = "Source Output #58" + PACTL_OUTPUT.split("Source Output #58")[1]
with mock.patch.object(m.subprocess, "run",
                       return_value=types.SimpleNamespace(returncode=0, stdout=only_other)):
    mon._evaluate()
check("CallMonitor: call end reported once the only call stream is gone",
      ev[-1] == (False, None) and len(ev) == 2, ev)
with mock.patch.object(m.subprocess, "run",
                       return_value=types.SimpleNamespace(returncode=1, stdout="")):
    ev_before = list(ev)
    mon._evaluate()
check("CallMonitor: failed query keeps the last known state", ev == ev_before)
mon2 = m.CallMonitor(lambda a, l: ev.append((a, l)), glib_idle_add=None)
with mock.patch.object(m.shutil, "which", return_value=None), \
     mock.patch.object(m.subprocess, "run", side_effect=FileNotFoundError):
    started = mon2.start()
check("CallMonitor: missing pactl disables the feature cleanly", started is False
      and ev == ev_before)
mon3 = m.CallMonitor(lambda a, l: None, glib_idle_add=lambda fn, *a: None)
check("CallMonitor: pactl present (shutil.which) starts", mon3._pactl_available() is True)

r_fd, w_fd = os.pipe()
pipe_out = os.fdopen(r_fd, "r")

class FakeSubProc:
    def __init__(self, out): self.stdout = out
    def poll(self): return None
    def terminate(self): pass

mon4 = m.CallMonitor(lambda a, l: None, glib_idle_add=None)
evaluated = []
mon4._query_streams = lambda: (evaluated.append(1),
                                m.parse_pactl_source_outputs(PACTL_OUTPUT))[1]
res = {}

def _watch_worker():
    res["saw"] = mon4._watch_subscription(FakeSubProc(pipe_out))

th = threading.Thread(target=_watch_worker, daemon=True)
th.start()
time.sleep(0.1)
os.write(w_fd, b"Event 'new' on source-output #57\n")
time.sleep(m.CALL_CAPTURE_QUERY_DEBOUNCE + 0.4)
os.close(w_fd)
th.join(2.0)
check("CallMonitor: source-output event -> one debounced query, EOF ends the watch",
      len(evaluated) == 1 and res.get("saw") is True and not th.is_alive(),
      "evals=%d saw=%s" % (len(evaluated), res.get("saw")))

# --- In-call lights: call-mode state machine (fake app, no hardware) -------------------------
class CallGLib:
    def __init__(self): self._next = 1; self.pending = {}
    def timeout_add(self, ms, fn):
        i = self._next; self._next += 1; self.pending[i] = (ms, fn); return i
    def source_remove(self, i): self.pending.pop(i, None)
    def idle_add(self, *a, **k): return 0

RED_TABLE = {0: [(255, 0, 0)] * 5, 1: [(255, 0, 0)] * 5}

def call_app_stub(**kw):
    applied, written = [], []
    rd = mock.MagicMock()
    rd.read_feature.return_value = bytes([0x4A, 0])
    factory = {el: [tuple(m.LIGHT_FACTORY_FRAMES[el][i % m.LIGHT_SEGMENTS])
                    for i in range(m.LIGHT_SEGMENTS)] for el in m.LIGHT_ELEMENTS}
    attrs = dict(
        call_lights=True, call_color=m.CALL_LIGHT_COLOR, call_apps=m.DEFAULT_CALL_APP_PATTERNS,
        call_any_mic=False, call_hangover=5.0, call_lights_only=False,
        call_lights_keep_off=False, call_lights_min_battery=0,
        _call_active=False, _call_app=None, _call_restore=None, _call_suspended=False,
        _call_suppressed=False, _call_leave_source=0, _call_only_idle_off_done=False,
        _reapply_call_lights_after_refresh=False,
        _lighting_busy=False, _lighting_abort=False, _lighting_pending=None,
        _lighting_table={el: list(factory[el]) for el in m.LIGHT_ELEMENTS},
        _lighting_tempo=m.LIGHT_TEMPO, _lighting_mode=None, _lights_on=True,
        lights_off_threshold=15, _lights_off_fired=False,
        hidraw_reader=rd, last_sample=types.SimpleNamespace(percent=80),
        _model_name="JBL Quantum810 Wireless", notifier=mock.MagicMock(),
        GLib=CallGLib(), _applied=applied, _written=written, _factory=factory,
    )
    attrs.update(kw)
    app = types.SimpleNamespace(**attrs)

    def fake_set_lighting(table, end_lights_off=False):
        norm = {el: [tuple(c) for c in cols] for el, cols in table.items()}
        app._lighting_table = norm
        applied.append({"table": norm, "end_off": bool(end_lights_off),
                        "tempo": app._lighting_tempo, "mode": app._lighting_mode})

    def fake_write_lights(on, reason=""):
        app._lights_on = on
        written.append((on, reason))
        return True

    app._set_lighting = fake_set_lighting
    app._write_lights_state = fake_write_lights
    app._render = lambda: None
    for name in ("_enter_call_mode", "_leave_call_mode", "_on_call_state",
                 "_schedule_call_leave", "_cancel_call_leave", "_call_leave_timeout",
                 "_call_lights_label", "_toggle_lights", "_maybe_auto_lights_off",
                 "_reapply_call_lights"):
        setattr(app, name, getattr(App, name).__get__(app))
    return app

def flush_call_leave(app):
    for _, (_, fn) in list(app.GLib.pending.items()):
        fn()
    app.GLib.pending.clear()

app = call_app_stub()
App._on_call_state(app, True, "Discord")
check("call start: snapshot taken + bright red Solid table written",
      app._call_active is True and app._call_app == "Discord" and len(app._applied) == 1
      and app._applied[0]["table"] == RED_TABLE
      and app._applied[0]["mode"] == m.LIGHT_MODE_SOLID
      and app._applied[0]["tempo"] == m.LIGHT_TEMPO
      and app._applied[0]["end_off"] is False
      and app._call_restore["table"] == app._factory
      and app._call_restore["tempo"] == m.LIGHT_TEMPO
      and app._call_restore["mode"] is None
      and app._call_restore["lights_on"] is True)
App._on_call_state(app, False, None)
check("call end: restore waits for the hangover (no write yet)",
      app._call_active is True and len(app._applied) == 1
      and app._call_leave_source in app.GLib.pending)
App._on_call_state(app, True, "Discord")  # stream came back inside the hangover
check("hangover cancelled when the call stream returns",
      app._call_leave_source == 0 and app.GLib.pending == {}
      and len(app._applied) == 1 and app._call_restore is not None)
App._on_call_state(app, False, None)
flush_call_leave(app)
check("call end: snapshot table/tempo/mode restored, lights stay on",
      app._call_active is False and app._call_app is None and app._call_restore is None
      and len(app._applied) == 2 and app._applied[-1]["table"] == app._factory
      and app._applied[-1]["tempo"] == m.LIGHT_TEMPO and app._applied[-1]["mode"] is None
      and app._applied[-1]["end_off"] is False)

app = call_app_stub(_lights_on=False, call_hangover=0.0)
App._on_call_state(app, True, "ZOOM VoiceEngine")
check("call start turns the lights on red even when they were off",
      app._applied[-1]["table"] == RED_TABLE
      and app._call_restore["lights_on"] is False)
App._on_call_state(app, False, None)  # hangover 0 -> restores immediately
check("call end restores the table and ends dark (end_lights_off)",
      app._call_active is False and app._applied[-1]["table"] == app._factory
      and app._applied[-1]["end_off"] is True)

app = call_app_stub(_lights_on=False, call_lights_keep_off=True, call_hangover=0.0)
App._on_call_state(app, True, "Discord")
check("--call-lights-keep-off: an off headset stays dark",
      app._applied == [] and app._call_suppressed is True)
App._on_call_state(app, False, None)
check("--call-lights-keep-off: call end has nothing to restore",
      app._applied == [] and app._call_active is False)

app = call_app_stub(last_sample=types.SimpleNamespace(percent=10),
                    call_lights_min_battery=20)
App._on_call_state(app, True, "Discord")
check("--call-lights-min-battery gates the in-call color",
      app._applied == [] and app._call_suppressed is True)
app = call_app_stub(last_sample=types.SimpleNamespace(percent=50),
                    call_lights_min_battery=20)
App._on_call_state(app, True, "Discord")
check("--call-lights-min-battery allows the color above the gate", len(app._applied) == 1)

app = call_app_stub()
App._on_call_state(app, True, "Discord")
fired = App._maybe_auto_lights_off(app, 10)
check("auto lights-off wins over the in-call color (yields, snapshot ends dark)",
      fired is True and app._call_suspended is True
      and app._call_restore["lights_on"] is False and app._lights_on is False)
app.call_hangover = 0.0
App._on_call_state(app, False, None)
check("after the yielded call the old table returns and the lights end off",
      app._applied[-1]["table"] == app._factory and app._applied[-1]["end_off"] is True)

app = call_app_stub()
App._on_call_state(app, True, "Discord")
App._toggle_lights(app)
check("manual lights-off during a call yields the in-call color",
      app._lights_on is False and app._call_suspended is True
      and app._written[-1][0] is False)
App._toggle_lights(app)
check("manual lights-on during a call brings the in-call color back",
      app._lights_on is True and app._call_suspended is False)
App._toggle_lights(app)
app.call_hangover = 0.0
App._on_call_state(app, False, None)
check("restore after a manual lights-off during the call ends dark",
      app._applied[-1]["table"] == app._factory and app._applied[-1]["end_off"] is True)

app = call_app_stub(call_lights_only=True, call_hangover=0.0)
App._on_call_state(app, True, "Discord")
check("--call-lights-only: red on during the call",
      len(app._applied) == 1 and app._applied[0]["table"] == RED_TABLE)
App._on_call_state(app, False, None)
check("--call-lights-only: restore ends dark",
      app._applied[-1]["table"] == app._factory and app._applied[-1]["end_off"] is True)

app = call_app_stub()
App._on_call_state(app, True, "Discord")
App._reapply_call_lights(app)
check("re-apply after a headset power cycle rewrites the in-call table",
      len(app._applied) == 2 and app._applied[-1]["table"] == RED_TABLE
      and app._applied[-1]["tempo"] == m.LIGHT_TEMPO
      and app._applied[-1]["mode"] == m.LIGHT_MODE_SOLID)
app._call_suppressed = True
App._reapply_call_lights(app)
check("re-apply is skipped when the call color was suppressed", len(app._applied) == 2)

app = call_app_stub()
check("call lights label: idle", App._call_lights_label(app) == "enabled (idle)")
app.call_lights_only = True
check("call lights label: only in calls", App._call_lights_label(app) == "only in calls (idle)")
app._call_active = True
app._call_app = "Discord"
check("call lights label: red during a call", App._call_lights_label(app) == "red (Discord)")
app._call_suppressed = True
check("call lights label: suppressed during a call",
      App._call_lights_label(app) == "suppressed (Discord)")

ed_app = fake_editor_app()
ed_app.call_lights = True
ed_app._call_active = True
ed_app._call_app = "Discord"
ed_app._call_suppressed = False
ed_app._lighting_table = RED_TABLE          # live state during the call
ed_app._lighting_mode = m.LIGHT_MODE_SOLID
ed_app._call_restore = {"table": {el: list(ed_app._factory[el]) for el in m.LIGHT_ELEMENTS},
                        "tempo": m.LIGHT_TEMPO, "mode": None, "lights_on": True}
ed_app._open_lighting_editor()
ed_c = ed_app._lighting_editor
check("Lighting Editor opens during a call seeded from the restore target (not red)",
      all(rgba_ints(ed_c["color_buttons"][(el, i)].get_rgba()) == ed_app._factory[el][i]
          for el in m.LIGHT_ELEMENTS for i in range(m.LIGHT_SEGMENTS))
      and ed_c["mode_radios"][None].get_active() is True)
blue_btn = ed_c["preset_buttons"][2]  # LIGHT_PRESETS: Red, Green, Blue, White, Teal
blue_btn.handlers["clicked"](blue_btn)
flush_editor(ed_app)
check("Lighting Editor edit during a call only updates the restore target (red stays)",
      ed_app._applied == []
      and ed_app._call_restore["table"] == {0: [(0, 0, 255)] * 5, 1: [(0, 0, 255)] * 5})
ed_app._call_active = False
ed_c["preset_buttons"][1].handlers["clicked"](ed_c["preset_buttons"][1])  # Green, idle again
flush_editor(ed_app)
check("Lighting Editor edit after the call applies normally again",
      len(ed_app._applied) == 1
      and ed_app._applied[-1] == {0: [(0, 255, 0)] * 5, 1: [(0, 255, 0)] * 5})
ed_app._close_lighting_editor()

tick2 = mock.MagicMock()
reader.read_state.return_value = None
tick2.hidraw_reader = reader
tick2._lighting_busy = False
tick2._refresh_at = 0.0
tick2._last_state_poll = time.monotonic()
tick2._last_mic_poll = time.monotonic()
tick2._serial_tried = True
tick2._is_muted = False
tick2.pyusb_reader = None
tick2.last_sample = types.SimpleNamespace(percent=80)
tick2._last_label = "x"
tick2._apply_status.return_value = False
tick2._read_all_once.return_value = (None, None, None)
tick2._maybe_auto_lights_off.return_value = False
tick2.call_lights = True
tick2.call_lights_only = True
tick2._call_only_idle_off_done = False
tick2._call_active = False
tick2._lights_on = True
tick2._reapply_call_lights_after_refresh = False
tick2._render = lambda: None
writes = []

def _write_lights(on, reason=""):
    writes.append((on, reason))
    tick2._lights_on = on
    return True

tick2._write_lights_state = _write_lights
App._tick(tick2)
check("--call-lights-only: one-shot idle lights-off once the reader works",
      writes == [(False, "call lights only")] and tick2._lights_on is False
      and tick2._call_only_idle_off_done is True)
App._tick(tick2)
check("--call-lights-only: idle lights-off is one-shot (a manual lights-on is not fought)",
      len(writes) == 1)
tick2._call_only_idle_off_done = False
tick2._lights_on = True
tick2._call_active = True
App._tick(tick2)
check("--call-lights-only: a call in progress keeps the lights on",
      writes == [(False, "call lights only")])

app_menu = fake_menu_app(False)
app_menu.call_lights = True
quick_menu = app_menu._build_menu()
adv_menu = by_label(quick_menu.children, "Advanced")[0].submenu
check("advanced submenu: Call lights status row only with --call-lights",
      "Call lights: --" in [w.label for w in adv_menu.children])
app_menu = fake_menu_app(False)
quick_menu = app_menu._build_menu()
adv_menu = by_label(quick_menu.children, "Advanced")[0].submenu
check("advanced submenu: no Call lights row without --call-lights",
      "Call lights: --" not in [w.label for w in adv_menu.children])

# --- Lighting Editor: in-call lights section (toggle, color, only-in-calls) ------------------
app_cl = fake_editor_app()
app_cl.call_lights = True
app_cl.call_lights_only = True
app_cl.call_color = (0, 255, 0)
app_cl._call_only_idle_off_done = True
app_cl._open_lighting_editor()
ed_cl = app_cl._lighting_editor
check("Lighting Editor: in-call lights section reflects the current state",
      ed_cl["call_lights_check"].get_active() is True
      and ed_cl["call_lights_only_check"].get_active() is True
      and rgba_ints(ed_cl["call_lights_color"].get_rgba()) == (0, 255, 0)
      and ed_cl["call_lights_color"].sensitive is True
      and ed_cl["call_lights_only_check"].sensitive is True
      and app_cl._started_monitors == [])
app_cl._close_lighting_editor()

app_cl2 = fake_editor_app()
app_cl2.call_lights = False
app_cl2._open_lighting_editor()
ed_cl2 = app_cl2._lighting_editor
check("Lighting Editor: in-call lights disabled opens unchecked with greyed widgets",
      ed_cl2["call_lights_check"].get_active() is False
      and ed_cl2["call_lights_color"].sensitive is False
      and ed_cl2["call_lights_only_check"].sensitive is False)
ed_cl2["call_lights_check"].set_active(True)
check("Lighting Editor: enabling call lights starts the capture-stream watch",
      app_cl2.call_lights is True and app_cl2._started_monitors == [1]
      and ed_cl2["call_lights_color"].sensitive is True
      and ed_cl2["call_lights_only_check"].sensitive is True)

class FakeCallMon:
    def __init__(self): self.stopped = 0
    def stop(self): self.stopped += 1

fmon = FakeCallMon()
app_cl2.call_monitor = fmon
app_cl2._call_active = True
app_cl2._call_app = "Discord"
app_cl2._lights_on = True
ed_cl2["call_lights_check"].set_active(False)
check("Lighting Editor: disabling stops the watch and ends an active call",
      app_cl2.call_lights is False and app_cl2.call_monitor is None
      and fmon.stopped == 1 and app_cl2._call_active is False
      and ed_cl2["call_lights_color"].sensitive is False)

ed_cl2["call_lights_check"].set_active(True)
app_cl2._call_only_idle_off_done = True
ed_cl2["call_lights_only_check"].set_active(True)
check("Lighting Editor: only-in-calls toggles the flag and re-arms idle lights-off",
      app_cl2.call_lights_only is True and app_cl2._call_only_idle_off_done is False)
ed_cl2["call_lights_only_check"].set_active(False)
check("Lighting Editor: only-in-calls can be switched back off",
      app_cl2.call_lights_only is False)
app_cl2._close_lighting_editor()

app_cl3 = fake_editor_app()
app_cl3.call_lights = True
app_cl3._open_lighting_editor()
ed_cl3 = app_cl3._lighting_editor
ed_cl3["call_lights_color"].set_rgba(RGBA(0.0, 0.5, 1.0, 1.0))
ed_cl3["call_lights_color"].handlers["color-set"](ed_cl3["call_lights_color"])
check("Lighting Editor: in-call color set stores the RGB",
      app_cl3.call_color == (0, 128, 255))
app_cl3._call_active = True
app_cl3._call_suppressed = False
app_cl3.hidraw_reader = mock.MagicMock()
ed_cl3["call_lights_color"].set_rgba(RGBA(1.0, 0.0, 0.0, 1.0))
ed_cl3["call_lights_color"].handlers["color-set"](ed_cl3["call_lights_color"])
check("Lighting Editor: in-call color change re-applies during a live call",
      app_cl3._applied[-1] == RED_TABLE)
app_cl3._close_lighting_editor()

# --- CLI: controls + in-call lights are opt-out now -------------------------------------------
import inspect as _inspect
sig = _inspect.signature(m.BatteryTrayApp.__init__)
check("BatteryTrayApp defaults: controls + in-call lights ON",
      sig.parameters["enable_controls"].default is True
      and sig.parameters["call_lights"].default is True)
cli = m.build_arg_parser()
defaults = cli.parse_args([])
check("CLI: no opt-out flags by default (controls + call lights stay on)",
      defaults.no_controls is False and defaults.no_call_lights is False)
optout = cli.parse_args(["--no-controls", "--no-call-lights"])
check("CLI: --no-controls / --no-call-lights opt out",
      optout.no_controls is True and optout.no_call_lights is True)
compat = cli.parse_args(["--enable-controls", "--call-lights"])
check("CLI: --enable-controls / --call-lights still accepted (compat no-ops)",
      compat.enable_controls is True and compat.call_lights is True
      and compat.no_controls is False and compat.no_call_lights is False)

bad = [r for r in results if not r[1]]
print("\n%d checks, %d failed" % (len(results), len(bad)))
sys.exit(1 if bad else 0)
