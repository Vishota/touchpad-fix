"""Built-in tests of touchpad-guard. Run with: tp_guard.py selftest [--windows-logs DIR...]

The tests that replay recorded Windows logs look for the files by name in WINDOWS_LOG_DIRS and are
skipped when they are not there. --windows-logs replaces the directories (e.g. a read-only mounted
Windows partition: .../Desktop/Touchpad and .../.zcode/workspace/draft-*).
"""

import errno
import fcntl
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tp_common as tp  # noqa: E402
import tp_filter  # noqa: E402
import tp_guard  # noqa: E402
import tp_mt  # noqa: E402
import tp_replay  # noqa: E402

WIN_TP = "/run/media/mlad/4C78639D78638514/Users/user/Desktop/Touchpad"
WIN_WS = "/run/media/mlad/4C78639D78638514/Users/user/.zcode/workspace/draft-bede4c05-c0e1-4c24-b2db-f6f7e5c63881"
WINDOWS_LOG_DIRS = [WIN_TP, WIN_WS]
WINDOWS_ROLES = {                    # role -> file name
    "healthy": "raw-input-goodstate.log",
    "bad_mode": "raw-input-badstate2.log",                    # "bad mode" flags, single finger
    "first_failure": "watch-detect-20261225-224453.log",       # the same mode, as a bare hex list
    "ghost_episode": "watch-detect-20261226-122234.log",       # a false touch pressed at the right edge
    "hover_only": "watch-detect-20261226-122816.log",          # only the hovering edge spot, no finger
    "healthy_hotkey": "watch-detect-20261226-052735.log",      # hotkey pressed in the healthy state
}
FIXTURES = ("kernel-stream.bin.gz", "kernel-hover.bin.gz")   # recorded Linux streams, see testdata/
def windows_log(role):
    """Path of a recorded Windows log with the given role, or None when it is not available."""
    for d in WINDOWS_LOG_DIRS:
        path = os.path.join(d, WINDOWS_ROLES[role])
        if os.path.exists(path):
            return path
    return None


def all_windows_logs():
    """Every watch-detect-*.log and raw-input-*.log found in WINDOWS_LOG_DIRS, with the role if known."""
    found = []
    for d in WINDOWS_LOG_DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if n.startswith(("watch-detect-", "raw-input-")) and n.endswith(".log"):
                role = [r for r, f in WINDOWS_ROLES.items() if f == n]
                found.append((os.path.join(d, n), role[0] if role else None))
    return found


STEP = 7.0   # ms between frames


def report(cid, x, y, scan, cc, tip=1, valid=1, f9=0x80, a=0x24):
    """A touch report: byte 1 is contact id, "touch valid" (bit 0) and tip switch (bit 1)."""
    return bytes([0x04, (cid << 4) | (1 if valid else 0) | (2 if tip else 0),
                  x & 0xFF, x >> 8, y & 0xFF, y >> 8, scan & 0xFF, (scan >> 8) & 0xFF, cc, f9, a, 0x55, 0, 0])


def run(tracker, reports):
    out = []
    t = 0.0
    for r in reports:
        t += STEP
        out += tracker.feed_raw(t, r)
    out += tracker.flush(t + 1000)
    return out


def read_text(path):
    """The file's text, or "" when there is no such file (a log nothing was ever written to)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def load_fixture(name):
    """(reports, kernel frames) of a recorded stream: reports = [(t_us, Touch)], frames = [[(type, code, value)]]."""
    reports, events = [], []
    for (rtype, t_us, payload) in tp.iter_records(os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", name)):
        if rtype == tp.T_HID:
            reports.append((t_us, tp.decode_touch(payload)))
        elif rtype == tp.T_EVDEV:
            for off in range(0, len(payload), tp.EVDEV_EVENT.size):
                events.append(tp.EVDEV_EVENT.unpack_from(payload, off))
    frames, cur = [], []
    for (type_, code, value) in events:
        if (type_, code) == (4, 5):            # MSC_TIMESTAMP: the kernel's own clock
            continue
        if (type_, code) == (0, 0):
            frames.append(cur)
            cur = []
        else:
            cur.append((type_, code, value))
    return reports, frames


def normalise(frame):
    """A frame without what cannot be reproduced: the tracking id numbers."""
    return [(t, c, "+" if v >= 0 else v) if (t, c) == (3, 57) else (t, c, v) for (t, c, v) in frame]


def hid_frames(reports):
    """Reports grouped into the controller's frames (same scan time, in order)."""
    out, cur, scan = [], [], None
    for (t_us, r) in reports:
        if not out or r.scan != scan or t_us - out[-1][0][0] > 100000:
            out.append([])
            scan = r.scan
        out[-1].append((t_us, r))
    return out


class DecodeTests(unittest.TestCase):
    def test_decode(self):
        # first line of the recorded Windows failure
        r = tp.decode_touch(bytes.fromhex("0403610A2E0460FE01C030440000"))
        self.assertEqual((r.id, r.tip, r.valid), (0, True, True))
        self.assertEqual((r.x, r.y), (0x0A61, 0x042E))
        self.assertEqual((r.scan, r.cc, r.f9, r.a), (0xFE60, 1, 0xC0, 0x30))
        self.assertEqual(r.raw.hex().upper(), "0403610A2E0460FE01C030440000")

    def test_first_byte_bits(self):
        # byte 1 of the report descriptor: bit 0 "touch valid", bit 1 tip switch, bits 4-7 contact id
        touch = tp.decode_touch(report(3, 100, 100, 0, 1))
        self.assertEqual((touch.state, touch.down, touch.touch), ("touch", True, True))
        hover = tp.decode_touch(report(3, 100, 100, 0, 0, tip=1, valid=0))
        self.assertEqual((hover.state, hover.down, hover.touch), ("hover", True, False))
        lift = tp.decode_touch(report(3, 100, 100, 0, 0, tip=0, valid=1))
        self.assertEqual((lift.state, lift.down), ("up", False))
        self.assertEqual(hover.id, 3)

    def test_rejects_other_reports(self):
        self.assertIsNone(tp.decode_touch(bytes(14)))
        self.assertIsNone(tp.decode_touch(b"\x01" + bytes(8)))

    def test_garbage_reports(self):
        tr = tp.Tracker()
        self.assertEqual([a["kind"] for a in tr.feed_raw(0, b"\x04" + bytes(9))], ["badlen"])
        self.assertEqual(tr.feed_raw(0, report(0, 1000, 1000, 0, 1)), [])   # a proper 14 byte report
        self.assertEqual([a["kind"] for a in tr.feed_raw(1, b"\x7f" + bytes(13))], ["badid"])
        self.assertEqual(tr.feed_raw(2, b"\x01" + bytes(8)), [])          # the mouse collection: ignored


