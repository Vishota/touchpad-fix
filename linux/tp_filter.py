#!/usr/bin/env python3
"""touchpad-filter: hand the desktop a clean copy of the ELAN touchpad.

The controller of this touchpad keeps reporting false touches at the edges of the pad (see tp_mt.py).
Nothing in software can stop it from doing so, but nothing forces the desktop to see them either.

What this process does:
  * it grabs the kernel's event node of the touchpad (EVIOCGRAB): from then on nobody else receives
    the kernel's events of that device;
  * it creates a virtual touchpad with uinput that has the same name, ids and axes as the original;
  * it reads the controller's raw reports from hidraw, runs them through tp_mt.MtState(filtered=True)
    and writes what that emits to the virtual device: real fingers only;
  * every frame it writes carries the time of the kernel frame it was made from, read from the grabbed
    node: the desktop sees the same timing as without the filter, however late this process runs.

If the process dies, the grab dies with it and the desktop sees the original device again, so the
touchpad never goes missing because of the filter. What is lost then is only the filtering.

Usage:  tp_filter.py                 run (as a systemd service)
        tp_filter.py replay LOG...   run the filter on recorded raw reports and print what it emits
"""
import collections
import errno
import fcntl
import os
import select
import signal
import struct
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tp_common as tp  # noqa: E402
import tp_mt  # noqa: E402

UINPUT = "/dev/uinput"
STATUS_DIR = "/run/touchpad-filter"          # the service's own RuntimeDirectory; touchpad-status reads it
STATUS = STATUS_DIR + "/status"
STATUS_EVERY_S = 5.0
CHECK_EVERY_S = 2.0
REOPEN_DELAY_S = 0.2

EV_SYN, EV_KEY, EV_REL, EV_ABS, EV_MSC, EV_SW = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
EV_LED, EV_SND = 0x11, 0x12
SYN_REPORT, SYN_DROPPED = 0x00, 0x03
EVENT = tp.EVDEV_KERNEL                     # struct input_event: sec, usec, type, code, value
KERNEL_TIME_MAX_AGE = 5.0                   # s; uinput refuses timestamps older than 10 s
NOW_MARGIN_S = 0.00005
SYN_WAIT_MS = 1                             # how long a made frame waits for its SYN_REPORT                      # "now" a little behind, so that the kernel never sees the future
SYN_KEEP = 4                                # kernel frame times kept for lookups by number


# ---- ioctl numbers, after <linux/uinput.h>, <linux/input.h> and <linux/hidraw.h> -----------
def _IOC(direction, kind, nr, size):
    return (direction << 30) | (size << 16) | (kind << 8) | nr


def _IO(kind, nr):
    return _IOC(0, kind, nr, 0)


def _IOR(kind, nr, size):
    return _IOC(2, kind, nr, size)


def _IOW(kind, nr, size):
    return _IOC(1, kind, nr, size)


