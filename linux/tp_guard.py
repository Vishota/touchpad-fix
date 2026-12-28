#!/usr/bin/env python3
"""touchpad-guard: logs the raw reports of the ELAN touchpad, counts the controller's false
touches and can re-initialise the touchpad on demand. The everyday fix is the separate
touchpad-filter (tp_filter.py), which hides the false touches from the desktop.

Subcommands:
  daemon            run as a system service (root): ring log, event log, command FIFO
  reinit [N]        user side: ask the daemon to re-initialise the touchpad (level 1..3);
                    without N the level escalates when pressed again within 2 minutes
  status            show the daemon's counters, the filter's state and the last anomalies
  dump [REASON]     write the recent report trace to the event log
  selftest          run the built-in tests (decoder, detector, slot machine, filter)

Re-init levels (plain sysfs bind/unbind operations, nothing is installed or removed):
  1  rebind hid-multitouch on the touchpad's HID device      (HID reset, fresh input nodes, ~0.5 s)
  2  rebind i2c-hid-acpi on the touchpad's I2C client         (power cycle of the HID interface, ~1.5 s)
  3  rebind the DesignWare I2C controller the touchpad is on  (closest to a reboot, ~2 s)

"daemon --source FILE --run-dir DIR --log-dir DIR" runs the same code as a normal user for tests,
replaying a recorded log through the pipeline instead of reading the device.
"""

import argparse
import collections
import errno
import json
import os
import select
import signal
import stat
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True      # leave no __pycache__ behind in /usr/local/lib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tp_common as tp  # noqa: E402

DEFAULT_RUN_DIR = "/run/touchpad-guard"
FILTER_STATUS = "/run/touchpad-filter/status"      # written by touchpad-filter.service (its own RuntimeDirectory)
DEFAULT_LOG_DIR = "/var/log/touchpad-guard"
RING_MAX = 8 * 1024 * 1024
RING_KEEP = 6
SUMMARY_PERIOD = 300
STATUS_PERIOD = 1.0
REINIT_MIN_GAP = 2           # a request right after the previous re-init finished is a double press
ESCALATE_WINDOW = 120       # a re-init asked within this many seconds goes one level deeper
POST_CHECK_DELAY = 25       # seconds after a re-init to report whether anomalies came back
LEVEL_NAMES = {1: "перезапуск драйвера тачпада",
               2: "переинициализация тачпада",
               3: "перезапуск I2C-контроллера тачпада"}

HID_DRIVER = "hid-multitouch"
I2C_HID_DRIVER = "i2c_hid_acpi"
CTRL_DRIVER = "i2c_designware"

JOURNAL_MATCH = (r"i2c[-_]hid|i2c[-_]designware|hid-multitouch|hid-generic 0018|0018:04F3|ASUE140D|AMDI0010"
                 r"|i2c i2c-0:|PM: suspend (entry|exit)|Libinput:.*Touchpad")
GONE_ERRNOS = (errno.ENODEV, errno.EIO, errno.ENXIO)


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------

def wall_str(t=None):
    t = time.time() if t is None else t
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + ".%03d" % (int(t * 1000) % 1000)


def clock_str(ms):
    ms = int(ms)
    return "%02d:%02d:%02d.%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def find_controller():
    """Platform device name of the I2C controller the touchpad hangs on (e.g. AMDI0010:00)."""
    client = tp.i2c_client_name()
    if not client:
        return None
    try:
        parts = os.path.realpath(os.path.join("/sys/bus/i2c/devices", client)).split("/")
        return parts[parts.index("platform") + 1]
    except (OSError, ValueError, IndexError):
        return None


def controller_children(ctrl):
    """I2C clients sitting on the controller besides the touchpad itself."""
    touchpad = tp.i2c_client_name()
    names = []
    if ctrl:
        try:
            for entry in os.listdir("/sys/devices/platform/" + ctrl):
                if not entry.startswith("i2c-"):
                    continue
                for client in os.listdir("/sys/devices/platform/" + ctrl + "/" + entry):
                    if client.startswith("i2c-") and ":" in client and client != touchpad:
                        names.append(client)
        except OSError:
            pass
    return sorted(names)


def touchpad_ready():
    """True when the touchpad's HID device exists, is bound to hid-multitouch and has its input node."""
    hid = tp.hid_sys_name()
    if not hid or tp.find_touchpad_event() is None:
        return False
    return tp.driver_of("/sys/bus/hid/devices/" + hid) == HID_DRIVER


def plan_reinit(level):
    """The sysfs writes a re-init level consists of, for display: [(path, value, pause_after_seconds), ...].
    After an unbind the device may be re-enumerated under a new name, so the bind step re-discovers it
    (shown here as the name found right now)."""
    hid, client, ctrl = tp.hid_sys_name(), tp.i2c_client_name(), find_controller()
    if level == 1:
        d = "/sys/bus/hid/drivers/" + HID_DRIVER
        return [(d + "/unbind", hid, 0.5), (d + "/bind", hid, 0.0)]
    if level == 2:
        d = "/sys/bus/i2c/drivers/" + I2C_HID_DRIVER
        return [(d + "/unbind", client, 1.0), (d + "/bind", client, 0.0)]
    d = "/sys/bus/platform/drivers/" + CTRL_DRIVER
    return [(d + "/unbind", ctrl, 1.0), (d + "/bind", ctrl, 0.0)]


