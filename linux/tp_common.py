"""Shared code of the touchpad toolkit: device discovery, report decoding, anomaly detection.

The touchpad (ELAN 04F3:31B9, ACPI ASUE140D, I2C-HID) exports three HID applications:
a mouse, a keyboard and a Windows-8-style "precision touchpad" collection. The touchpad
collection reports one contact per input report, Report ID 4, 14 bytes:

    b0      report ID (0x04)
    b1      bit 0: touch valid, bit 1: tip switch, bits 2-3: padding, bits 4-7: contact identifier
    b2-3    X, little endian, 0..3880 (about 30.6 units per mm)
    b4-5    Y, little endian, 0..2299
    b6-7    scan time, little endian; a steady counter, +0x46 per frame while touched
    b8      contact count of the frame, in the FIRST report of the frame only (0 in the others)
    b9      bit 0: click button; the other bits are declared constant and carry firmware state
    b10-13  declared constant: firmware scratch (b10 follows the touch size)

The layout comes from the report descriptor in sysfs, decoded with /sys/.../report_descriptor;
the raw logs recorded on the same laptop under Windows use it too.

A frame of the controller is one report per contact. The kernel's hid-multitouch looks at the tip
switch only: a contact with tip switch set and touch valid cleared ("hover" below) is a pressed
finger to the kernel, while Windows drops it. This touchpad reports its false touches at the edges
of the pad in exactly that form most of the time.
"""

import gzip
import os
import struct
import time

HID_VENDOR = 0x04F3
HID_PRODUCT = 0x31B9
ACPI_HID = "ASUE140D"
ACPI_I2C_CTRL = "AMDI0010"

TOUCH_REPORT_ID = 0x04
TOUCH_REPORT_LEN = 14
KNOWN_REPORT_IDS = {0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x0B, 0x0C, 0x0D, 0x0E}

# Detection thresholds.
# The controller reports its false touches in the outer strips of the pad, left and right: over
# 27 minutes of logs every one of them sat at x 45..135 or x 3792..3834, and nothing a finger did.
# Real fingers reached x 3784 at most (a thumb clicking at the bottom right corner). 30.6 units are
# one mm, the pad spans x 0..3880, y 0..2299.
GHOST_LEFT_X = 150        # a contact with x <= this is the controller's, not a finger's
GHOST_RIGHT_X = 3785      # a contact with x >= this likewise
TELEPORT_UNITS = 400      # a contact jumping further than this between two frames
SCAN_STEP = 0x46          # normal scan-time increment per frame
SCAN_STEP_TOLERANCE = 0x40  # increments outside [SCAN_STEP - tol, 2*SCAN_STEP + tol] are odd
BADMODE_A = 0x30          # value the padding freezes to in the controller's "bad mode" (Windows logs)
BADMODE_F9 = 0x40         # the flag byte set in that mode


def cheb(ax, ay):
    return max(abs(ax), abs(ay))


class Touch(object):
    """One decoded touch report."""
    __slots__ = ("id", "tip", "valid", "x", "y", "scan", "cc", "f9", "a", "tail", "raw")

    def __init__(self, raw):
        b = raw
        self.raw = bytes(b)
        self.id = b[1] >> 4
        self.valid = bool(b[1] & 0x01)    # touch valid: the controller's own "this is a finger"
        self.tip = bool(b[1] & 0x02)      # tip switch: the only flag hid-multitouch reads
        self.x = b[2] | (b[3] << 8)
        self.y = b[4] | (b[5] << 8)
        self.scan = b[6] | (b[7] << 8)
        self.cc = b[8]
        self.f9 = b[9]
        self.a = b[10]
        self.tail = bytes(b[11:14])

    @property
    def down(self):
        # what the kernel makes of the report: a contact is active on the tip switch alone
        return self.tip

    @property
    def touch(self):
        # tip switch AND touch valid: a finger by the controller's own account
        return self.tip and self.valid

    @property
    def state(self):
        return "touch" if self.touch else "hover" if self.tip else "up"

    def fmt(self, delta=None):
        s = "id=%d %-5s x=%4d y=%4d scan=%04X cc=%d f9=%02X a=%02X" % (
            self.id, self.state, self.x, self.y, self.scan, self.cc, self.f9, self.a)
        if delta is not None:
            s += " delta=%d" % delta
        return s + " " + self.raw.hex().upper()


def decode_touch(raw):
    if len(raw) != TOUCH_REPORT_LEN or raw[0] != TOUCH_REPORT_ID:
        return None
    return Touch(raw)


class Contact(object):
    """What the tracker remembers about one contact identifier."""
    __slots__ = ("id", "t", "x", "y", "scan_prev", "bad_step", "ghost", "ghost_t0", "badmode")

    def __init__(self, cid):
        self.id = cid
        self.t = None
        self.x = self.y = 0
        self.scan_prev = None
        self.bad_step = 0
        self.ghost = False
        self.ghost_t0 = 0.0
        self.badmode = False