_U, _E, _H = ord("U"), ord("E"), ord("H")
UI_DEV_CREATE = _IO(_U, 1)
UI_DEV_DESTROY = _IO(_U, 2)
UI_DEV_SETUP = _IOW(_U, 3, 92)              # struct uinput_setup: input_id, name[80], ff_effects_max
UI_ABS_SETUP = _IOW(_U, 4, 28)              # struct uinput_abs_setup: code, padding, input_absinfo
# UI_SET_*BIT and EVIOCGRAB are encoded as _IOW(..., int), but the kernel takes the argument as the value
# itself, not as a pointer: they are called with a plain integer. Everything else here takes a buffer.
UI_SET_EVBIT = _IOW(_U, 100, 4)
UI_SET_TYPEBIT = {EV_KEY: 101, EV_REL: 102, EV_ABS: 103, EV_MSC: 104, EV_LED: 105, EV_SND: 106, EV_SW: 109}
UI_SET_PROPBIT = _IOW(_U, 110, 4)
EVIOCGVERSION = _IOR(_E, 0x01, 4)
EVIOCGRAB = _IOW(_E, 0x90, 4)
EVIOCSCLOCKID = _IOW(_E, 0xA0, 4)           # a value too: the clock the events are read in
# hidraw: HIDIOCGFEATURE / HIDIOCSFEATURE, both _IOWR: the buffer carries the report id in and out
HIDIOCGFEATURE = lambda n: _IOC(3, _H, 0x07, n)
HIDIOCSFEATURE = lambda n: _IOC(3, _H, 0x06, n)
LATENCY_REPORT = 7         # feature "Latency Mode" of a Windows Precision Touchpad: 1 bit, then padding
CLOCK_MONOTONIC = 1                         # the clock of the times uinput is given
HIDIOCGRAWINFO = _IOR(_H, 0x03, 8)          # struct hidraw_devinfo; the kernel fills all 8 bytes, whatever the request says
ABSINFO = struct.Struct("<6i")              # value, minimum, maximum, fuzz, flat, resolution
INPUT_ID = struct.Struct("<4H")             # bustype, vendor, product, version


def ioctl(fd, request, arg=None, nbytes=0):
    """ioctl(2): arg is an int (a value) or bytes (a struct) handed to the kernel; with nbytes > 0 the
    kernel's reply buffer of that size is returned instead. Tests replace this function."""
    if not nbytes:
        fcntl.ioctl(fd, request, arg if arg is not None else 0)
        return None
    if isinstance(arg, (bytes, bytearray)):       # its bytes go to the kernel too (a report id to read)
        buf = bytearray(arg)
    else:
        buf = bytearray(nbytes)
    fcntl.ioctl(fd, request, buf)
    return bytes(buf)


def _read_bits(io, fd, request, nbytes):
    buf = io(fd, request, nbytes=nbytes)
    return [i for i in range(nbytes * 8) if buf[i >> 3] >> (i & 7) & 1]


def _bits(codes):
    """A bitmap as the kernel hands it out."""
    size = max(codes) // 8 + 1 if codes else 1
    buf = bytearray(size)
    for c in codes:
        buf[c >> 3] |= 1 << (c & 7)
    return bytes(buf)


class Capabilities(object):
    """What an input device is: name, ids, event types, buttons, axes and their ranges."""

    def __init__(self, fd, io=ioctl):
        self.io = io
        E = lambda nr, size: _IOC(2, _E, nr, size)       # EVIOCG* are all "read" ioctls
        self.evbits = [ev for ev in _read_bits(io, fd, E(0x20, 8), 8) if ev in (EV_SYN,) + tuple(UI_SET_TYPEBIT)]
        self.ids = INPUT_ID.unpack(io(fd, _IOR(_E, 0x02, INPUT_ID.size), nbytes=INPUT_ID.size))
        self.name = io(fd, E(0x06, 256), nbytes=256).split(b"\0", 1)[0].decode(errors="replace")
        self.props = _read_bits(io, fd, E(0x09, 8), 8)
        self.bits = {}
        for ev, nbytes in ((EV_KEY, 96), (EV_REL, 8), (EV_ABS, 8), (EV_MSC, 8), (EV_LED, 8), (EV_SND, 8),
                           (EV_SW, 8)):
            if ev in self.evbits:
                self.bits[ev] = _read_bits(io, fd, E(0x20 + ev, nbytes), nbytes)
        self.absinfo = {}
        for code in self.bits.get(EV_ABS, ()):
            self.absinfo[code] = ABSINFO.unpack(io(fd, _IOR(_E, 0x40 + code, ABSINFO.size), nbytes=ABSINFO.size))

    def describe(self):
        return "%r, bus 0x%02x vendor 0x%04x product 0x%04x, %d axes, %d keys" % (
            self.name, self.ids[0], self.ids[1], self.ids[2], len(self.absinfo), len(self.bits.get(EV_KEY, ())))