class TrackerTests(unittest.TestCase):
    def test_normal_single_finger(self):
        reports = []
        for i in range(300):
            reports.append(report(0, 1500 + i * 3, 1000 + i, 0x7D44 + i * tp.SCAN_STEP, 1))
        reports.append(report(0, 2397, 1299, 0x7D44 + 300 * tp.SCAN_STEP, 0, tip=0, valid=1))
        tr = tp.Tracker()
        self.assertEqual(run(tr, reports), [])
        c = tr.counts
        self.assertEqual((c["reports"], c["touches"], c["lifts"], c["false_touches"], c["hover"]), (301, 300, 1, 0, 0))
        self.assertEqual((c["bad_len"], c["bad_id"], c["scan_odd"]), (0, 0, 0))
        self.assertEqual(c["max_step"], 3)      # 3 units per frame along x

    def test_normal_two_fingers(self):
        # a real two-finger scroll: only the first report of a frame carries the contact count
        reports = []
        for i in range(100):
            s = 0x1000 + i * tp.SCAN_STEP
            reports.append(report(0, 1200, 1500 - i * 2, s, 2))
            reports.append(report(1, 2600, 1500 - i * 2, s, 0))
        tr = tp.Tracker()
        self.assertEqual(run(tr, reports), [])
        self.assertEqual(tr.counts["touches"], 200)
        self.assertEqual(tr.counts["false_touches"], 0)

    def test_false_touch_at_the_edge(self):
        # the controller's false touch: tip switch and "touch valid" set, but at the right edge. It begins
        # while a finger is down and stays after the finger left
        reports = [report(0, 1500 + i, 1000, 0x8000 + i * tp.SCAN_STEP, 1) for i in range(20)]
        for i in range(30):
            s = 0x8000 + (20 + i) * tp.SCAN_STEP
            reports.append(report(0, 1520 + i, 1000, s, 2))
            reports.append(report(2, 3818, 748, s, 0))
        reports += [report(2, 3818, 748, 0x8000 + (50 + i) * tp.SCAN_STEP, 1) for i in range(40)]
        reports.append(report(2, 3818, 748, 0x8000 + 90 * tp.SCAN_STEP, 0, tip=0))
        tr = tp.Tracker()
        kinds = [a["kind"] for a in run(tr, reports)]
        self.assertEqual(kinds, ["ghost", "ghost_end"])
        self.assertEqual(tr.counts["false_touches"], 70)
        self.assertEqual(tr.counts["touches"], 50)
        self.assertIn("right strip", tr.history[0]["text"])
        self.assertIn("693 ms", tr.history[1]["text"])          # 99 frames of 7 ms

    def test_finger_sliding_over_the_edge(self):
        # a real finger can reach the strip: that is reported as a false touch start and end, nothing else
        reports = [report(0, 3700 + i * 4, 500, 0x1000 + i * tp.SCAN_STEP, 1) for i in range(40)]
        reports.append(report(0, 3856, 500, 0x1000 + 40 * tp.SCAN_STEP, 0, tip=0))
        tr = tp.Tracker()
        kinds = [a["kind"] for a in run(tr, reports)]
        self.assertEqual(kinds, ["ghost", "ghost_end"])

    def test_hovering_edge_spot(self):
        # tip switch without "touch valid": what the controller reports at its edge spots most of the
        # time. Counted, not an episode
        tr = tp.Tracker()
        t = 0.0
        for i in range(20):
            t += STEP
            self.assertEqual(tr.feed_raw(t, report(3, 3818, 745, 0x1000 + i * tp.SCAN_STEP, 1, tip=1, valid=0)), [])
        self.assertEqual(tr.flush(t + 1000), [])
        c = tr.counts
        self.assertEqual((c["hover"], c["edge_hover"], c["touches"], c["false_touches"]), (20, 20, 0, 0))

    def test_teleport(self):
        reports = [report(0, 645 + i, 2176, 0xA2C6 + i * tp.SCAN_STEP, 1) for i in range(10)]
        reports += [report(0, 1464, 1027, 0xA2C6 + (10 + i) * tp.SCAN_STEP, 1) for i in range(10)]
        tr = tp.Tracker()
        kinds = [a["kind"] for a in run(tr, reports)]
        self.assertEqual(kinds, ["teleport"])
        self.assertEqual(tr.counts["max_step"], 1149)
        self.assertEqual(tr.history[0]["trace"][-1][2], "TELEPORT")

    def test_scan_gap_is_counted_not_flagged(self):
        reports = [report(0, 1000 + i, 1000, 0x2000 + i * 5 * tp.SCAN_STEP, 1) for i in range(50)]
        tr = tp.Tracker()
        kinds = [a["kind"] for a in run(tr, reports)]
        self.assertEqual(kinds, [])
        self.assertGreater(tr.counts["scan_odd"], 0)

    def test_bad_mode(self):
        # the first recorded Windows failure: the padding byte frozen at 0x30 with flag bit 6
        reports = [report(0, 1500 + i, 1000, 0x2000 + i * tp.SCAN_STEP, 1, f9=0xC0, a=0x30) for i in range(30)]
        reports += [report(0, 1530, 1000, 0x2000 + 30 * tp.SCAN_STEP, 1) for i in range(5)]
        reports += [report(0, 1530, 1000, 0x2000 + 35 * tp.SCAN_STEP, 1, f9=0xC0, a=0x30) for i in range(5)]
        tr = tp.Tracker()
        kinds = [a["kind"] for a in run(tr, reports)]
        self.assertEqual(kinds, ["badmode", "badmode"])
        self.assertEqual(tr.counts["f9bit6"], 35)
        self.assertEqual(tr.counts["a30"], 35)


