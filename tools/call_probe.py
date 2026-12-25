#!/usr/bin/env python3
"""
Call-lights probe: which apps are capturing the microphone right now?

Prints the live PulseAudio/PipeWire-pulse capture streams (`pactl list
source-outputs`) with the parsed app name/role and whether the tray's call
lights (--call-lights) would treat the stream as a call. Use it to verify the
real `application.name` values of Discord / Zoom / Teams / Slack on this
machine before trusting the built-in allowlist.

Read-only: talks to the audio server only, never to the headset.

  python3 tools/call_probe.py                               one-shot dump
  python3 tools/call_probe.py --watch                       live, on every source-output event
  python3 tools/call_probe.py --any-mic                     treat any capture stream as a call
  python3 tools/call_probe.py --apps discord,zoom,customapp custom allowlist
  python3 tools/call_probe.py --verbose                     print every stream property

Parsing/allowed-app logic is shared with the tray (imported from
jbl_quantum_810_tray.py), so the probe shows exactly what --call-lights sees.
"""

from __future__ import annotations

import argparse
import os
import select
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from jbl_quantum_810_tray import (  # noqa: E402
    CALL_STREAM_LABEL_PROPS,
    DEFAULT_CALL_APP_PATTERNS,
    call_app_label,
    pactl_env,
    parse_pactl_source_outputs,
    source_output_is_call,
)


def query_streams():
    """One `pactl list source-outputs` query -> parsed streams or None."""
    try:
        out = subprocess.run(["pactl", "list", "source-outputs"],
                             capture_output=True, text=True, timeout=2,
                             env=pactl_env())
    except FileNotFoundError:
        print("pactl not found - install the PulseAudio/PipeWire-pulse CLI "
              "(package: pulseaudio-utils)", file=sys.stderr)
        return None
    except Exception as e:
        print(f"pactl query failed: {e}", file=sys.stderr)
        return None
    if out.returncode != 0:
        print(f"pactl query failed: {out.stderr.strip()}", file=sys.stderr)
        return None
    return parse_pactl_source_outputs(out.stdout)


# Properties worth printing every time (beyond the label ones).
EXTRA_PROPS = ("media.role", "media.category", "media.class", "node.description",
               "client.name", "pulse.corked")


def show(patterns, any_mic, verbose=False) -> None:
    streams = query_streams()
    if streams is None:
        return
    allow = "any app (--call-any-mic)" if any_mic else ", ".join(patterns)
    print(f"capture streams: {len(streams)}  (allowlist: {allow})")
    if not streams:
        print("  (none - start a call in Discord/Zoom/Teams/Slack to see its stream)")
        return
    for s in streams:
        is_call = source_output_is_call(s, patterns, any_mic)
        props = s.get("props") or {}
        print(f"  #{s['index']}  {'CALL ' if is_call else '     '} "
              f"corked={'yes' if s['corked'] else 'no '}"
              f"  state={s['state'] or '-'}  label={call_app_label(s)!r}")
        keys = list(props) if verbose else [k for k in (CALL_STREAM_LABEL_PROPS + EXTRA_PROPS)
                                           if k in props]
        for key in keys:
            mark = "*" if key in CALL_STREAM_LABEL_PROPS else " "
            print(f"      {mark} {key} = {props[key]!r}")


def watch(patterns, any_mic, verbose=False) -> None:
    print("watching source-output events (`pactl subscribe`, Ctrl+C stops)...")
    show(patterns, any_mic, verbose)
    proc = None
    try:
        proc = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                env=pactl_env())
    except Exception as e:
        print(f"pactl subscribe unavailable ({e}); polling every 3 s", file=sys.stderr)
    if proc is None:
        try:
            while True:
                time.sleep(3.0)
                print(f"\n[{time.strftime('%H:%M:%S')}]")
                show(patterns, any_mic, verbose)
        except KeyboardInterrupt:
            return
    try:
        while True:
            ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    print("pactl subscribe ended (audio server restart?)", file=sys.stderr)
                    return
                continue
            line = proc.stdout.readline()
            if not line:
                print("pactl subscribe ended (audio server restart?)", file=sys.stderr)
                return
            if "source-output" in line:
                time.sleep(0.3)  # let the event burst settle
                print(f"\n[{time.strftime('%H:%M:%S')}] {line.strip()}")
                show(patterns, any_mic, verbose)
    except KeyboardInterrupt:
        return
    finally:
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Show microphone capture streams and whether the tray's "
                    "call lights (--call-lights) would count them as a call.")
    parser.add_argument("--watch", action="store_true",
                        help="Keep running and re-print on source-output events.")
    parser.add_argument("--any-mic", action="store_true",
                        help="Treat any non-corked capture stream as a call "
                             "(--call-any-mic).")
    parser.add_argument("--apps", default=None, metavar="PATTERNS",
                        help="Comma-separated app-name substrings (replaces the "
                             "built-in list: %s)."
                             % ", ".join(DEFAULT_CALL_APP_PATTERNS))
    parser.add_argument("--verbose", action="store_true",
                        help="Print every stream property instead of the "
                             "labelling/role ones.")
    args = parser.parse_args()

    patterns = DEFAULT_CALL_APP_PATTERNS
    if args.apps:
        patterns = tuple(p.strip() for p in args.apps.split(",") if p.strip())

    if args.watch:
        watch(patterns, args.any_mic, args.verbose)
    else:
        show(patterns, args.any_mic, args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