class Virtual(object):
    """A uinput device that looks like the one the capabilities were read from."""

    def __init__(self, caps, io=ioctl, path=UINPUT):
        fd = os.open(path, os.O_WRONLY | os.O_CLOEXEC)
        try:
            self._setup(fd, caps, io)
            io(fd, UI_DEV_CREATE)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        self.caps = caps
        self.io = io
        self.sysname = None         # "input23" under /sys/class/input, once the kernel has the device
        self.path = self._wait_for_node()

    @staticmethod
    def _setup(fd, caps, io):
        for ev in caps.evbits:
            if ev == EV_SYN:
                continue                    # every input device reports SYN; uinput sets it by itself
            io(fd, UI_SET_EVBIT, ev)
        for ev, codes in caps.bits.items():
            for code in codes:
                io(fd, _IOW(_U, UI_SET_TYPEBIT[ev], 4), code)
        for code, info in caps.absinfo.items():
            io(fd, UI_ABS_SETUP, struct.pack("<HH", code, 0) + ABSINFO.pack(*info))
        for prop in caps.props:
            io(fd, UI_SET_PROPBIT, prop)
        name = caps.name.encode()[:79]
        io(fd, UI_DEV_SETUP, INPUT_ID.pack(*caps.ids) + name.ljust(80, b"\0") + struct.pack("<I", 0))

    def _wait_for_node(self):
        """The event node udev creates for the device, or None if it does not show up."""
        sysname = self.io(self.fd, _IOC(2, _U, 44, 64), nbytes=64).split(b"\0", 1)[0].decode(errors="replace")
        if not sysname.startswith("input"):
            return None
        self.sysname = sysname
        base = os.path.join("/sys/class/input", sysname)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                for entry in sorted(os.listdir(base)):
                    if entry.startswith("event") and os.path.exists(os.path.join("/dev/input", entry)):
                        return "/dev/input/" + entry
            except OSError:
                pass
            time.sleep(0.02)
        return None

    def write(self, frames):
        """frames: [(t, events)] -- every event is written with the time t (monotonic seconds) of its frame.
        A zero time would make the kernel use the last time it was given, so there is always one."""
        out = []
        for (t, events) in frames:
            sec = int(t)
            usec = int(round((t - sec) * 1e6))
            if usec >= 1000000:
                sec, usec = sec + 1, 0
            out += [EVENT.pack(sec, usec, type_, code, value) for (type_, code, value) in events]
        os.write(self.fd, b"".join(out))

    def close(self):
        if self.fd >= 0:
            try:
                self.io(self.fd, UI_DEV_DESTROY)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = -1


def set_low_latency(fd, io=ioctl):
    """The touchpad's "Latency Mode" switch (a Precision Touchpad standard feature): 0 = normal latency
    (the controller saves power), 1 = low latency. The Windows driver sets it, the Linux one never does,
    and the controller comes up with 0. Returns the mode read back after setting it."""
    buf = bytearray([LATENCY_REPORT, 0, 0])
    io(fd, HIDIOCSFEATURE(len(buf)), bytes([LATENCY_REPORT, 1, 0]))
    got = io(fd, HIDIOCGFEATURE(len(buf)), bytearray([LATENCY_REPORT, 0, 0]), nbytes=len(buf))
    return got[1] & 1


def opened_by(path):
    """Command names of the processes that have this node open, by their file descriptors in /proc."""
    want = os.path.realpath(path)
    names = set()
    for pid in sorted(os.listdir("/proc")):
        if not pid.isdigit():
            continue
        fd_dir = os.path.join("/proc", pid, "fd")
        try:
            for fd in os.listdir(fd_dir):
                try:
                    link = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                if link != want and os.path.realpath(link) != want:
                    continue
                with open("/proc/%s/comm" % pid, encoding="utf-8", errors="replace") as f:
                    names.add(f.read().strip())
                break
        except OSError:
            continue
    return sorted(names)


class Stop(Exception):
    pass


class SourceLost(OSError):
    pass