class SlotMachineTests(unittest.TestCase):
    """tp_mt: the re-implementation of the kernel's slot logic, and the filtered version."""

    def _emulate(self, reports, filtered, skip_empty=True):
        state = tp_mt.MtState(filtered=filtered, skip_empty=skip_empty)
        frames = []
        state.sink = frames.append
        for (t_us, r) in reports:
            t_ms = t_us / 1000.0
            state.expire(t_ms)
            state.feed(r, t_ms)
        return state, frames

    def test_kernel_reproduction(self):
        # frame for frame what the real kernel made of the recorded reports, palms and releases included
        for name in FIXTURES:
            reports, kernel = load_fixture(name)
            state, mine = self._emulate(reports, filtered=False)
            if kernel and kernel[0][:1] == [(3, 47, 0)] and mine[0][:1] != [(3, 47, 0)]:
                kernel[0] = kernel[0][1:]         # the slot the kernel had staged before the recording
            n = min(len(kernel), len(mine))
            self.assertGreater(n, 1000, name)
            for i in range(n):
                self.assertEqual(normalise(mine[i][:-1]), normalise(kernel[i]), "%s, frame %d" % (name, i))
            self.assertEqual(mine[0][-1], (0, 0, 0))

    def test_filter_shows_exactly_the_fingers(self):
        # through the filter every controller frame shows the contacts that are valid and outside the
        # strips, with the click button of the frame -- and nothing else, whatever else is reported
        for name in FIXTURES:
            reports, _kernel = load_fixture(name)
            state, frames = self._emulate(reports, filtered=True, skip_empty=False)
            self.assertGreater(state.stats["hover"] + state.stats["ghosts"], 100, name)
            shown, button = self._model(frames)
            expected, expected_button = [], []
            for frame in hid_frames(reports):
                expected.append(sorted((r.x, r.y) for (_, r) in frame if r.touch and not tp.Tracker.in_strip(r)))
                expected_button.append(frame[0][1].f9 & 1)
            # one frame per completed controller frame: an incomplete frame is closed, never merged
            self.assertEqual(len(shown), len(expected), name)
            for i in range(len(shown)):
                self.assertEqual(shown[i], expected[i], "%s, controller frame %d" % (name, i))
                self.assertEqual(button[i], expected_button[i], "%s, click button in controller frame %d" % (name, i))

    def _model(self, frames):
        """What a reader of the virtual device holds for a finger after each frame: [(x, y)] and the button."""
        shown, button = [], []
        model = {}                      # slot -> [tracking id, x, y]
        current = 0
        left = 0
        for events in frames:
            for (t, c, v) in events[:-1]:
                if (t, c) == (3, 47):
                    current = v
                elif (t, c) == (3, 57):
                    model.setdefault(current, [-1, 0, 0])[0] = v
                elif (t, c) == (3, 53):
                    model.setdefault(current, [-1, 0, 0])[1] = v
                elif (t, c) == (3, 54):
                    model.setdefault(current, [-1, 0, 0])[2] = v
                elif (t, c) == (1, 272):
                    left = v
                elif (t == 1 and c in (330, 325, 333, 334, 335, 328)) or (t, c) in ((3, 0), (3, 1)):
                    pass                # pointer emulation: checked implicitly by the slot model
                else:
                    self.fail("unexpected event %r" % ((t, c, v),))
            self.assertEqual(events[-1], (0, 0, 0))
            shown.append(sorted((m[1], m[2]) for m in model.values() if m[0] >= 0))
            button.append(left)
        return shown, button

    def test_hover_and_strips_are_dropped(self):
        s = 0x1000
        state = tp_mt.MtState(filtered=True)
        frames = []
        state.sink = frames.append
        state.feed(tp.decode_touch(report(3, 3818, 745, s, 1, tip=1, valid=0)), 0)        # hovering edge spot
        self.assertEqual(frames, [])
        state.feed(tp.decode_touch(report(2, 3818, 748, s + tp.SCAN_STEP, 1)), 7)         # pressed edge spot
        self.assertEqual(frames, [])
        state.feed(tp.decode_touch(report(0, 1000, 1000, s + 2 * tp.SCAN_STEP, 2, f9=0x81)), 14)
        state.feed(tp.decode_touch(report(1, 2000, 2000, s + 2 * tp.SCAN_STEP, 0, f9=0x81)), 15)
        self.assertEqual(len(frames), 1)
        f = frames[0]
        self.assertEqual([e for e in f if e[0] == 3 and e[1] in (47, 57)], [(3, 57, 1), (3, 47, 1), (3, 57, 2)])
        self.assertIn((1, 272, 1), f)            # the click goes through
        self.assertIn((1, 333, 1), f)            # BTN_TOOL_DOUBLETAP: two fingers
        # the first finger drifts into the strip: it is let go there
        state.feed(tp.decode_touch(report(0, 3800, 1000, s + 3 * tp.SCAN_STEP, 2, f9=0x81)), 21)
        state.feed(tp.decode_touch(report(1, 2000, 2000, s + 3 * tp.SCAN_STEP, 0, f9=0x81)), 22)
        self.assertEqual([e for e in frames[1] if e[0] == 3 and e[1] in (47, 57)], [(3, 47, 0), (3, 57, -1)])
        self.assertEqual(state.active, {1})

    def test_stale_contact_is_released(self):
        # a finger that vanishes without a lift report does not stay on the virtual pad
        s = 0x2000
        state = tp_mt.MtState(filtered=True)
        frames = []
        state.sink = frames.append
        state.feed(tp.decode_touch(report(0, 1000, 1000, s, 1)), 0)
        self.assertEqual(state.stats["frames"], 1)
        for i in range(1, 5):
            state.feed(tp.decode_touch(report(3, 3818, 745, s + i * tp.SCAN_STEP, 1, tip=1, valid=0)), 7 * i)
            if (3, 57, -1) in frames[-1]:
                break               # the release: in the STALE_FRAMES-th frame without the contact
        self.assertEqual(state.stats["frames"], tp_mt.STALE_FRAMES + 1)
        self.assertEqual(frames[-1], [(3, 57, -1), (1, 330, 0), (1, 325, 0), (0, 0, 0)])
        self.assertEqual(state.stats["stale"], 1)
        self.assertEqual(state.active, set())

    def test_silence_releases_everything(self):
        s = 0x3000
        state = tp_mt.MtState(filtered=True)
        frames = []
        state.sink = frames.append
        state.feed(tp.decode_touch(report(0, 1000, 1000, s, 1, f9=0x81)), 0)
        state.expire(50)
        self.assertEqual(len(frames), 1)
        state.expire(tp_mt.RELEASE_MS)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[1], [(3, 57, -1), (1, 272, 0), (1, 330, 0), (1, 325, 0), (0, 0, 0)])
        state.expire(500)
        self.assertEqual(len(frames), 2)

    def test_kernel_mode_keeps_a_vanished_contact(self):
        # the kernel's STICKY_FINGERS: the same reports without the filter keep the finger pressed
        s = 0x4000
        state = tp_mt.MtState(filtered=False)
        frames = []
        state.sink = frames.append
        state.feed(tp.decode_touch(report(0, 1000, 1000, s, 1)), 0)
        for i in range(1, 8):
            state.feed(tp.decode_touch(report(3, 3818, 745, s + i * tp.SCAN_STEP, 1, tip=1, valid=0)), 7 * i)
        self.assertNotIn((3, 57, -1), [e for f in frames for e in f])
        self.assertEqual(sorted(state.active), [0, 1])         # the finger and the hovering spot

    def test_incomplete_frame_is_closed(self):
        # a frame that announces two contacts but delivers one: closed at the next frame instead of merged
        s = 0x5000
        state = tp_mt.MtState(filtered=True)
        frames = []
        state.sink = frames.append
        state.feed(tp.decode_touch(report(0, 1000, 1000, s, 2)), 0)
        self.assertEqual(frames, [])
        state.feed(tp.decode_touch(report(0, 1010, 1000, s + tp.SCAN_STEP, 1)), 7)
        self.assertEqual(len(frames), 2)
        self.assertEqual([e for e in frames[0] if e[1] == 53], [(3, 53, 1000)])
        self.assertEqual([e for e in frames[1] if e[1] == 53], [(3, 53, 1010)])