class Tracker(object):
    """Counts what the controller reports and names the episodes worth logging.

    feed(t_ms, Touch) returns the anomalies of that report: dicts with keys kind, t, text.
    Kinds:
      ghost       a false touch begins: tip switch and "touch valid" set, inside one of the strips.
                  This is what turns one finger into a two-finger gesture for the desktop.
      ghost_end   the same false touch is over (lift report, or it turned into something else)
      teleport    a real contact jumps further than TELEPORT_UNITS between two frames
      badmode     the controller's "bad mode": the flag byte bit 6 together with padding 0x30
      badlen, badid   a malformed report
    Every anomaly also lands in self.history with a trace of the reports around it.
    """

    def __init__(self, trace_frames=60):
        self.slots = {}
        self.trace = []          # (t, Touch, tag) of the last reports
        self.trace_frames = trace_frames
        self.cur = None          # [t, Touch, tag] of the report being fed
        self.history = []        # anomalies with traces
        self.counts = dict(reports=0, touches=0, hover=0, lifts=0, false_touches=0, edge_hover=0,
                           f9bit6=0, a30=0, max_step=0, scan_odd=0, bad_len=0, bad_id=0)

    # ---- helpers ----------------------------------------------------------------------------
    @staticmethod
    def in_strip(r):
        return r.x <= GHOST_LEFT_X or r.x >= GHOST_RIGHT_X

    def _note(self, kind, t, text):
        trace = list(self.trace[-self.trace_frames:])
        if self.cur is not None:
            trace.append((self.cur[0], self.cur[1], self.cur[2] or kind.upper()))
        anom = dict(kind=kind, t=t, text=text, counts=dict(self.counts), trace=trace)
        self.history.append(anom)
        return anom

    def _ghost_end(self, c, t, how):
        c.ghost = False
        return self._note("ghost_end", t, "false touch %d is over after %d ms (%s)" % (c.id, t - c.ghost_t0, how))

    # ---- main -------------------------------------------------------------------------------
    def feed(self, t, r):
        """t in milliseconds (monotonic), r a decoded Touch."""
        ev = []
        cnt = self.counts
        cnt["reports"] += 1
        self.cur = [t, r, None]
        c = self.slots.get(r.id)
        if c is None:
            c = self.slots[r.id] = Contact(r.id)
        # reported in the previous frame as well: the same touch goes on
        fresh = c.t is not None and t - c.t < 50

        if r.tip:
            if r.f9 & BADMODE_F9:
                cnt["f9bit6"] += 1
            if r.a == BADMODE_A:
                cnt["a30"] += 1
        badmode = r.tip and (r.f9 & BADMODE_F9) and r.a == BADMODE_A
        if badmode and not c.badmode:
            self.cur[2] = "BADMODE"
            ev.append(self._note("badmode", t, "controller in its 'bad mode': flag byte 0x%02X, padding 0x%02X" % (r.f9, r.a)))
        c.badmode = badmode

        if c.ghost and not (r.tip and r.valid and self.in_strip(r)):
            ev.append(self._ghost_end(c, t, "lift report" if not r.tip else "report changed"))

        if r.tip and r.valid:
            if self.in_strip(r):
                cnt["false_touches"] += 1
                if not (fresh and c.ghost):
                    c.ghost = True
                    c.ghost_t0 = t
                    self.cur[2] = "GHOST"
                    ev.append(self._note("ghost", t, "false touch %d starts at (%d,%d) in the %s strip" % (
                        r.id, r.x, r.y, "right" if r.x >= GHOST_RIGHT_X else "left")))
            else:
                cnt["touches"] += 1
                if fresh:
                    d = cheb(r.x - c.x, r.y - c.y)
                    if d > cnt["max_step"]:
                        cnt["max_step"] = d
                    if d > TELEPORT_UNITS:
                        self.cur[2] = "TELEPORT"
                        ev.append(self._note("teleport", t, "contact %d jumped %d units in one frame (%d,%d)->(%d,%d)" % (
                            r.id, d, c.x, c.y, r.x, r.y)))
                    step = (r.scan - c.scan_prev) & 0xFFFF
                    if SCAN_STEP - SCAN_STEP_TOLERANCE <= step <= 2 * SCAN_STEP + SCAN_STEP_TOLERANCE:
                        c.bad_step = 0
                    else:
                        c.bad_step += 1
                        cnt["scan_odd"] += 1
                        if c.bad_step <= 1:
                            self.cur[2] = self.cur[2] or ("SCAN%d" % step)
        elif r.tip:
            cnt["hover"] += 1          # tip switch without "touch valid": a spot the sensor sees, not a finger
            if self.in_strip(r):
                cnt["edge_hover"] += 1
        else:
            cnt["lifts"] += 1

        c.t, c.x, c.y, c.scan_prev = t, r.x, r.y, r.scan
        self.trace.append((t, r, self.cur[2]))
        if len(self.trace) > self.trace_frames * 4:
            del self.trace[: self.trace_frames * 2]
        return ev

    def feed_raw(self, t, raw):
        """Feed any raw HID report; returns a list of anomalies (garbage reports included)."""
        if len(raw) == TOUCH_REPORT_LEN and raw[0] == TOUCH_REPORT_ID:
            return self.feed(t, decode_touch(raw))
        cnt = self.counts
        kind = None
        if raw[0] not in KNOWN_REPORT_IDS:
            cnt["bad_id"] += 1
            kind = "badid"
        elif raw[0] == TOUCH_REPORT_ID:
            cnt["bad_len"] += 1
            kind = "badlen"
        if kind:
            return [self._note(kind, t, "unexpected report (%d bytes): %s" % (len(raw), bytes(raw).hex().upper()))]
        return []

    def flush(self, t):
        """Call periodically / at end of stream: closes false touches whose contact simply vanished."""
        ev = []
        for c in self.slots.values():
            if c.ghost and t - c.t > 120:
                ev.append(self._ghost_end(c, c.t, "no more reports"))
        return ev


