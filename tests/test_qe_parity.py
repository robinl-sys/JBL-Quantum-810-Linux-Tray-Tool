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

bad = [r for r in results if not r[1]]
print("\n%d checks, %d failed" % (len(results), len(bad)))
sys.exit(1 if bad else 0)