class FilterTests(unittest.TestCase):
    def test_ioctl_numbers(self):
        def ioc(d, kind, nr, size):
            return (d << 30) | (size << 16) | (kind << 8) | nr
        self.assertEqual(tp_filter.UI_DEV_CREATE, 0x5501)
        self.assertEqual(tp_filter.UI_DEV_SETUP, ioc(1, ord("U"), 3, 92))
        self.assertEqual(tp_filter.UI_ABS_SETUP, ioc(1, ord("U"), 4, 28))
        self.assertEqual(tp_filter.UI_SET_PROPBIT, 0x4004556E)
        self.assertEqual(tp_filter.EVIOCGRAB, 0x40044590)
        self.assertEqual(tp_filter.HIDIOCGRAWINFO, ioc(2, ord("H"), 3, 8))       # the kernel always fills 8 bytes
        self.assertEqual((tp_filter.ABSINFO.size, tp_filter.INPUT_ID.size), (24, 8))

    def test_device_queries_and_setup(self):
        """Capabilities() asks the kernel what the touchpad is, Virtual._setup() tells uinput the same. A
        stand-in for ioctl answers like the kernel: a query sent without its reply size, or with a wrong
        number, fails here instead of in the service (the first install died of exactly that)."""
        import struct
        name = "ASUE140D:00 04F3:31B9 Touchpad"
        keys = [0x110, 0x145, 0x14A, 0x14B, 0x14C, 0x14D, 0x150]
        axes = [0x00, 0x01, 0x2F, 0x35, 0x36, 0x37, 0x39]
        replies = {
            tp_filter._IOC(2, ord("E"), 0x20, 8): tp_filter._bits([0, 1, 3, 4]),           # EVIOCGBIT(0)
            tp_filter._IOC(2, ord("E"), 0x02, tp_filter.INPUT_ID.size): struct.pack("<4H", 0x18, 0x04F3, 0x31B9, 0x0100),
            tp_filter._IOC(2, ord("E"), 0x06, 256): name.encode() + b"\0" * 200,            # EVIOCGNAME
            tp_filter._IOC(2, ord("E"), 0x09, 8): tp_filter._bits([0, 5]),                 # EVIOCGPROP: POINTER, BUTTONPAD
            tp_filter._IOC(2, ord("E"), 0x20 + 1, 96): tp_filter._bits(keys),              # EVIOCGKEY
            tp_filter._IOC(2, ord("E"), 0x20 + 3, 8): tp_filter._bits(axes),               # EVIOCGABS bits
            tp_filter._IOC(2, ord("E"), 0x20 + 4, 8): tp_filter._bits([4]),                # EVIOCGMSC
        }
        for code in axes:
            replies[tp_filter._IOC(2, ord("E"), 0x40 + code, 24)] = struct.pack("<6i", 0, 0, 3880, 0, 0, 36)
        queries, writes = [], []

        def kernel(fd, request, arg=None, nbytes=0):
            if not nbytes:                              # a write: uinput setup
                writes.append((request, arg))
                return None
            queries.append(request)
            reply = replies.get(request)
            self.assertIsNotNone(reply, "unexpected ioctl 0x%x" % request)
            return reply[:nbytes].ljust(nbytes, b"\0")

        caps = tp_filter.Capabilities(0, io=kernel)
        self.assertEqual((caps.name, caps.ids), (name, (0x18, 0x04F3, 0x31B9, 0x0100)))
        self.assertEqual(sorted(caps.evbits), [0, 1, 3, 4])
        self.assertEqual((caps.bits[1], caps.bits[3], caps.bits[4]), (keys, axes, [4]))
        self.assertEqual(caps.absinfo[0x35], (0, 0, 3880, 0, 0, 36))
        self.assertEqual(len(queries), 7 + len(axes))            # types, id, name, props, keys, axes, MSC + a range per axis

        tp_filter.Virtual._setup(0, caps, kernel)
        # the kernel takes the code as the value itself (a pointer there reads as "number too large": EINVAL)
        expected = [(tp_filter.UI_SET_EVBIT, ev) for ev in (1, 3, 4)]
        expected += [(tp_filter._IOW(ord("U"), 101, 4), c) for c in keys]
        expected += [(tp_filter._IOW(ord("U"), 103, 4), c) for c in axes]
        expected += [(tp_filter._IOW(ord("U"), 104, 4), 4)]
        expected += [(tp_filter.UI_ABS_SETUP, struct.pack("<HH", c, 0) + struct.pack("<6i", 0, 0, 3880, 0, 0, 36))
                     for c in axes]
        expected += [(tp_filter.UI_SET_PROPBIT, p) for p in (0, 5)]
        setup = writes[-1]
        self.assertEqual(writes[:-1], expected)
        self.assertEqual(setup[0], tp_filter.UI_DEV_SETUP)
        self.assertEqual(setup[1], struct.pack("<4H", 0x18, 0x04F3, 0x31B9, 0x0100) + name.encode().ljust(80, b"\0") + b"\0" * 4)
        self.assertIn("04F3:31B9", caps.describe())

    def test_replay(self):
        for name in FIXTURES:
            frames = tp_filter.replay([os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", name)],
                                      verbose=False)
            self.assertGreater(len(frames), 10)
            for frame in frames:
                self.assertEqual(frame[-1], (0, 0, 0))
                for (t, c, v) in frame[:-1]:
                    self.assertNotEqual((t, c), (3, 55), "the virtual pad never reports palms")
                    if (t, c) == (3, 53):
                        self.assertTrue(150 < v < 3785, "nothing inside the strips is ever shown")

    def test_status_file(self):
        """The status file is read by touchpad-status and nothing else depends on it: it is written again
        when its directory has vanished, and losing it for good does not stop the filter."""
        from unittest import mock
        tmp = tempfile.mkdtemp(prefix="tp-filter-test-")
        try:
            run_dir = os.path.join(tmp, "run")
            status = os.path.join(run_dir, "status")
            flt = tp_filter.Filter(verbose=False)
            with mock.patch.object(tp_filter, "STATUS_DIR", run_dir), mock.patch.object(tp_filter, "STATUS", status):
                flt.write_status("starting")                        # no directory yet: made on the spot
                self.assertEqual(tp_guard.filter_state(status)[0], "starting")
                shutil.rmtree(run_dir)                              # removed behind our back, as a unit's cleanup did
                flt.write_status("running")
                with open(status, encoding="utf-8") as f:
                    text = f.read()
                self.assertEqual([l for l in text.splitlines() if l.startswith("state=")], ["state=running"])
                self.assertEqual(tp_guard.filter_state(status)[0], "running")
                self.assertIn("не установлен", tp_guard.filter_state("/nonexistent/status")[1])
                with open(os.path.join(tmp, "file"), "w"):
                    pass
                with mock.patch.object(tp_filter, "STATUS_DIR", os.path.join(tmp, "file", "run")):
                    flt.write_status("stopped")                     # cannot exist: swallowed, the state stays
                self.assertEqual(tp_guard.filter_state(status)[0], "running")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ioctl_helper_passes_the_buffer_both_ways(self):
        import fcntl
        from unittest import mock
        seen = []
        def fake(fd, request, arg):
            seen.append(arg if isinstance(arg, int) else bytes(arg))
            if request == 0x1001:                      # a read: the kernel fills the caller's buffer
                for i in range(len(arg)):
                    arg[i] = 0xA0 + i
            return 0
        with mock.patch.object(tp_filter.fcntl, "ioctl", fake):
            self.assertEqual(tp_filter.ioctl(0, 0x1000, b"\x07\x01\x00"), None)
            self.assertEqual(tp_filter.ioctl(0, 0x1001, bytearray([7, 0, 0]), nbytes=3), b"\xa0\xa1\xa2")
            self.assertEqual(tp_filter.ioctl(0, 0x1001, nbytes=2), b"\xa0\xa1")
            self.assertEqual(tp_filter.ioctl(0, 0x1000, 5), None)
        self.assertEqual(seen, [b"\x07\x01\x00", b"\x07\x00\x00", b"\x00\x00", 5])

    def test_low_latency_is_set_and_read_back(self):
        # The controller boots with Latency Mode 0 (normal latency). The filter sets 1 and reads it back.
        seen = []
        def kernel(fd, request, arg=None, nbytes=0):
            seen.append((request, bytes(arg) if isinstance(arg, (bytes, bytearray)) else arg, nbytes))
            if not nbytes:
                return None
            assert bytes(arg[:1]) == b"\x07", "the read must say which report: the buffer is sent as is"
            mode = 1 if any(a == (tp_filter.HIDIOCSFEATURE(3), b"\x07\x01\x00", 0) for a in seen) else 0
            return bytes([7, mode, 0])
        self.assertEqual(tp_filter.set_low_latency(0, io=kernel), 1)
        self.assertEqual(seen[0], (tp_filter.HIDIOCSFEATURE(3), b"\x07\x01\x00", 0))
        self.assertEqual(seen[-1][0], tp_filter.HIDIOCGFEATURE(3))
        self.assertEqual((tp_filter.HIDIOCSFEATURE(3) >> 30, tp_filter.HIDIOCGFEATURE(3) >> 30), (3, 3))
        self.assertEqual(tp_filter.set_low_latency(0, io=lambda *a, **k: b"\x07\x00\x00"), 0)
        def broken(*a, **k):
            raise OSError(errno.EINVAL, "Invalid argument")
        with self.assertRaises(OSError):
            tp_filter.set_low_latency(0, io=broken)

    def test_who_has_the_node_open(self):
        tmp = tempfile.mkdtemp(prefix="tp-filter-test-")
        try:
            node = os.path.join(tmp, "event99")
            with open(node, "w"):
                pass
            self.assertEqual(tp_filter.opened_by(node), [])
            with open(node) as holder:
                with open("/proc/self/comm", encoding="utf-8") as f:
                    me = f.read().strip()
                self.assertEqual(tp_filter.opened_by(node), [me])
                os.symlink(node, os.path.join(tmp, "link"))
                self.assertEqual(tp_filter.opened_by(os.path.join(tmp, "link")), [me])   # through a symlink
                holder.seek(0)
            self.assertEqual(tp_filter.opened_by(node), [])
            self.assertEqual(tp_filter.opened_by("/nonexistent/node"), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _recorded_stream(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "kernel-stream.bin.gz")
        reports = [(t_us, payload) for (rtype, t_us, payload) in tp.iter_records(path)
                   if rtype == tp.T_HID and payload[0] == tp.TOUCH_REPORT_ID]
        self.assertGreater(len(reports), 1000)
        return reports

    def _run_pump(self, flt, stream, paced=False, after=()):
        """Run Filter.pump() on the recorded stream: the reports come through a file descriptor one per
        read, as from hidraw; stream is [(report, what the kernel queued before it, or b"")]. By default
        the whole stream is queued first, so the loop runs on a backlog; paced sends one item at a time
        with a pause, as the device and the kernel really deliver them."""
        import socket
        from unittest import mock
        hid_in, hid_out = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)   # keeps record boundaries
        ev_in, ev_out = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)     # the grabbed node
        for s_ in (hid_in, ev_in):
            s_.setblocking(False)                       # the filter opens its nodes non-blocking too
        tmp = tempfile.mkdtemp(prefix="tp-filter-test-")
        try:
            flt.virtual = FakeVirtual(os.path.join(tmp, "event99"))
            with open(flt.virtual.path, "w"):
                pass
            holder = open(flt.virtual.path)                     # "the compositor" holding the copy open
            flt.real_path = "/dev/input/event7"
            flt._check_sources = lambda hid_fd, ev_fd: None      # asks the real device nodes: tried below
            with open("/proc/self/comm", encoding="utf-8") as f:
                me = f.read().strip()

            def send():
                for i, (payload, evbytes) in enumerate(stream):
                    if evbytes:
                        ev_out.send(evbytes)
                    if paced:
                        frames = after.pop(0)
                        if i % 2:                   # the kernel finishes its frame just after the report ...
                            hid_out.send(payload)
                            time.sleep(0.0004)
                            if frames:
                                ev_out.send(kernel_bytes(time.monotonic() - 0.0001, frames))
                        else:                       # ... or, more often, before we are awake to read it
                            if frames:
                                ev_out.send(kernel_bytes(time.monotonic(), frames))
                            hid_out.send(payload)
                        time.sleep(0.001)
                    else:
                        hid_out.send(payload)
                hid_out.close()
            threading.Thread(target=send, daemon=True).start()
            with mock.patch.object(tp_filter, "CHECK_EVERY_S", 0.05), mock.patch.object(tp_filter, "STATUS_EVERY_S", 0.05), \
                    mock.patch.object(tp_filter, "STATUS_DIR", tmp), mock.patch.object(tp_filter, "STATUS", os.path.join(tmp, "status")):
                with self.assertRaises(tp_filter.SourceLost):     # end of stream: the device is gone
                    flt.pump(hid_in.fileno(), ev_in.fileno())
            self.assertEqual((flt.state.stats["reports"], flt.reader), (len(stream), [me]))
            with open(os.path.join(tmp, "status"), encoding="utf-8") as f:
                self.assertIn("state=running\n", f.read())
            flt.real_path = tp.find_touchpad_event()
            for fds in ((hid_in.fileno(), ev_in.fileno()), (0, ev_in.fileno())):
                with self.assertRaises(tp_filter.SourceLost):     # not device nodes any more
                    tp_filter.Filter._check_sources(flt, *fds)
            return flt.virtual.written
        finally:
            holder.close()
            for s_ in (hid_in, hid_out, ev_in, ev_out):
                s_.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_main_loop_on_a_recorded_stream(self):
        """Filter.pump(), the loop the service runs, on the recorded stream: the frames must be the ones
        the model gives. No kernel events here, so every frame is stamped with the moment itself."""
        reports = self._recorded_stream()
        expected = []
        model = tp_mt.MtState(filtered=True, sink=expected.append)
        for t_us, payload in reports:
            model.feed(tp.decode_touch(payload), t_us / 1000.0)
        flt = tp_filter.Filter(verbose=False)
        flt.state = tp_mt.MtState(filtered=True, sink=flt.sink)
        t0 = time.monotonic()
        written = self._run_pump(flt, [(payload, b"") for (t_us, payload) in reports])
        self.assertEqual([events for (t, events) in written], expected)
        self.assertEqual(flt.state.stats, model.stats)
        times = [t for (t, events) in written]
        self.assertEqual(times, sorted(times))
        self.assertGreaterEqual(times[0], t0)
        self.assertEqual((flt.timing["kernel_time"], flt.timing["own_time"]), (0, len(expected)))

    def test_frames_carry_the_kernel_s_time(self):
        """With the kernel's events on the grabbed node, a frame takes the time of the newest SYN_REPORT
        since the previous report. The kernel only sends that SYN for frames that changed something: while a
        finger rests still, its frames are silent, so pairing by frame number drifts (every frame then
        carried a time further and further in the past -- libinput read the pointer as jumping)."""
        from unittest import mock
        reports = self._recorded_stream()[:1500]
        model = tp_mt.MtState(filtered=True)
        kernel = tp_mt.MtState()                # what the kernel makes of the same reports
        t0 = time.monotonic()
        stream = []
        after = []                               # the kernel finishes its frame right after the report
        for i, (t_us, payload) in enumerate(reports):
            stream.append((payload, b""))
            out = []
            kernel.sink = out.append
            kernel.feed(tp.decode_touch(payload), t_us / 1000.0)
            after.append(out)                    # empty unless the kernel's frame changed something
        flt = tp_filter.Filter(verbose=False)
        flt.state = tp_mt.MtState(filtered=True, sink=flt.sink)
        with mock.patch.object(tp_mt, "RELEASE_MS", 1e9):
            written = self._run_pump(flt, stream, paced=True, after=after)
        self.assertEqual([events for (t, events) in written], list(model_out(flt, reports)))
        times = [t for (t, events) in written]
        self.assertEqual(times, sorted(times), "the frame times never go backwards")
        self.assertGreaterEqual(min(times), t0 - 0.01)
        self.assertLessEqual(max(times), time.monotonic())
        # the rest are frames the filter makes where the kernel's frame changed nothing (they take the moment)
        self.assertGreater(flt.timing["kernel_time"], 0.7 * len(written))
        self.assertLess(flt.timing["late_max"], 0.05)           # handled promptly: nothing is seconds old
        self.assertEqual(flt.made, [])

    def test_kernel_events_are_parsed(self):
        flt = tp_filter.Filter(verbose=False)
        data = kernel_bytes(12.5, [[(3, 57, 1), (0, 0, 0)]]) + kernel_bytes(12.507, [[(3, 53, 10), (0, 0, 0)]])
        data = data[:len(data) - 5]                            # the last event is cut in half: it waits
        flt.take_kernel_events(data)
        self.assertEqual((flt.syn_seq, list(flt.syn_times)), (1, [12.5]))
        flt.take_kernel_events(data[len(data) - 5:] + kernel_bytes(12.514, [[(0, 0, 0)]]))
        self.assertEqual((flt.syn_seq, list(flt.syn_times)), (3, [12.5, 12.507, 12.514]))
        dropped = tp.EVDEV_KERNEL.pack(13, 0, 0, 3, 0)         # SYN_DROPPED: only counted
        flt.take_kernel_events(dropped + kernel_bytes(13.1, [[(0, 0, 0)]]))
        self.assertEqual((flt.syn_seq, flt.timing["drops"]), (4, 1))
        # stamping: a frame made during a report takes the SYN_REPORT not used yet
        def frame_at(t):
            flt.feed_t = t
            flt.sink([(0, 0, 0)])
            flt.feed_t = None
        frame_at(1.0)
        frame_at(1.0)
        self.assertEqual(flt.pending, [])
        self.assertEqual(flt.stamp(13.2), 2)                 # both frames: the newest SYN read so far
        self.assertEqual([ev for (t, ev) in flt.pending], [[(0, 0, 0)]] * 2)   # both with SYN no. 4's time
        self.assertAlmostEqual(flt.pending[0][0], 13.1, places=9)
        self.assertAlmostEqual(flt.pending[1][0] - flt.pending[0][0], 1e-6, places=9)
        flt.pending = []
        frame_at(13.205)
        self.assertEqual(flt.stamp(13.21), 0)                # no unused SYN: the moment itself
        self.assertAlmostEqual(flt.pending[0][0], 13.21 - tp_filter.NOW_MARGIN_S, places=6)
        flt.pending = []
        flt.take_kernel_events(kernel_bytes(13.3, [[(0, 0, 0)]]))   # SYN no. 5
        frame_at(13.25)
        self.assertEqual(flt.stamp(13.31), 1)
        self.assertEqual(flt.pending, [(13.3, [(0, 0, 0)])])
        flt.pending = []
        frame_at(13.315)
        self.assertEqual(flt.stamp(13.32), 0)                # that SYN is used up
        self.assertAlmostEqual(flt.pending[0][0], 13.32 - tp_filter.NOW_MARGIN_S, places=6)
        flt.pending = []
        flt.take_kernel_events(kernel_bytes(20.0, [[(0, 0, 0)]]))   # SYN no. 6
        frame_at(26.5)
        self.assertEqual(flt.stamp(26.51), 0)                # too old to be this report's frame: the moment itself
        self.assertAlmostEqual(flt.pending[0][0], 26.51 - tp_filter.NOW_MARGIN_S, places=6)
        self.assertEqual((flt.syn_seq, flt.syn_used), (6, 6))
        flt.pending = []
        flt.sink([(0, 0, 0)])                                   # outside a report: the moment itself
        self.assertEqual(len(flt.pending), 1)
        self.assertEqual((flt.timing["kernel_time"], flt.timing["own_time"]), (3, 4))

    def test_written_events_carry_their_time(self):
        r, w = os.pipe()
        virt = tp_filter.Virtual.__new__(tp_filter.Virtual)     # only write() is wanted here
        virt.fd = w
        try:
            virt.write([(12.000004, [(3, 57, 1), (0, 0, 0)]), (13.9999999, [(3, 57, -1), (0, 0, 0)])])
        finally:
            os.close(w)
        data = b""
        while True:
            chunk = os.read(r, 4096)
            if not chunk:
                break
            data += chunk
        os.close(r)
        got = [tp.EVDEV_KERNEL.unpack_from(data, o) for o in range(0, len(data), tp.EVDEV_KERNEL.size)]
        self.assertEqual([(g[0], g[1], g[4]) for g in got], [(12, 4, 1), (12, 4, 0), (14, 0, -1), (14, 0, 0)])

    @unittest.skipUnless(os.access("/dev/uinput", os.W_OK), "needs /dev/uinput (root)")
    def test_virtual_copy_of_the_device(self):
        path = tp.find_touchpad_event()
        if not path:
            self.skipTest("this touchpad is not present")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            caps = tp_filter.Capabilities(fd)
        finally:
            os.close(fd)
        self.assertTrue(caps.name.endswith("Touchpad"))
        virt = tp_filter.Virtual(caps)
        try:
            self.assertTrue(virt.path and virt.path.startswith("/dev/input/event"))
            # the copy carries the name and the ids of the original (they are what the desktop keys on)
            with open("/sys/class/input/%s/name" % virt.sysname, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), caps.name)
            ids = []
            for part in ("bustype", "vendor", "product", "version"):
                with open("/sys/class/input/%s/id/%s" % (virt.sysname, part), encoding="utf-8") as f:
                    ids.append(int(f.read().strip(), 16))
            self.assertEqual(ids, list(caps.ids))
            # what a reader of the virtual node gets back from the kernel: only what changed, the slot
            # event first when the slot changes, and a SYN at the end of each frame
            rfd = os.open(virt.path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                # the times come back in the clock the reader chose; switching it later flushes the buffer
                fcntl.ioctl(rfd, tp_filter.EVIOCSCLOCKID, bytearray(tp_filter.CLOCK_MONOTONIC.to_bytes(4, "little")))
                virt.write([(time.monotonic(), [(3, 47, 0), (3, 57, 1), (3, 53, 1000), (3, 54, 1000), (3, 55, 0), (1, 330, 1), (1, 325, 1), (0, 0, 0)])])
                virt.write([(time.monotonic(), [(3, 57, -1), (1, 330, 0), (1, 325, 0), (0, 0, 0)])])
                virt.write([(time.monotonic(), [(3, 47, 1), (3, 57, 2), (3, 53, 2000), (3, 54, 1500), (1, 272, 1), (0, 0, 0)])])
                virt.write([(time.monotonic(), [(3, 57, -1), (1, 272, 0), (0, 0, 0)])])
                # the time of a frame is the filter's to choose: the kernel passes it on (monotonic clock)
                now = time.monotonic()
                virt.write([(now - 0.25, [(3, 57, 7), (0, 0, 0)]), (now - 0.125, [(3, 57, -1), (0, 0, 0)])])
                time.sleep(0.05)
                data = b""
                while True:
                    try:
                        chunk = os.read(rfd, 4096)
                    except OSError as e:
                        if e.errno != errno.EAGAIN:
                            raise
                        break
                    if not chunk:
                        break
                    data += chunk
            finally:
                os.close(rfd)
            got = [tp.EVDEV_KERNEL.unpack_from(data, o) for o in range(0, len(data), tp.EVDEV_KERNEL.size)]
            self.assertEqual([g[2:] for g in got], [
                (3, 57, 1), (3, 53, 1000), (3, 54, 1000), (1, 330, 1), (1, 325, 1), (0, 0, 0),
                (3, 57, -1), (1, 330, 0), (1, 325, 0), (0, 0, 0),
                (3, 47, 1), (3, 57, 2), (3, 53, 2000), (3, 54, 1500), (1, 272, 1), (0, 0, 0),
                (3, 57, -1), (1, 272, 0), (0, 0, 0),
                (3, 57, 7), (0, 0, 0), (3, 57, -1), (0, 0, 0)])
            stamps = [g[0] + g[1] * 1e-6 for g in got[-4:]]
            for (seen, wanted) in zip(stamps, (now - 0.25, now - 0.25, now - 0.125, now - 0.125)):
                self.assertAlmostEqual(seen, wanted, delta=0.0001)
        finally:
            virt.close()


def model_out(flt, reports):
    """The filtered model's frames for the reports, fed exactly as the filter feeds its own state."""
    model = tp_mt.MtState(filtered=True)
    frames = []
    model.sink = frames.append
    for (t_us, payload) in reports:
        model.feed(tp.decode_touch(payload), t_us / 1000.0)
    return frames


class FakeVirtual(object):
    """Stands in for the uinput device: collects what the filter would write to it."""

    def __init__(self, path):
        self.path = path
        self.written = []          # (time, events) frames, in the order they were written

    def write(self, frames):
        assert all(t > 0 for (t, events) in frames), "a frame without a time"
        self.written.extend((t, list(events)) for (t, events) in frames)


def kernel_events(t, events):
    """What evdev hands out for one kernel frame: the events and their SYN_REPORT, all at time t."""
    return events + [(0, 0, 0)]


def kernel_bytes(t, frames_events):
    """Input events as struct input_event, the way they are read from an event node (monotonic clock)."""
    out = []
    sec = int(t)
    usec = int(round((t - sec) * 1e6))
    for (type_, code, value) in [e for ev in frames_events for e in ev]:      # the model's frames end with SYN
        out.append(tp.EVDEV_KERNEL.pack(sec, usec, type_, code, value))
    return b"".join(out)


class StaticTests(unittest.TestCase):
    MODULES = ("tp_common.py", "tp_mt.py", "tp_filter.py", "tp_guard.py", "tp_replay.py")

    def test_no_undefined_names(self):
        """A name that is used but never defined shows up only when that line runs: in the service that
        is a crash after two seconds of work (it took one deployment to learn)."""
        import builtins
        import symtable
        here = os.path.dirname(os.path.abspath(__file__))
        for name in self.MODULES:
            table = symtable.symtable(read_text(os.path.join(here, name)), name, "exec")
            module_level = {"__file__", "__name__", "__doc__"}          # set by the import system
            module_level |= {s.get_name() for s in table.get_symbols()
                             if s.is_assigned() or s.is_namespace() or s.is_imported()}

            def check(t):
                for sym in t.get_symbols():
                    n = sym.get_name()
                    if not (sym.is_referenced() and not (sym.is_assigned() or sym.is_imported() or sym.is_parameter())):
                        continue
                    if sym.is_free():               # a local of an enclosing function
                        continue
                    self.assertTrue(n in module_level or hasattr(builtins, n), "%s: %r is used in %s() but never defined"
                                    % (name, n, t.get_name()))
                for child in t.get_children():
                    check(child)
            check(table)


class WindowsLogTests(unittest.TestCase):
    def _load(self, role):
        path = windows_log(role)
        if not path:
            self.skipTest("%s not available" % WINDOWS_ROLES[role])
        return tp_replay.analyse(tp_replay.read_windows_text(path)[0])

    def test_healthy_log_is_clean(self):
        tr, anoms = self._load("healthy")
        self.assertEqual(anoms, [])
        c = tr.counts
        self.assertEqual((c["false_touches"], c["edge_hover"], c["hover"]), (0, 0, 0))
        self.assertGreater(c["touches"], 2000)

    def test_hotkey_dump_without_fault_is_clean(self):
        tr, anoms = self._load("healthy_hotkey")
        self.assertEqual(anoms, [])
        self.assertEqual((tr.counts["false_touches"], tr.counts["edge_hover"]), (0, 0))

    def test_bad_mode(self):
        # the first failure: no false touch, but the padding byte frozen at 0x30 with flag bit 6
        for role in ("bad_mode", "first_failure"):
            tr, anoms = self._load(role)
            self.assertEqual([a["kind"] for a in anoms], ["badmode"] * (1 if role == "bad_mode" else 4), role)
            self.assertEqual(tr.counts["f9bit6"], tr.counts["touches"] + tr.counts["false_touches"], role)

    def test_false_touch_episode(self):
        # 12:22:34: a false touch pressed at the right edge for the whole dump
        tr, anoms = self._load("ghost_episode")
        self.assertEqual(sorted(a["kind"] for a in anoms), ["ghost", "ghost_end"])
        self.assertEqual(tr.counts["false_touches"], 273)
        self.assertIn("right strip", [a for a in anoms if a["kind"] == "ghost"][0]["text"])

    def test_hovering_edge_spot_only(self):
        # 12:28:16: no finger, only the hovering spot: nothing that needs an action
        tr, anoms = self._load("hover_only")
        self.assertEqual(anoms, [])
        self.assertEqual((tr.counts["hover"], tr.counts["edge_hover"]), (395, 384))

    def test_every_recorded_log_is_judged_consistently(self):
        logs = all_windows_logs()
        if len(logs) < 5:
            self.skipTest("Windows logs not available")
        faulty = clean = 0
        for (path, _role) in logs:
            try:
                records, kind = tp_replay.read_windows_text(path)
            except (OSError, ValueError):
                continue
            if not records:
                continue
            tr, anoms = tp_replay.analyse(records)
            c = tr.counts
            kinds = [a["kind"] for a in anoms]
            has_fault = c["false_touches"] > 0 or c["max_step"] > tp.TELEPORT_UNITS or c["bad_len"] or c["bad_id"] \
                or (c["f9bit6"] > 0 and c["a30"] > 0)
            if has_fault:
                self.assertTrue(kinds, "%s: faulty reports but no anomaly reported" % path)
                faulty += 1
            else:
                self.assertEqual(kinds, [], "%s: anomalies without faulty reports" % path)
                clean += 1
        self.assertGreaterEqual(faulty, 15)
        self.assertGreaterEqual(clean, 5)


class SystemTests(unittest.TestCase):
    def setUp(self):
        if tp.hid_sys_name() is None:
            self.skipTest("this touchpad is not present")

    def test_device_discovery(self):
        self.assertRegex(tp.hid_sys_name() or "", r"^0018:04F3:31B9\.\d{4}$")   # the suffix grows with every re-init
        self.assertTrue(tp.find_hidraw().startswith("/dev/hidraw"))
        self.assertTrue(tp.find_touchpad_event().startswith("/dev/input/event"))
        self.assertEqual(tp.i2c_client_name(), "i2c-ASUE140D:00")
        self.assertEqual(tp_guard.find_controller(), "AMDI0010:00")
        self.assertEqual(tp_guard.controller_children("AMDI0010:00"), [])

    def test_reinit_plan(self):
        hid = tp.hid_sys_name()
        self.assertEqual(tp_guard.plan_reinit(1), [
            ("/sys/bus/hid/drivers/hid-multitouch/unbind", hid, 0.5),
            ("/sys/bus/hid/drivers/hid-multitouch/bind", hid, 0.0)])
        self.assertEqual(tp_guard.plan_reinit(2)[0][0], "/sys/bus/i2c/drivers/i2c_hid_acpi/unbind")
        self.assertEqual(tp_guard.plan_reinit(3)[1], ("/sys/bus/platform/drivers/i2c_designware/bind", "AMDI0010:00", 0.0))

    def test_controller_restart_remembers_its_name(self):
        # The controller is looked up through the touchpad, which is gone while the controller is
        # unbound. The bind used to look it up again, found nothing, and the touchpad stayed dead.
        from unittest import mock
        writes = []
        lookups = ["AMDI0010:00", None]                 # found, then gone (as after the unbind)
        g = tp_guard.Guard.__new__(tp_guard.Guard)
        g.stop = threading.Event()
        with mock.patch.object(tp_guard, "find_controller", side_effect=lambda: lookups.pop(0) if lookups else None), \
                mock.patch.object(tp, "sysfs_write", side_effect=lambda path, value: writes.append((path, value))), \
                mock.patch.object(tp_guard.time, "sleep"), mock.patch.object(tp_guard.Guard, "event"), \
                mock.patch.object(tp_guard.Guard, "_bind_touchpad_driver") as attach:
            g._reinit_sysfs(3)
        self.assertEqual(writes, [("/sys/bus/platform/drivers/i2c_designware/unbind", "AMDI0010:00"),
                                  ("/sys/bus/platform/drivers/i2c_designware/bind", "AMDI0010:00")])
        attach.assert_called_once()


class DaemonTests(unittest.TestCase):
    def test_replay_through_daemon(self):
        src = windows_log("bad_mode")
        if not src:
            self.skipTest("Windows logs not available")
        tmp = tempfile.mkdtemp(prefix="tp-guard-test-")
        try:
            run_dir, log_dir = os.path.join(tmp, "run"), os.path.join(tmp, "log")
            g = tp_guard.Guard(run_dir, log_dir, source=src, no_journal=True, ring_max=4096)
            th = threading.Thread(target=g.run)
            th.start()
            deadline = time.time() + 30
            while th.is_alive() and time.time() < deadline:
                time.sleep(0.1)
            th.join(5)
            self.assertFalse(th.is_alive())
            events = read_text(os.path.join(log_dir, "events.log"))
            self.assertIn("touchpad-guard started", events)
            self.assertIn("replay finished, 71 reports", events)
            self.assertIn("SUMMARY", events)
            self.assertIn("false_touches=0", events)
            self.assertIn("badmode=1", events)          # that log is the controller's "bad mode"
            self.assertIn("ANOMALY", events)
            self.assertTrue(os.path.exists(os.path.join(log_dir, "raw.bin")))
            self.assertFalse(os.path.exists(os.path.join(run_dir, "cmd")))
            n = sum(1 for _ in tp.iter_records(os.path.join(log_dir, "raw.bin")) if True)
            self.assertGreaterEqual(n, 71)
        finally:
            g.ring.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fifo_and_commands(self):
        tmp = tempfile.mkdtemp(prefix="tp-guard-test-")
        try:
            run_dir, log_dir = os.path.join(tmp, "run"), os.path.join(tmp, "log")
            g = tp_guard.Guard(run_dir, log_dir, source="/nonexistent", no_journal=True)
            th = threading.Thread(target=g.run)
            th.start()
            fifo = os.path.join(run_dir, "cmd")
            deadline = time.time() + 10
            while not os.path.exists(fifo) and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(fifo))
            for cmd in ("dump unit test\n", "reinit 1\n", "bogus\n"):
                with open(fifo, "w") as f:
                    f.write(cmd)
                time.sleep(0.2)
            deadline = time.time() + 15
            events = ""
            while time.time() < deadline:
                events = read_text(os.path.join(log_dir, "events.log"))
                if "unknown command" in events and "FAILED" in events:
                    break
                time.sleep(0.1)
            self.assertIn("DUMP", events)
            self.assertIn("level 1 requested", events)
            # as a normal user the sysfs write must fail and be reported, never crash the daemon
            self.assertIn("FAILED", events)
            self.assertIn("unknown command", events)
            self.assertEqual(g.reinit_result, "FAILED")
            self.assertTrue(th.is_alive())
            # a request right after the previous one is a double press: refused, but answered
            seq = g.reinit_seq
            with open(fifo, "w") as f:
                f.write("reinit 2\n")
            deadline = time.time() + 10
            while g.reinit_seq == seq and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(g.reinit_result, "IGNORED")
            self.assertIn("ignored: the previous re-init finished", read_text(os.path.join(log_dir, "events.log")))
            with open(fifo, "w") as f:
                f.write("stop\n")
            th.join(10)
            self.assertFalse(th.is_alive())
        finally:
            g.stop.set()
            th.join(10)
            g.ring.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_evdev_reader(self):
        # the evdev loop fed from a FIFO instead of /dev/input/eventN: kernel events are 24 bytes on
        # 64-bit (timeval, type, code, value) and must land in the ring as packed type/code/value
        import struct
        tmp = tempfile.mkdtemp(prefix="tp-guard-test-")
        orig = tp.find_touchpad_event
        try:
            run_dir, log_dir = os.path.join(tmp, "run"), os.path.join(tmp, "log")
            fifo = os.path.join(tmp, "events.fifo")
            os.mkfifo(fifo)
            tp.find_touchpad_event = lambda: fifo
            g = tp_guard.Guard(run_dir, log_dir, source=None, no_evdev=False, no_journal=True)
            th = threading.Thread(target=g.evdev_loop, daemon=True)
            th.start()
            time.sleep(0.4)
            one = struct.pack("<qqHHi", 1700000000, 123456, 3, 57, 4242)        # EV_ABS ABS_MT_TRACKING_ID
            with open(fifo, "wb") as f:
                f.write(one * 3)
            time.sleep(0.4)
            g.stop.set()
            th.join(5)
            self.assertFalse(th.is_alive())
            recs = [r for r in tp.iter_records(os.path.join(log_dir, "raw.bin")) if r[0] == tp.T_EVDEV]
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0][2], struct.pack("<HHI", 3, 57, 4242) * 3)
            self.assertEqual(g.nodes.get("evdev"), None)
        finally:
            g.stop.set()
            tp.find_touchpad_event = orig
            g.ring.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_status_file_is_plain_text(self):
        self.assertEqual(tp_guard.read_status("/nonexistent/dir"), {})

    def test_status_survives_lost_run_dir(self):
        # On the first install another unit's cleanup removed the run directory under the running daemon;
        # writing the status raised, and the daemon went down with it. The journal must never depend on it.
        from unittest import mock
        tmp = tempfile.mkdtemp(prefix="tp-guard-test-")
        try:
            run_dir, log_dir = os.path.join(tmp, "run"), os.path.join(tmp, "log")
            g = tp_guard.Guard(run_dir, log_dir, source="/nonexistent", no_journal=True)
            with open(os.path.join(tmp, "filter"), "w", encoding="utf-8") as f:
                f.write("state=running\nvirtual=/dev/input/event99\nreal=/dev/input/event7\nhover=5\nghosts=2\n"
                        "updated=%.3f\n" % time.time())
            with mock.patch.object(tp_guard, "FILTER_STATUS", os.path.join(tmp, "filter")):
                g.write_status()
                shutil.rmtree(run_dir)
                g.write_status()
            st = tp_guard.read_status(run_dir)
            self.assertEqual(st["filter"], "running")
            self.assertEqual(st["filter_detail"], tp_guard.filter_state(os.path.join(tmp, "filter"))[1])
            self.assertIn("event99", st["filter_detail"])
            self.assertNotIn("ERROR", read_text(os.path.join(log_dir, "events.log")))
        finally:
            g.ring.close()
            shutil.rmtree(tmp, ignore_errors=True)


class RingTests(unittest.TestCase):
    def test_roundtrip_and_rotation(self):
        tmp = tempfile.mkdtemp(prefix="tp-guard-test-")
        try:
            ring = tp_guard.Ring(tmp, max_bytes=600, keep=3)
            for i in range(200):
                ring.write(tp.T_HID, report(0, i, i, i, 1), t_us=i * 1000)
            files = sorted(os.listdir(tmp))
            self.assertEqual(files, ["raw.bin", "raw.bin.1", "raw.bin.2", "raw.bin.3"])
            kept = []                  # (t_us) in file order: raw.3 is the oldest, raw.bin the newest
            for f in reversed(files):
                recs = list(tp.iter_records(os.path.join(tmp, f)))
                for (rtype, t_us, payload) in recs:
                    self.assertEqual((rtype, len(payload)), (tp.T_HID, 14))
                kept += [r[1] for r in recs]
            self.assertEqual(kept, sorted(kept))              # nothing interleaved or reordered
            self.assertGreater(len(kept), 40)                 # some history ...
            self.assertLess(len(kept), 200)                   # ... but the oldest records were dropped
            self.assertEqual(kept[-1], 199000)                # and the newest one is kept
        finally:
            ring.close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