class Filter(object):
    def __init__(self, verbose=True):
        self.verbose = verbose
        self.stop = False
        self.pending = []          # the frames waiting to be written to the virtual device
        self.other = 0             # reports of other collections (mouse, keyboard)
        self.virtual = None
        self.real_path = None
        self.started = time.time()
        self.state = None
        self.last_error = (None, 0.0)
        self.reader = []            # processes that had the virtual node open at the last look
        self.next_reader_check = 0.0
        # The kernel hands out a SYN_REPORT only for frames that changed something, so frames cannot be
        # paired with it by number (they drift apart while a finger rests still -- it made every frame
        # carry a time from the past). The kernel finishes its frame right after the report is queued
        # on hidraw, mostly before we are awake: a frame made while handling a report takes the time of
        # the newest SYN_REPORT read since the previous report; with none (the kernel's frame changed
        # nothing) it takes the moment itself. Which SYN is whose: one not used yet.
        self.made = []                     # frames made while the current report was handled: not yet stamped
        self.last_out_t = 0.0              # time of the last frame sent: times never go backwards (see _emit)
        self.syn_seq = 0                   # SYN_REPORTs read from the grabbed node so far
        self.syn_used = 0                  # ... and how many of them a frame has taken as its time
        self.syn_times = collections.deque(maxlen=SYN_KEEP)   # times of the last few: syn_times[i] is no. syn_seq - len + i
        self.evbuf = b""                   # a partially read input event
        self.feed_t = None                 # while a report is being fed: when it arrived
        # frames stamped with the kernel's time / with our own (no_syn: the kernel's frame changed nothing,
        # or we are late and it is already read), and how late the kernel's frames were handled
        self.latency = "unset"            # the controller's latency mode, see set_low_latency()
        self.latency_logged = None
        self.timing = dict(kernel_time=0, own_time=0, no_syn=0, drops=0,
                           late_sum=0.0, late_max=0.0, late_over_5ms=0, late_over_20ms=0, late_over_50ms=0)

    def log(self, text):
        if self.verbose:
            print(text, flush=True)

    def sink(self, events):
        """A frame of the filtered stream. Made while a report is handled, it waits for that report's
        SYN_REPORT (see stamp()); otherwise (a release after silence) it carries the moment itself."""
        if self.feed_t is not None:
            self.made.append(events)
        else:
            self._emit(time.monotonic() - NOW_MARGIN_S, events)
            self.timing["own_time"] += 1
            self.timing["no_syn"] += 1

    def _emit(self, t, events):
        """A frame goes out with time t -- never earlier than the frame before it: the kernel's time and
        our own differ a little, and a desktop does not expect time to run backwards."""
        t = max(t, self.last_out_t + 1e-6)
        self.last_out_t = t
        self.pending.append((t, events))

    def stamp(self, now):
        """Give the frames made from one report their time. Between two reports the kernel finishes no
        frame but this report's own, so a SYN_REPORT not used yet is its (the newest one, if several);
        it may have been read before the report itself or right after it. Without one -- the kernel's
        frame changed nothing, or we are late and it went into a backlog -- the frames take the moment.
        Returns how many got the kernel's time."""
        got = 0
        if self.made:
            t = None
            if self.syn_seq > self.syn_used:
                t = self.syn_times[-1]
                self.syn_used = self.syn_seq
                if not 0 <= now - t < KERNEL_TIME_MAX_AGE:
                    t = None                        # too old to be this report's frame
            if t is not None:
                got = len(self.made)
                self.timing["kernel_time"] += got
                self.timing["late_sum"] += now - t
                self.timing["late_max"] = max(self.timing["late_max"], now - t)
            else:
                t = now - NOW_MARGIN_S
                self.timing["own_time"] += len(self.made)
                self.timing["no_syn"] += len(self.made)
            for events in self.made:
                self._emit(t, events)
            self.made = []
        return got

    # ---- sources --------------------------------------------------------------------------
    @staticmethod
    def open_sources():
        """Opened hidraw node and grabbed event node of the touchpad, or None if it is not there."""
        hid_path, ev_path = tp.find_hidraw(), tp.find_touchpad_event()
        if not hid_path or not ev_path:
            return None
        hid_fd = os.open(hid_path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)   # RW: a feature report is set on it
        try:
            ev_fd = os.open(ev_path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                ioctl(ev_fd, EVIOCGRAB, 1)
                try:
                    # the kernel's frame times on the clock uinput is given (without it they are wall clock,
                    # and the frames just get the moment they are written)
                    ioctl(ev_fd, EVIOCSCLOCKID, struct.pack("i", CLOCK_MONOTONIC))    # this one takes a pointer
                except OSError:
                    pass
            except BaseException:
                os.close(ev_fd)
                raise
        except BaseException:
            os.close(hid_fd)
            raise
        return hid_fd, hid_path, ev_fd, ev_path

    # ---- the loop -------------------------------------------------------------------------
    def run(self):
        caps = self._wait_for_caps()
        self.virtual = Virtual(caps)
        nslots = caps.absinfo[tp_mt.ABS_MT_SLOT][2] + 1
        self.log("virtual touchpad %s: %s, %d slots" % (self.virtual.path, caps.describe(), nslots))
        self.reader = []
        self.state = tp_mt.MtState(nslots=nslots, absbits=frozenset(caps.absinfo), filtered=True, sink=self.sink)
        self.write_status("running")
        try:
            missing_logged = False
            while not self.stop:
                src = None
                try:
                    src = self.open_sources()
                    if src is None:
                        self.real_path = None
                        self.state.release_all()
                        self.flush()
                        if not missing_logged:
                            self.log("touchpad not found, waiting")
                            missing_logged = True
                        time.sleep(0.5)
                        continue
                    missing_logged = False
                    hid_fd, hid_path, ev_fd, ev_path = src
                    self.real_path = ev_path
                    self.log("grabbed %s, reading %s" % (ev_path, hid_path))
                    self._low_latency(hid_fd)
                    self.pump(hid_fd, ev_fd)
                except Stop:
                    raise
                except OSError as e:
                    self._log_error("%s: %s" % (self.real_path or "touchpad", e.strerror or str(e)))
                finally:
                    if src:
                        for fd in (src[0], src[2]):
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                    if src is not None and self.state is not None:
                        self.state.release_all()   # the source is gone: nothing is touching the pad
                        self.flush()
                        self.state.reset()
                        self.made = []
                        self.evbuf = b""
                        self.last_out_t = 0.0
                        self.syn_used = self.syn_seq
                if not self.stop:
                    time.sleep(REOPEN_DELAY_S)
        finally:
            if self.virtual is not None:
                self.virtual.close()
            self.log("stopped: the original touchpad is in charge again")

    def _low_latency(self, hid_fd):
        """Ask the controller for its low-latency mode (it forgets it at every re-init)."""
        try:
            self.latency = "low" if set_low_latency(hid_fd) else "normal"
            if self.latency != self.latency_logged:
                self.latency_logged = self.latency
                self.log("touchpad latency mode: %s" % self.latency)
        except OSError as e:
            self.latency = "error: %s" % (e.strerror or str(e))
            self._log_error("latency mode: %s" % self.latency)

    def _log_error(self, text):
        """A device that keeps dying would fill the journal: repeat an error at most every 30 s."""
        now = time.monotonic()
        last, t0 = self.last_error
        if last != text or now - t0 > 30:
            self.last_error = (text, now)
            self.log(text)

    def _wait_for_caps(self):
        """The axes of the real device are copied, so it has to be there once."""
        warned = False
        while True:
            ev_path = tp.find_touchpad_event()
            if ev_path:
                try:
                    fd = os.open(ev_path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                    try:
                        return Capabilities(fd)
                    finally:
                        os.close(fd)
                except OSError as e:
                    self.log("%s: %s" % (ev_path, e.strerror))
            if not warned:
                self.log("touchpad not found, waiting")
                warned = True
            if self.stop:
                raise Stop()
            time.sleep(0.5)

    def pump(self, hid_fd, ev_fd):
        poller = select.poll()
        poller.register(ev_fd, select.POLLIN)      # the kernel's frame is queued before the hidraw report
        poller.register(hid_fd, select.POLLIN)     # that completed it: in that order they are read
        self._wait_syn = select.poll()
        self._wait_syn.register(ev_fd, select.POLLIN)
        state = self.state
        next_status = time.monotonic()
        next_check = time.monotonic() + CHECK_EVERY_S
        while not self.stop:
            now = time.monotonic()
            timeout = 1000
            if state.active and state.last_t is not None:
                timeout = max(0, min(timeout, tp_mt.RELEASE_MS - (now * 1000.0 - state.last_t)))
            for fd, mode in poller.poll(timeout):
                try:
                    if fd == hid_fd:
                        data = os.read(hid_fd, 256)
                        if not data:
                            raise SourceLost(errno.ENODEV, "hidraw: end of stream")
                        # the kernel queues a report on hidraw just before it finishes the frame on the
                        # event node: take that frame's time first, so the report finds it
                        self._drain(ev_fd)
                        self.handle(data, time.monotonic())
                        self._drain(ev_fd)          # the kernel finished its frame while we handled the report
                        if self.made and self.syn_seq == self.syn_used:
                            self._wait_syn.poll(SYN_WAIT_MS)   # ... or is just about to (a silent frame never will)
                            self._drain(ev_fd)
                        self.stamp(time.monotonic())
                    else:
                        # the kernel's events go to us now: only their times are wanted
                        self._drain(ev_fd)
                except OSError as e:
                    if e.errno not in (errno.EAGAIN, errno.EINTR):
                        raise
            now_ms = time.monotonic() * 1000.0
            state.expire(now_ms)
            self.flush()
            now = time.monotonic()
            if now >= next_check:
                next_check = now + CHECK_EVERY_S
                self._check_sources(hid_fd, ev_fd)
                self._check_reader(now)
            if now >= next_status:
                next_status = now + STATUS_EVERY_S
                self.write_status("running")

    def _check_sources(self, hid_fd, ev_fd):
        """A re-initialised touchpad keeps its name: notice the new device behind the dead file handles."""
        ev_path = tp.find_touchpad_event()
        if ev_path is not None and ev_path != self.real_path:
            raise SourceLost(errno.ENODEV, "touchpad re-enumerated as %s" % ev_path)
        for fd, request, size, what in ((ev_fd, EVIOCGVERSION, 4, "evdev"), (hid_fd, HIDIOCGRAWINFO, 8, "hidraw")):
            try:
                ioctl(fd, request, nbytes=size)
            except OSError:
                raise SourceLost(errno.ENODEV, "%s: device removed" % what)

    def handle(self, data, now):
        """One raw report from hidraw; now: monotonic seconds, read right after it arrived."""
        t = tp.decode_touch(data)
        if t is None:
            self.other += 1
            return
        self.feed_t = now
        try:
            self.state.feed(t, now * 1000.0)
        finally:
            self.feed_t = None

    def _drain(self, ev_fd):
        """Everything the grabbed node has queued, right now."""
        while True:
            try:
                data = os.read(ev_fd, 65536)
            except OSError as e:
                if e.errno != errno.EAGAIN:
                    raise
                return
            if not data:
                raise SourceLost(errno.ENODEV, "evdev: end of stream")
            self.take_kernel_events(data)

    def take_kernel_events(self, data):
        """Events read from the grabbed node: each SYN_REPORT carries the time of one kernel frame.
        SYN_DROPPED (the node's buffer overflowed) only counts: nothing is paired by number any more."""
        buf = self.evbuf + data
        n = len(buf) // EVENT.size
        self.evbuf = buf[n * EVENT.size:]
        for i in range(n):
            sec, usec, type_, code, _ = EVENT.unpack_from(buf, i * EVENT.size)
            if type_ != EV_SYN:
                continue
            if code == SYN_DROPPED:
                self.timing["drops"] += 1
            elif code == SYN_REPORT:
                self.syn_seq += 1
                self.syn_times.append(sec + usec * 1e-6)

    def flush(self):
        pending, self.pending = self.pending, []
        if pending:
            self.virtual.write(pending)

    def _check_reader(self, now):
        """Once a minute: is anybody reading the virtual pad? (the compositor, after a login)"""
        if self.virtual is None or not self.virtual.path or now < self.next_reader_check:
            return
        self.next_reader_check = now + 60.0
        reader = opened_by(self.virtual.path)
        if reader != self.reader:
            self.log("virtual device is read by %s" % (", ".join(sorted(set(reader))) or "nobody yet"))
        self.reader = reader

    def write_status(self, state_):
        """For touchpad-status. The status file is a courtesy: failing to write it must not stop the filter."""
        try:
            os.makedirs(STATUS_DIR, 0o755, exist_ok=True)
            tmp = STATUS + ".tmp"
            with open(tmp, "w") as f:
                f.write("state=%s\npid=%d\nvirtual=%s\nreal=%s\nstarted=%.3f\nupdated=%.3f\nother=%d\n" % (
                    state_, os.getpid(), self.virtual.path if self.virtual and self.virtual.path else "",
                    self.real_path or "", self.started, time.time(), self.other))
                if self.state is not None:
                    for k, v in sorted(self.state.stats.items()):
                        f.write("%s=%d\n" % (k, v))
                f.write("reader=%s\n" % ",".join(sorted(set(self.reader))))
                for k in ("kernel_time", "own_time", "no_syn", "drops", "late_over_5ms", "late_over_20ms", "late_over_50ms"):
                    f.write("%s=%d\n" % (k, self.timing[k]))
                f.write("latency_mode=%s\n" % self.latency)
                f.write("late_avg_ms=%.2f\nlate_max_ms=%.1f\n" % (
                    1000.0 * self.timing["late_sum"] / max(1, self.timing["kernel_time"]), 1000.0 * self.timing["late_max"]))
            os.chmod(tmp, 0o644)
            os.rename(tmp, STATUS)
        except OSError as e:
            self._log_error("status file: %s" % (e.strerror or str(e)))


def replay(paths, verbose=True):
    """Run the filter on recorded reports (ring logs); returns the list of emitted frames."""
    state = tp_mt.MtState(filtered=True)
    frames = []
    state.sink = frames.append
    n = 0
    for path in paths:
        for (rtype, t_us, payload) in tp.iter_records(path):
            if rtype != tp.T_HID or payload[0] != tp.TOUCH_REPORT_ID:
                continue
            t_ms = t_us / 1000.0
            state.expire(t_ms)
            state.feed(tp.decode_touch(payload), t_ms)
            n += 1
    if state.last_t is not None:
        state.expire(state.last_t + tp_mt.RELEASE_MS + 1)
    if verbose:
        print("%d reports -> %d frames with events; %s" % (n, len(frames), state.stats))
    return frames


def main(argv):
    if len(argv) >= 2 and argv[0] == "replay":
        replay(argv[1:])
        return 0
    if argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    flt = Filter()

    def on_signal(signum, frame):
        flt.stop = True
        raise Stop()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    flt.write_status("starting")
    state_ = "stopped"                  # also on SIGTERM: the desktop is told what it is looking at
    try:
        flt.run()
    except Stop:
        pass
    except (OSError, ValueError) as e:
        print("touchpad-filter: %s" % e, flush=True)
        state_ = "failed"
    if flt.virtual is not None:
        flt.write_status(state_)
    return 0 if state_ != "failed" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
