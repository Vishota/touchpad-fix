#!/usr/bin/env python3
"""Replay raw touchpad logs through the anomaly detector and print what it found.

Accepts three formats:
  * binary ring logs of touchpad-guard (files start with TPGUARD1);
  * Windows text logs of the same laptop: raw-input-*.log ("HH:MM:SS.mmm  HID ... HEX") and
    watch-detect-*.log (decoded lines "# HH:MM:SS.fff f1=.. x=.. ..." followed by bare hex lines);
  * a plain list of hex reports, one per line (timing is then taken from the scan-time counter).

Usage: tp_replay.py [--trace N] [--brief] FILE...
"""
import gzip
import os
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tp_common as tp  # noqa: E402

RE_TSV = re.compile(r"^\s*#?\s*(\d\d):(\d\d):(\d\d)\.(\d\d\d)\s+(.*)$")
RE_HEX = re.compile(r"^[0-9A-Fa-f]{28}$")


def _ms(h, m, s, f):
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(f)


def read_windows_text(path):
    """Returns (records, header) with records = (t_ms, raw_bytes)."""
    records = []
    decoded = []
    hexes = []
    with open(path, "r", errors="replace") as f:
        first = True
        for line in f:
            line = line.rstrip("\r\n")
            if first:
                line = line.lstrip("\ufeff")
                first = False
            m = RE_TSV.match(line)
            if m:
                rest = m.group(5)
                if "HID" in rest:
                    parts = rest.split()
                    for p in parts:
                        if RE_HEX.match(p):
                            records.append((_ms(m.group(1), m.group(2), m.group(3), m.group(4)), bytes.fromhex(p)))
                elif re.match(r"f1=", rest):
                    decoded.append((_ms(m.group(1), m.group(2), m.group(3), m.group(4)), rest))
                continue
            s = line.strip().lstrip("#").strip()
            if RE_HEX.match(s):
                hexes.append(bytes.fromhex(s))
    if records:
        return records, "Windows raw-input log"
    if decoded:
        # decoded lines: rebuild the raw report from the fields
        out = []
        for t, rest in decoded:
            kv = dict(p.split("=", 1) for p in rest.split() if "=" in p)
            raw = bytes([0x04, int(kv["f1"], 16), int(kv["x"]) & 0xFF, int(kv["x"]) >> 8,
                         int(kv["y"]) & 0xFF, int(kv["y"]) >> 8,
                         int(kv["scan"], 16) & 0xFF, int(kv["scan"], 16) >> 8,
                         int(kv["f8"], 16), int(kv["f9"], 16), int(kv["a"], 16), 0, 0, 0])
            out.append((t, raw))
        return out, "Windows detector dump (%d decoded reports, %d raw)" % (len(out), len(hexes))
    if hexes:
        out = []
        t = 0.0
        prev_scan = None
        for raw in hexes:
            if raw[0] == 0x04:
                scan = raw[6] | raw[7] << 8
                if prev_scan is not None:
                    t += ((scan - prev_scan) & 0xFFFF) / float(tp.SCAN_STEP) * 7.0
                prev_scan = scan
            out.append((t, raw))
        return out, "plain hex list (%d reports, timing reconstructed from scan time)" % len(hexes)
    return [], None


def read_binary(path):
    out = []
    for rtype, t_us, payload in tp.iter_records(path):
        if rtype == tp.T_HID:
            out.append((t_us / 1000.0, payload))
    return out, "touchpad-guard ring log"


def analyse(records):
    tr = tp.Tracker()
    anoms = []
    for t, raw in records:
        anoms += tr.feed_raw(t, raw)
    anoms += tr.flush(records[-1][0] + 1000 if records else 0)
    return tr, anoms


def fmt_t(ms):
    ms = int(ms)
    return "%02d:%02d:%02d.%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def main(argv):
    trace_n = 0
    brief = False
    files = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--trace":
            i += 1
            trace_n = int(argv[i])
        elif a == "--brief":
            brief = True
        else:
            files.append(a)
        i += 1
    for path in files:
        try:
            with (gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb")) as f:
                head = f.readline()
            if head.startswith(tp.MAGIC):
                records, kind = read_binary(path)
            else:
                records, kind = read_windows_text(path)
        except (OSError, ValueError) as e:
            print("%s: %s" % (path, e))
            continue
        print("=" * 110)
        print("%s  [%s]" % (os.path.basename(path), kind or "no touch reports found"))
        if not records:
            continue
        span = (records[-1][0] - records[0][0]) / 1000.0
        tr, anoms = analyse(records)
        c = tr.counts
        pressed = max(1, c["touches"] + c["false_touches"])
        print("reports=%d over %.1f s | touches=%d lifts=%d hover=%d (at the edge: %d)"
              " | false touches: %d (%.1f%% of pressed) | f9 bit6: %.1f%%  a=0x30: %.1f%%"
              " | max step: %d | odd scan steps: %d | bad len/id: %d/%d"
              % (c["reports"], span, c["touches"], c["lifts"], c["hover"], c["edge_hover"],
                 c["false_touches"], 100.0 * c["false_touches"] / pressed, 100.0 * c["f9bit6"] / pressed,
                 100.0 * c["a30"] / pressed, c["max_step"], c["scan_odd"], c["bad_len"], c["bad_id"]))
        kinds = {}
        for a in anoms:
            kinds[a["kind"]] = kinds.get(a["kind"], 0) + 1
        print("anomalies: %s" % (", ".join("%s=%d" % kv for kv in sorted(kinds.items())) or "none"))
        if brief:
            continue
        shown = 0
        for a in anoms:
            if a["kind"] in ("teleport", "ghost", "badmode", "badid", "badlen") or trace_n:
                print("  %s  %-8s %s" % (fmt_t(a["t"]), a["kind"], a["text"]))
                shown += 1
                if trace_n:
                    tr_trace = a["trace"][-trace_n:]
                    for (tt, r, tag) in tr_trace:
                        print("        %s %s%s" % (fmt_t(tt), r.fmt(), "  <<" + tag if tag else ""))
                    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