def kernel_release():
    try:
        with open("/proc/sys/kernel/osrelease") as f:
            return f.read().strip()
    except OSError:
        return "?"


def has_100khz_quirk():
    """Whether the running kernel forces ASUE140D to 100 kHz (upstream commit 249fa862deccee0d, v7.4).
    Returns None when it cannot tell."""
    try:
        out = subprocess.run(["journalctl", "-k", "-b", "--no-pager", "-q"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=30).stdout.decode("utf-8", "replace")
    except Exception:
        return None
    return "forcing it to 100000" in out


class Ring(object):
    """Append-only binary log with size-based rotation (raw.bin, raw.1, raw.2 ...)."""

    def __init__(self, logdir, max_bytes, keep):
        self.path = os.path.join(logdir, "raw.bin")
        self.max_bytes = max_bytes
        self.keep = keep
        self.lock = threading.Lock()
        self.f = open(self.path, "ab", buffering=0)
        if self.f.tell() == 0:
            self._header("")

    def _header(self, extra):
        self.f.write(tp.MAGIC + (" start=%s kernel=%s hid=%s%s\n" % (
            wall_str(), kernel_release(), tp.hid_sys_name(), extra)).encode())

    def write(self, rtype, payload, t_us=None):
        rec = tp.pack_record(rtype, tp.now_us() if t_us is None else t_us, payload)
        with self.lock:
            if self.f.tell() >= self.max_bytes:
                self._rotate_locked()
            self.f.write(rec)

    def close(self):
        with self.lock:
            self.f.close()

    def _rotate_locked(self):
        self.f.close()
        for i in range(self.keep - 1, 0, -1):
            src = "%s.%d" % (self.path, i)
            if os.path.exists(src):
                try:
                    os.replace(src, "%s.%d" % (self.path, i + 1))
                except OSError:
                    pass
        try:
            os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        self.f = open(self.path, "ab", buffering=0)
        self._header(" (rotated)")


# ---------------------------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------------------------

class Guard(object):
    def __init__(self, run_dir, log_dir, source=None, no_evdev=False, no_journal=False, ring_max=RING_MAX):
        self.run_dir = run_dir
        self.log_dir = log_dir
        self.source = source
        self.no_evdev = no_evdev
        self.no_journal = no_journal
        self.stop = threading.Event()
        self.lock = threading.RLock()       # guards the tracker and the counters
        self.ev_lock = threading.Lock()     # guards the event log
        self.tracker = tp.Tracker()
        self.last_down = -1e9               # monotonic seconds
        self.anomaly_total = 0
        self.anomaly_kinds = collections.Counter()
        self.window_counts = None
        self.window_anoms = 0
        self.last_anomaly = None
        self.reinit_seq = 0
        self.reinit_last = 0.0
        self.reinit_level = 0
        self.reinit_result = "none"
        self.reinit_detail = ""
        self.post_check_at = None
        self.post_check_counts = None
        self.cmds = collections.deque()
        self.cmd_cond = threading.Condition()
        self.started = time.time()
        self.nodes = {}
        self.kernel_quirk = None
        self._trace_written = 0.0
        self._last_status_error = (None, 0.0)
        os.makedirs(run_dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)
        self.fifo = os.path.join(run_dir, "cmd")
        self.status_path = os.path.join(run_dir, "status")
        self.events_path = os.path.join(log_dir, "events.log")
        self.ring = Ring(log_dir, ring_max, RING_KEEP)

    # ---- event log ---------------------------------------------------------------------------
    def event(self, kind, text, anoms=None):
        with self.ev_lock:
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.write("%s %-8s %s\n" % (wall_str(), kind, text))
                if not anoms:
                    return
                for a in anoms:
                    f.write("           %s ANOMALY  %s\n" % (clock_str(a["t"]), a["text"]))
                if time.monotonic() - self._trace_written > 2.0:
                    self._trace_written = time.monotonic()
                    for (tt, r, tag) in anoms[0]["trace"][-40:]:
                        f.write("           %s %s%s\n" % (clock_str(tt), r.fmt(), "  <<" + tag if tag else ""))

    def note(self, text):
        self.ring.write(tp.T_NOTE, text.encode())
        self.event("NOTE", text)

    # ---- report pipeline (only the feeding thread touches the tracker) -----------------------
    def _take(self, anoms):
        if not anoms:
            return
        with self.lock:
            self.anomaly_total += len(anoms)
            self.window_anoms += len(anoms)
            for a in anoms:
                self.anomaly_kinds[a["kind"]] += 1
                self.last_anomaly = dict(kind=a["kind"], text=a["text"], wall=time.time())
        self.event("ANOMALY", "%d anomal%s" % (len(anoms), "y" if len(anoms) == 1 else "ies"), anoms)
        for a in anoms:
            self.ring.write(tp.T_NOTE, ("anomaly %s: %s" % (a["kind"], a["text"])).encode())

    def on_report(self, t_us, raw):
        with self.lock:
            anoms = self.tracker.feed_raw(t_us / 1000.0, raw)
        self._take(anoms)
        self.ring.write(tp.T_HID, raw, t_us)
        if raw[0] == tp.TOUCH_REPORT_ID and len(raw) == tp.TOUCH_REPORT_LEN and (raw[1] & 0x03) == 0x03:
            self.last_down = time.monotonic()     # tip switch and "touch valid": something presses the pad

    def flush(self):
        with self.lock:
            anoms = self.tracker.flush(time.monotonic() * 1000.0)
        self._take(anoms)

    # ---- hidraw reader -------------------------------------------------------------------------
    def hidraw_loop(self):
        while not self.stop.is_set():
            try:
                self._hidraw_once()
            except Exception as e:          # the reader must never die
                self.note("hidraw reader: %r; retrying in 2 s" % (e,))
                self.stop.wait(2)

    def _hidraw_once(self):
        path = tp.find_hidraw()
        if not path:
            self.nodes["hidraw"] = None
            self.stop.wait(1)
            return
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            self.nodes["hidraw"] = None
            self.note("cannot open %s: %s; retrying" % (path, e.strerror))
            self.stop.wait(5)
            return
        try:
            self.nodes["hidraw"] = path
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            while not self.stop.is_set():
                if not poller.poll(1000):
                    continue
                try:
                    data = os.read(fd, 4096)
                except OSError as e:
                    if e.errno == errno.EAGAIN:
                        continue
                    if e.errno in GONE_ERRNOS:
                        break               # the device was re-created (re-init)
                    raise
                if not data:
                    break
                self.on_report(tp.now_us(), data)
        finally:
            os.close(fd)
            self.nodes["hidraw"] = None

    def source_loop(self):
        """Test mode: replay a recorded log through the pipeline at real-time speed."""
        import tp_replay
        records, kind = [], None
        for reader in (tp_replay.read_windows_text, tp_replay.read_binary):
            try:
                records, kind = reader(self.source)
            except (OSError, ValueError) as e:
                self.note("source %s: %s" % (self.source, e))
                return
            if records:
                break
        if not records:
            self.note("source %s: nothing to replay" % self.source)
            return
        self.note("source: %s [%s]" % (self.source, kind))
        self.nodes["hidraw"] = "replay"
        base = time.monotonic()
        t0 = records[0][0] / 1000.0
        for (t_ms, raw) in records:
            if self.stop.is_set():
                return
            delay = base + t_ms / 1000.0 - t0 - time.monotonic()
            if delay > 0:
                self.stop.wait(delay)
            self.on_report(tp.now_us(), raw)
        self.flush()
        self.note("source %s: replay finished, %d reports" % (self.source, len(records)))
        self.stop.set()

    # ---- evdev reader (what the rest of the stack sees) ---------------------------------------
    def evdev_loop(self):
        """Records what the kernel made of the reports: the evdev events of the touchpad node."""
        stride = tp.EVDEV_KERNEL.size
        while not self.stop.is_set():
            path = tp.find_touchpad_event()
            if not path:
                self.nodes["evdev"] = None
                self.stop.wait(1)
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as e:
                self.nodes["evdev"] = None
                self.note("cannot open %s: %s; evdev logging off until it opens" % (path, e.strerror))
                self.stop.wait(30)
                continue
            try:
                self.nodes["evdev"] = path
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                while not self.stop.is_set():
                    if not poller.poll(1000):
                        continue
                    try:
                        data = os.read(fd, 4096)
                    except OSError as e:
                        if e.errno == errno.EAGAIN:
                            continue
                        if e.errno in GONE_ERRNOS:
                            break
                        raise
                    if not data:
                        break
                    n = len(data) - len(data) % stride
                    payload = b"".join(tp.EVDEV_EVENT.pack(*tp.EVDEV_KERNEL.unpack_from(data, off)[2:])
                                       for off in range(0, n, stride))
                    if payload:
                        self.ring.write(tp.T_EVDEV, payload)
            except OSError as e:
                self.note("evdev reader: %s" % e)
            finally:
                os.close(fd)
                self.nodes["evdev"] = None

    # ---- journal tail (kernel messages, libinput complaints) ----------------------------------
    def journal_loop(self):
        """Follows the journal with journalctl; the pipe is polled so that stop is noticed and the
        child is never left behind."""
        use_match = True
        while not self.stop.is_set():
            cmd = ["journalctl", "-f", "-n", "0", "-o", "json", "--no-pager", "-q"]
            if use_match:
                cmd += ["-g", JOURNAL_MATCH]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as e:
                self.note("cannot start journalctl: %s" % e)
                return
            code = None
            try:
                fd = proc.stdout.fileno()
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                buf = b""
                while not self.stop.is_set():
                    if not poller.poll(500):
                        continue
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        self._journal_line(line, use_match)
                code = proc.poll()
                if code is not None:
                    proc.wait()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            if self.stop.is_set():
                return
            if code is None or code == 0:
                use_match = use_match        # journal rotated or emptied: simply start over
            elif use_match:
                use_match = False            # -g unsupported here: once more without the match
                continue
            self.stop.wait(2)

    def _journal_line(self, line, filtered):
        try:
            ent = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        msg = ent.get("MESSAGE")
        if isinstance(msg, list):
            msg = bytes(msg).decode("utf-8", "replace")
        if not msg:
            return
        if not filtered and not any(s in msg for s in ("i2c", "hid", "ASUE140D", "AMDI0010", "Libinput", "PM: suspend")):
            return
        msg = msg.strip()
        if ent.get("_TRANSPORT") == "kernel":
            rtype, kind = tp.T_KERNEL, "KERNEL"
        elif "Libinput" in msg:
            rtype, kind = tp.T_LIBINPUT, "LIBINPUT"
        else:
            rtype, kind = tp.T_NOTE, "LOG"
        try:
            t_us = int(ent["__MONOTONIC_TIMESTAMP"])
        except (KeyError, ValueError):
            t_us = tp.now_us()
        self.ring.write(rtype, msg.encode("utf-8"), t_us)
        self.event(kind, msg)

    # ---- FIFO commands -------------------------------------------------------------------------
    def fifo_loop(self):
        while not self.stop.is_set():
            fd = None
            try:
                try:
                    if not stat.S_ISFIFO(os.stat(self.fifo).st_mode):
                        os.unlink(self.fifo)
                except OSError:
                    pass
                try:
                    os.mkfifo(self.fifo, 0o666)
                except FileExistsError:
                    pass
                try:
                    os.chmod(self.fifo, 0o666)   # any local user may ask for a re-init; umask must not interfere
                except OSError:
                    pass
                fd = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                buf = b""
                while not self.stop.is_set():
                    if not poller.poll(500):
                        continue
                    data = os.read(fd, 4096)
                    if not data:
                        break               # every writer closed: reopen to see the next one
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.decode("utf-8", "replace").strip()
                        if line:
                            with self.cmd_cond:
                                self.cmds.append(line)
                                self.cmd_cond.notify_all()
            except Exception as e:
                self.note("fifo: %r" % (e,))
                self.stop.wait(1)
            finally:
                if fd is not None:
                    os.close(fd)

    # ---- main thread ---------------------------------------------------------------------------
    def summary(self):
        with self.lock:
            c = dict(self.tracker.counts)
            kinds = ", ".join("%s=%d" % kv for kv in sorted(self.anomaly_kinds.items())) or "none"
            base = self.window_counts or dict((k, 0) for k in c)
            pressed = max(1, c["touches"] + c["false_touches"])
            reports = max(1, c["reports"])
            line = ("reports=%d touches=%d lifts=%d | window: reports=%d touches=%d false_touches=%d hover=%d anomalies=%d"
                    " | total: false_touches=%d (%.2f%% of pressed) edge_hover=%.1f%% of reports"
                    " f9bit6=%.1f%% a30=%.1f%% max_step=%d odd_scan=%d bad_len=%d bad_id=%d"
                    " | anomalies=%d (%s) | hidraw=%s evdev=%s | filter=%s"
                    % (c["reports"], c["touches"], c["lifts"], c["reports"] - base.get("reports", 0),
                       c["touches"] - base.get("touches", 0), c["false_touches"] - base.get("false_touches", 0),
                       c["hover"] - base.get("hover", 0), self.window_anoms,
                       c["false_touches"], 100.0 * c["false_touches"] / pressed, 100.0 * c["edge_hover"] / reports,
                       100.0 * c["f9bit6"] / pressed, 100.0 * c["a30"] / pressed,
                       c["max_step"], c["scan_odd"], c["bad_len"], c["bad_id"],
                       self.anomaly_total, kinds, self.nodes.get("hidraw"), self.nodes.get("evdev"),
                       filter_state(verbose=False)[0]))
            self.window_counts = c
            self.window_anoms = 0
        self.ring.write(tp.T_STATE, json.dumps(c).encode())
        self.event("SUMMARY", line)

    def write_status(self):
        with self.lock:
            c = dict(self.tracker.counts)
            last_anom = dict(self.last_anomaly or {})
        pressed = max(1, c["touches"] + c["false_touches"])
        flt, flt_detail = filter_state()
        st = {
            "heartbeat": "%.3f" % time.time(),
            "started": "%.3f" % self.started,
            "reports": c["reports"], "touches": c["touches"], "hover": c["hover"], "lifts": c["lifts"],
            "false_touches": c["false_touches"], "false_pct": "%.2f" % (100.0 * c["false_touches"] / pressed),
            "edge_hover": c["edge_hover"],
            "filter": flt, "filter_detail": flt_detail,
            "max_step": c["max_step"], "odd_scan": c["scan_odd"], "bad_len": c["bad_len"], "bad_id": c["bad_id"],
            "anomalies": self.anomaly_total,
            "anomaly_kinds": ",".join("%s:%d" % kv for kv in sorted(self.anomaly_kinds.items())),
            "last_anomaly": last_anom.get("text", ""), "last_anomaly_wall": "%.0f" % last_anom.get("wall", 0),
            "hidraw": self.nodes.get("hidraw") or "-", "evdev": self.nodes.get("evdev") or "-",
            "reinit_seq": self.reinit_seq, "reinit_level": self.reinit_level, "reinit_result": self.reinit_result,
            "reinit_detail": self.reinit_detail, "reinit_last": "%.3f" % self.reinit_last,
            "kernel": kernel_release(),
            "quirk_100khz": "-" if self.kernel_quirk is None else ("yes" if self.kernel_quirk else "no"),
        }
        # The status file is a courtesy for the clients: losing it must never take the daemon (and its
        # journal) down -- it did once, when another unit's cleanup removed the run directory.
        tmp = self.status_path + ".tmp"
        try:
            os.makedirs(self.run_dir, 0o755, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                for k in sorted(st):
                    f.write("%s=%s\n" % (k, st[k]))
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.status_path)
        except OSError as e:
            self._status_error(e)

    def _status_error(self, e):
        now = time.monotonic()
        text = "status file: %s" % (e.strerror or str(e))
        if text != self._last_status_error[0] or now - self._last_status_error[1] > 60:
            self._last_status_error = (text, now)
            self.event("ERROR", "%s; the daemon goes on, touchpad-status may be stale" % text)

    # ---- re-init --------------------------------------------------------------------------------
    def do_reinit(self, level, force, source):
        t0 = time.monotonic()
        level = max(1, min(3, int(level)))
        self.reinit_seq += 1
        self.reinit_level = level
        self.reinit_result = "running"
        self.reinit_detail = ""
        self.post_check_at = None
        self.write_status()
        self.event("REINIT", "level %d requested (%s, force=%s); hid=%s client=%s controller=%s"
                   % (level, source, force, tp.hid_sys_name(), tp.i2c_client_name(), find_controller()))
        if not force:
            self._wait_idle()
        if level == 3:
            others = controller_children(find_controller())
            if others:
                self.event("REINIT", "level 3 skipped: the controller also hosts %s -> level 2" % ", ".join(others))
                level = 2
        ok = False
        try:
            self._reinit_sysfs(level)
            ok = self._wait_back(25)
            if not ok and level < 2:
                self.event("REINIT", "touchpad did not come back -> escalating to level %d" % (level + 1))
                self._reinit_sysfs(level + 1)
                ok = self._wait_back(25)
        except OSError as e:
            self.reinit_detail = "%s: %s" % (e.filename, e.strerror)
        if ok:
            self.reinit_result = "OK"
            self.reinit_detail = "уровень %d, %.1f с, тачпад вернулся" % (level, time.monotonic() - t0)
        else:
            self.reinit_result = "FAILED"
            self.reinit_detail = self.reinit_detail or ("уровень %d: тачпад не вернулся" % level)
        self.reinit_last = time.time()
        self.event("REINIT", "%s: %s" % (self.reinit_result, self.reinit_detail))
        if ok:
            with self.lock:
                self.post_check_counts = (self.anomaly_total, self.tracker.counts["false_touches"],
                                          self.tracker.counts["hover"])
            self.post_check_at = time.monotonic() + POST_CHECK_DELAY
        self.write_status()
        return ok

    def _wait_idle(self):
        """Like the Windows tool: do not re-initialise the controller under a finger. Give the user up to
        2.5 s to lift the finger, then up to 5 s more for the touchpad to have been untouched for 1.5 s.
        A controller that keeps reporting false touches makes the wait time out, which is intended."""
        for (limit, idle) in ((2.5, 0.3), (5.0, 1.5)):
            deadline = time.monotonic() + limit
            while time.monotonic() < deadline and time.monotonic() - self.last_down < idle:
                self.write_status()
                time.sleep(0.1)
        idle = time.monotonic() - self.last_down
        self.event("REINIT", "touchpad untouched for %s" % ("%.1f s" % idle if idle < 1e6 else "the whole uptime of the daemon"))

    def _reinit_sysfs(self, level):
        if level == 1:
            d = "/sys/bus/hid/drivers/" + HID_DRIVER
            self._sysfs_step(d + "/unbind", tp.hid_sys_name(), 0.5)
            self._sysfs_step(d + "/bind", tp.hid_sys_name())
        elif level == 2:
            d = "/sys/bus/i2c/drivers/" + I2C_HID_DRIVER
            self._sysfs_step(d + "/unbind", tp.i2c_client_name(), 1.0)
            self._sysfs_step(d + "/bind", tp.i2c_client_name())
        else:
            # The controller is found through the touchpad, and the touchpad is gone while the
            # controller is unbound: its name has to be taken down first. (Once it was looked up
            # again after the unbind, the bind step found nothing, and the touchpad stayed dead.)
            ctrl = find_controller()
            d = "/sys/bus/platform/drivers/" + CTRL_DRIVER
            self._sysfs_step(d + "/unbind", ctrl, 1.5)
            self._sysfs_step(d + "/bind", ctrl)
            self._bind_touchpad_driver()

    def _sysfs_step(self, path, value, pause=0.0):
        if not value:
            raise OSError(errno.ENOENT, "touchpad device not found in sysfs", path)
        self.event("REINIT", "echo '%s' > %s" % (value, path))
        tp.sysfs_write(path, value)
        if pause:
            time.sleep(pause)

    def _bind_touchpad_driver(self, timeout=6.0):
        """After the controller restarted, the touchpad's driver may have failed to attach on the first
        try (a transaction on the bus is lost while the controller wakes up): attach it by hand."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.stop.is_set():
            client = tp.i2c_client_name()
            if client:
                try:
                    bound = os.path.realpath(os.path.join("/sys/bus/i2c/devices", client, "driver"))
                    if os.path.basename(bound) == I2C_HID_DRIVER:
                        return
                except OSError:
                    pass
                try:
                    tp.sysfs_write("/sys/bus/i2c/drivers/" + I2C_HID_DRIVER + "/bind", client)
                    self.event("REINIT", "touchpad driver attached by hand: %s" % client)
                    return
                except OSError as e:
                    pass
            time.sleep(0.3)

    def _wait_back(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.write_status()
            if touchpad_ready():
                return True
            time.sleep(0.25)
        return touchpad_ready()

    def handle_command(self, line):
        parts = line.split()
        verb = parts[0].lower()
        if verb == "reinit":
            level, force = 2, False
            for p in parts[1:]:
                if p.isdigit():
                    level = int(p)
                elif p == "force":
                    force = True
            if self.reinit_last and time.time() - self.reinit_last < REINIT_MIN_GAP:
                # the previous re-init has just finished: most likely a double key press
                self.event("REINIT", "ignored: the previous re-init finished %.1f s ago" % (time.time() - self.reinit_last))
                self.reinit_seq += 1                 # so that the caller gets an answer instead of waiting
                self.reinit_result = "IGNORED"
                self.reinit_detail = "слишком скоро после предыдущего сброса"
                self.write_status()
                return
            self.do_reinit(level, force, "user")
        elif verb == "dump":
            with self.lock:
                trace = list(self.tracker.trace[-120:])
                c = dict(self.tracker.counts)
            self.event("DUMP", "reason: %s; %s" % (" ".join(parts[1:]) or "manual",
                                                    ", ".join("%s=%d" % kv for kv in sorted(c.items()))))
            with self.ev_lock:
                with open(self.events_path, "a", encoding="utf-8") as f:
                    for (tt, r, tag) in trace:
                        f.write("           %s %s%s\n" % (clock_str(tt), r.fmt(), "  <<" + tag if tag else ""))
        elif verb == "stop":
            self.stop.set()
        else:
            self.event("NOTE", "unknown command: %r" % line)

    # ---- main loop ------------------------------------------------------------------------------
    def run(self):
        self.note("touchpad-guard started (pid %d, kernel %s, run dir %s, log dir %s)"
                  % (os.getpid(), kernel_release(), self.run_dir, self.log_dir))
        self.kernel_quirk = has_100khz_quirk()
        if self.kernel_quirk is False:
            self.event("NOTE", "this kernel does not force the touchpad's I2C bus to 100 kHz (upstream does so for ASUE140D "
                               "since 7.4): ELAN touchpads are known to lag and to produce touch jumps at the DSDT's 400 kHz")
        self.write_status()
        threads = []
        if self.source:
            threads.append(threading.Thread(target=self.source_loop, name="source", daemon=True))
        else:
            threads.append(threading.Thread(target=self.hidraw_loop, name="hidraw", daemon=True))
            if not self.no_evdev:
                threads.append(threading.Thread(target=self.evdev_loop, name="evdev", daemon=True))
        if not self.no_journal:
            threads.append(threading.Thread(target=self.journal_loop, name="journal", daemon=True))
        threads.append(threading.Thread(target=self.fifo_loop, name="fifo", daemon=True))
        for t in threads:
            t.start()
        last_status = last_summary = last_flush = time.monotonic()
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                with self.cmd_cond:
                    if not self.cmds:
                        self.cmd_cond.wait(0.5)
                    cmd = self.cmds.popleft() if self.cmds else None
                if cmd:
                    self.handle_command(cmd)
                now = time.monotonic()
                if now - last_flush >= 1.0:
                    self.flush()
                    last_flush = now
                if self.post_check_at is not None and now >= self.post_check_at:
                    self.post_check_at = None
                    with self.lock:
                        a0, c0, h0 = self.post_check_counts
                        text = ("%d s after the re-init: new anomalies=%d, new false touches=%d, hover reports=%d"
                                % (POST_CHECK_DELAY, self.anomaly_total - a0,
                                   self.tracker.counts["false_touches"] - c0, self.tracker.counts["hover"] - h0))
                    self.event("REINIT", text)
                if now - last_status >= STATUS_PERIOD:
                    self.write_status()
                    last_status = now
                if now - last_summary >= SUMMARY_PERIOD:
                    self.summary()
                    last_summary = now
        finally:
            for t in threads:
                t.join(2.5)              # lets the journal tail kill its journalctl child
            self.summary()
            self.note("touchpad-guard stopped")
            for p in (self.fifo, self.status_path):
                try:
                    os.unlink(p)
                except OSError:
                    pass


# ---------------------------------------------------------------------------------------------
# Client side
# ---------------------------------------------------------------------------------------------

def read_status(run_dir):
    st = {}
    try:
        with open(os.path.join(run_dir, "status"), encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    st[k] = v
    except OSError:
        pass
    return st


def filter_state(path=None, verbose=True):
    """(state, text) of touchpad-filter, as its status file tells it."""
    st = {}
    try:
        with open(path or FILTER_STATUS, encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    st[k] = v
    except OSError:
        st = {}
    state = st.get("state", "absent")
    if state == "running" and time.time() - _num(st, "updated", 0) > 15:
        state = "silent"
    if not verbose:
        return state, ""
    text = {
        "running": "работает: система видит виртуальный тачпад %s вместо %s; отброшено — «зависаний» над краем %s, ложных касаний %s; "
                   "режим задержки контроллера: %s" % (
            st.get("virtual") or "?", st.get("real") or "?", st.get("hover", "?"), st.get("ghosts", "?"),
            {"low": "низкий", "normal": "обычный"}.get(st.get("latency_mode"), st.get("latency_mode") or "?")),
        "silent": "запущен, но молчит дольше 15 с — смотрите journalctl -u touchpad-filter",
        "stopped": "остановлен: система снова видит исходный тачпад",
        "failed": "не смог запуститься: смотрите journalctl -u touchpad-filter",
        "absent": "не установлен или не запущен (touchpad-filter.service)",
    }.get(state, state)
    return state, text


def _num(st, key, default):
    try:
        return float(st.get(key, "") or default)
    except ValueError:
        return default


def notify(text, urgency="normal", timeout_ms=4000, icon="input-touchpad"):
    try:
        subprocess.run(["notify-send", "-u", urgency, "-t", str(timeout_ms), "-i", icon, "Тачпад", text],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass


def cmd_reinit(args):
    st = read_status(args.run_dir)
    level = args.level if args.level is not None else 2
    if args.level is None and time.time() - _num(st, "reinit_last", 0) < ESCALATE_WINDOW:
        level = min(2, int(_num(st, "reinit_level", 1)) + 1)      # never level 3 by a repeated key press
    if args.dry_run:
        show_plan(level)
        return 0
    fifo = os.path.join(args.run_dir, "cmd")
    if not os.path.exists(fifo) or not st.get("heartbeat"):
        print("touchpad-guard не запущен (нет %s). Запуск: sudo systemctl start touchpad-guard" % fifo)
        return 2
    if time.time() - _num(st, "heartbeat", 0) > 10:
        print("touchpad-guard не отвечает (последний отклик %.0f с назад)." % (time.time() - _num(st, "heartbeat", 0)))
        return 2
    seq_before = int(_num(st, "reinit_seq", 0))
    print("Запрашиваю: %s (уровень %d)…" % (LEVEL_NAMES[level], level))
    notify("Перезапуск: %s…\nУберите палец с тачпада на несколько секунд" % LEVEL_NAMES[level])
    try:
        with open(fifo, "w") as f:
            f.write("reinit %d%s\n" % (level, " force" if args.now else ""))
    except OSError as e:
        print("Не удалось передать команду: %s" % e.strerror)
        return 2
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(0.5)
        st = read_status(args.run_dir)
        if int(_num(st, "reinit_seq", 0)) > seq_before and st.get("reinit_result") in ("OK", "FAILED", "IGNORED"):
            break
    else:
        print("Демон не ответил за 60 с.")
        notify("Перезапуск не подтверждён — см. touchpad-status", urgency="critical", timeout_ms=8000)
        return 1
    res, detail = st.get("reinit_result"), st.get("reinit_detail", "")
    if res == "IGNORED":
        print("Пропущено: %s. Нажмите ещё раз." % detail)
        return 1
    print("Результат: %s (%s)" % (res, detail))
    if res == "OK":
        notify("Готово: %s" % detail)
    else:
        notify("Не получилось (%s). Повторное нажатие сделает более глубокий сброс." % detail,
               urgency="critical", timeout_ms=8000)
    return 0 if res == "OK" else 1


def show_plan(level):
    """Print (or return) the sysfs writes a re-init level consists of."""
    lines = []
    for (path, value, pause) in plan_reinit(level):
        lines.append("echo '%s' > %s%s" % (value or "<touchpad not found>", path,
                                           "   (then wait %.1f s)" % pause if pause else ""))
    print("\n".join(lines))
    return lines


def cmd_status(args):
    st = read_status(args.run_dir)
    if not st:
        print("touchpad-guard не запущен.")
        return 1
    hb = _num(st, "heartbeat", 0)
    if time.time() - hb > 10:
        print("touchpad-guard: последний отклик %.0f с назад — похоже, завис." % (time.time() - hb))
    print("touchpad-guard: работает с %s, ядро %s, принудительные 100 кГц: %s"
          % (time.strftime("%H:%M:%S", time.localtime(_num(st, "started", 0))), st.get("kernel"),
             {"yes": "да", "no": "нет", "-": "?"}.get(st.get("quirk_100khz"), st.get("quirk_100khz"))))
    print("  отчётов %s (касания %s, подъёмов %s) | ложные касания: %s (%s%% от нажатий) | зависание над краем: %s"
          % (st.get("reports"), st.get("touches"), st.get("lifts"), st.get("false_touches"), st.get("false_pct"),
             st.get("edge_hover")))
    print("  макс. скачок %s | сбойных длин/ID %s/%s | аномалии: %s (%s)"
          % (st.get("max_step"), st.get("bad_len"), st.get("bad_id"), st.get("anomalies"),
             st.get("anomaly_kinds") or "нет"))
    if st.get("last_anomaly"):
        print("  последняя аномалия [%s]: %s" % (
            time.strftime("%H:%M:%S", time.localtime(int(_num(st, "last_anomaly_wall", 0)))), st["last_anomaly"]))
    print("  последний сброс: %s (%s), уровень %s" % (st.get("reinit_result"), st.get("reinit_detail"), st.get("reinit_level")))
    print("  фильтр тачпада: %s" % (st.get("filter_detail") or st.get("filter") or "?"))
    print("  устройства: hidraw=%s evdev=%s | журнал событий: %s/events.log, сырые отчёты: %s/raw.bin"
          % (st.get("hidraw"), st.get("evdev"), args.log_dir, args.log_dir))
    return 0


def cmd_dump(args):
    fifo = os.path.join(args.run_dir, "cmd")
    if not os.path.exists(fifo):
        print("touchpad-guard не запущен — свежие отчёты взять неоткуда.")
        return 2
    with open(fifo, "w") as f:
        f.write("dump %s\n" % (" ".join(args.reason) or "manual"))
    time.sleep(0.3)
    print("Последние отчёты дописаны в %s/events.log" % args.log_dir)
    return 0


def cmd_selftest(args):
    import unittest
    import test_tp_guard
    if args.windows_logs:
        test_tp_guard.WINDOWS_LOG_DIRS[:] = args.windows_logs
    sys.argv = [sys.argv[0]]
    suite = unittest.defaultTestLoader.loadTestsFromModule(test_tp_guard)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if res.wasSuccessful() else 1


# ---------------------------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(prog="touchpad-guard", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    d = sub.add_parser("daemon", help="run the daemon")
    d.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    d.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    d.add_argument("--source", help="replay a log instead of reading the device (tests)")
    d.add_argument("--no-evdev", action="store_true")
    d.add_argument("--no-journal", action="store_true")
    d.add_argument("--ring-max", type=int, default=RING_MAX)
    d.set_defaults(func=cmd_daemon)
    r = sub.add_parser("reinit", help="ask the daemon to re-initialise the touchpad")
    r.add_argument("level", nargs="?", type=int, choices=[1, 2, 3])
    r.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    r.add_argument("--now", action="store_true", help="do not wait for the finger to leave the touchpad")
    r.add_argument("--dry-run", action="store_true", help="only print the planned sysfs writes")
    r.set_defaults(func=cmd_reinit)
    for name, func, extra in (("status", cmd_status, ("log_dir",)), ("dump", cmd_dump, ("log_dir",))):
        p = sub.add_parser(name, help={"status": "show counters and the last anomalies",
                                       "dump": "write the recent report trace to the event log"}[name])
        p.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
        if name == "dump":
            p.add_argument("reason", nargs="*")
        p.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
        p.set_defaults(func=func)
    t = sub.add_parser("selftest", help="run the built-in tests")
    t.add_argument("--windows-logs", nargs="+", metavar="DIR",
                   help="directories holding recorded Windows watch-detect-*.log / raw-input-*.log to replay")
    t.set_defaults(func=cmd_selftest)
    args = ap.parse_args()
    if args.cmd is None:
        ap.print_help()
        return 2
    return args.func(args) or 0


def cmd_daemon(args):
    if os.geteuid() != 0 and not args.source and args.run_dir == DEFAULT_RUN_DIR:
        print("The daemon reads /dev/hidraw and writes to /sys: run it as root (systemctl start touchpad-guard),\n"
              "or pass --source/--run-dir/--log-dir for an unprivileged test run.")
        return 2
    g = Guard(args.run_dir, args.log_dir, source=args.source, no_evdev=args.no_evdev or bool(args.source),
              no_journal=args.no_journal, ring_max=args.ring_max)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *a: g.stop.set())
    g.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