# ---------------------------------------------------------------------------------------------
# Device discovery
# ---------------------------------------------------------------------------------------------

def hid_sys_name():
    """Name like 0018:04F3:31B9.0001 under /sys/bus/hid/devices, or None."""
    base = "/sys/bus/hid/devices"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return None
    for n in names:
        try:
            with open(os.path.join(base, n, "uevent")) as f:
                env = dict(l.rstrip("\n").split("=", 1) for l in f if "=" in l)
        except (OSError, ValueError):
            continue
        if env.get("HID_ID") == "0018:0000%04X:0000%04X" % (HID_VENDOR, HID_PRODUCT):
            return n
    return None


def find_hidraw():
    """Path of the hidraw node of the touchpad, or None."""
    n = hid_sys_name()
    if not n:
        return None
    d = os.path.join("/sys/bus/hid/devices", n, "hidraw")
    try:
        for entry in sorted(os.listdir(d)):
            if entry.startswith("hidraw"):
                return "/dev/" + entry
    except OSError:
        pass
    return None


def find_touchpad_event():
    """Path of the evdev node of the touchpad collection, or None."""
    n = hid_sys_name()
    if not n:
        return None
    d = os.path.join("/sys/bus/hid/devices", n, "input")
    try:
        inputs = sorted(os.listdir(d))
    except OSError:
        return None
    for i in inputs:
        try:
            with open(os.path.join(d, i, "name")) as f:
                name = f.read().strip()
        except OSError:
            continue
        if name.endswith("Touchpad"):
            try:
                for entry in sorted(os.listdir(os.path.join(d, i))):
                    if entry.startswith("event"):
                        return "/dev/input/" + entry
            except OSError:
                pass
    return None


def i2c_client_name():
    """I2C client like i2c-ASUE140D:00, or None."""
    try:
        for n in os.listdir("/sys/bus/i2c/devices"):
            if n.startswith("i2c-" + ACPI_HID):
                return n
    except OSError:
        pass
    return None


def sysfs_write(path, value):
    with open(path, "w") as f:
        f.write(value)


def driver_of(dev_path):
    try:
        return os.path.basename(os.readlink(os.path.join(dev_path, "driver")))
    except OSError:
        return None


# ---------------------------------------------------------------------------------------------
# Binary ring log: records are  type(1) t_us(8) len(2) payload
# ---------------------------------------------------------------------------------------------
REC_HDR = struct.Struct("<BQH")
T_HID = 0
T_EVDEV = 1
T_KERNEL = 2
T_LIBINPUT = 3
T_NOTE = 4
T_STATE = 5
EVDEV_EVENT = struct.Struct("<HHi")     # type, code, value: what is stored in the ring log
EVDEV_KERNEL = struct.Struct("<qqHHi")  # struct input_event on 64-bit: timeval, type, code, value (24 bytes)

MAGIC = b"TPGUARD1"


def pack_record(rtype, t_us, payload):
    return REC_HDR.pack(rtype, int(t_us), len(payload)) + payload


def iter_records(path):
    """Yields (type, t_us, payload) of a ring log; a path ending in .gz is read transparently."""
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rb") as f:
        head = f.readline()
        if not head.startswith(MAGIC):
            raise ValueError("%s: not a touchpad-guard log" % path)
        buf = b""
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            buf += chunk
            while len(buf) >= REC_HDR.size:
                rtype, t_us, ln = REC_HDR.unpack_from(buf)
                if len(buf) < REC_HDR.size + ln:
                    break
                yield rtype, t_us, buf[REC_HDR.size: REC_HDR.size + ln]
                buf = buf[REC_HDR.size + ln:]


def now_us():
    return int(time.monotonic() * 1000000)
