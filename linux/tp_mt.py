"""Slot state machine of the touchpad: the kernel's one, and the filtered one that feeds the virtual device.

The kernel's hid-multitouch driver (class "Win 8 certified", which is what the ELAN 04F3:31B9 gets)
and the input-mt core turn the touch reports into type-B multitouch events. This module
re-implements that logic after drivers/hid/hid-multitouch.c and drivers/input/input-mt.c of Linux
7.3, report for report:

  * a frame of the controller consists of one report per contact; only the first report of a frame
    carries the contact count, the others say 0, so "count 0" is not a fault sign;
  * a slot is bound to the contact identifier; a contact is active while its tip switch is set;
  * "touch valid" is used as the confidence flag: a contact with the tip switch set and touch
    valid cleared is passed on as a palm (tool type 2), which is how the edge spots look most of
    the time -- a finger that never leaves the pad, as far as the reader can tell;
  * events go out when the announced number of reports has arrived; unchanged values are not repeated;
  * with STICKY_FINGERS a contact that vanishes without a lift report stays pressed until no report
    at all has arrived for 100 ms.

MtState(filtered=False) behaves exactly like that. The tests use it to prove, against the evdev
stream recorded from the real kernel, that the re-implementation is faithful.

MtState(filtered=True) adds what touchpad-filter needs to present a healthy touchpad:
  * a contact counts as a finger only with the tip switch AND "touch valid" set, as Windows has it;
    without "touch valid" it is nothing at all, not a palm;
  * valid-looking contacts in the outer strips of the pad are the controller's false touches and
    are not passed on either;
  * a contact missing from STALE_FRAMES completed frames is released, lift report or not.

The emitted events (type, code, value) are handed to sink() frame by frame, each frame ending with
SYN_REPORT. Filtered, a frame without events is not handed over (skip_empty).
"""

from tp_common import GHOST_LEFT_X, GHOST_RIGHT_X  # noqa: E402  the strips where the false touches live

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
SYN_REPORT = 0
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TOOL_TYPE = 0x37
ABS_MT_TRACKING_ID = 0x39
ABS_MT_LAST = 0x3D
MT_TOOL_FINGER = 0
MT_TOOL_PALM = 2
BTN_LEFT = 0x110
BTN_TOOL_FINGER = 0x145
BTN_TOUCH = 0x14A
BTN_TOOL_QUINTTAP = 0x148
BTN_TOOL_DOUBLETAP = 0x14D
BTN_TOOL_TRIPLETAP = 0x14E
BTN_TOOL_QUADTAP = 0x14F

STALE_FRAMES = 3         # a contact missing from this many completed frames is released
RELEASE_MS = 100         # no report for this long: release everything, as the kernel does

TRKID_MAX = 0xFFFF
TRKID_SGN = (TRKID_MAX + 1) >> 1

TOOL_KEYS = ((BTN_TOOL_FINGER, 1), (BTN_TOOL_DOUBLETAP, 2), (BTN_TOOL_TRIPLETAP, 3),
             (BTN_TOOL_QUADTAP, 4), (BTN_TOOL_QUINTTAP, 5))


class _Slot(object):
    __slots__ = ("key", "frame", "val", "missed")

    def __init__(self):
        self.key = None
        self.frame = -1
        self.val = {ABS_MT_TRACKING_ID: -1}
        self.missed = 0


class MtState(object):
    """See the module docstring.  absbits: the ABS codes the input device supports."""

    def __init__(self, nslots=5, absbits=frozenset((ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y,
                                                   ABS_MT_TRACKING_ID, ABS_MT_TOOL_TYPE, ABS_X, ABS_Y)),
                 filtered=False, sink=None, skip_empty=True):
        self.nslots = nslots
        self.absbits = frozenset(absbits)
        self.filtered = filtered
        self.sink = sink
        self.skip_empty = skip_empty      # filtered: frames without events are not worth a wake-up
        self.reset()

    def reset(self):
        self.slots = [_Slot() for _ in range(self.nslots)]
        self.mt_slot = 0          # the slot selected by the last ABS_MT_SLOT
        self.reported_slot = 0    # the slot the reader was told about last
        self.frame = 0
        self.trkid = 1
        self.num_received = 0
        self.num_expected = 0
        self.prev_scan = None
        self.left_button = 0
        self.active = set()
        self.pending_palms = set()
        self.keys = {}            # key code -> state last reported
        self.absvals = {}         # non-MT ABS code -> value last reported
        self.out = []
        self.last_t = None        # ms, time of the last report
        self.stats = dict(reports=0, hover=0, ghosts=0, stale=0, timeouts=0, frames=0)

    # ---- input core: only changed values get through -------------------------------------------
    def _key(self, code, val):
        if self.keys.get(code, 0) != val:
            self.keys[code] = val
            self.out.append((EV_KEY, code, val))

    def _abs(self, code, val):
        if code not in self.absbits:
            return
        if code == ABS_MT_SLOT:
            if 0 <= val < self.nslots:
                self.mt_slot = val
        elif ABS_MT_SLOT < code <= ABS_MT_LAST:
            slot = self.slots[self.mt_slot]
            if slot.val.get(code, 0) == val:
                return
            slot.val[code] = val
            if self.mt_slot != self.reported_slot:
                self.reported_slot = self.mt_slot
                self.out.append((EV_ABS, ABS_MT_SLOT, self.mt_slot))
            self.out.append((EV_ABS, code, val))
        else:
            if self.absvals.get(code, 0) != val:
                self.absvals[code] = val
                self.out.append((EV_ABS, code, val))

    # ---- input-mt core --------------------------------------------------------------------------
    def _slot_state(self, tool, active):
        """input_mt_report_slot_state(): returns True if the contact is active."""
        slot = self.slots[self.mt_slot]
        slot.frame = self.frame
        if not active:
            self._abs(ABS_MT_TRACKING_ID, -1)
            return False
        tid = slot.val[ABS_MT_TRACKING_ID]
        if tid < 0:
            tid = self.trkid
            self.trkid = (self.trkid + 1) & TRKID_MAX
        self._abs(ABS_MT_TRACKING_ID, tid)
        self._abs(ABS_MT_TOOL_TYPE, tool)
        return True

    def _slot_by_key(self, key):
        """input_mt_get_slot_by_key(): the active slot of this contact id, or a free one."""
        for i, slot in enumerate(self.slots):
            if slot.val[ABS_MT_TRACKING_ID] >= 0 and slot.key == key:
                return i
        for i, slot in enumerate(self.slots):
            if slot.val[ABS_MT_TRACKING_ID] < 0 and slot.frame != self.frame:
                slot.key = key
                return i
        return -1

    def _pointer_emulation(self):
        oldest = None
        oldid = self.trkid
        count = 0
        for slot in self.slots:
            tid = slot.val[ABS_MT_TRACKING_ID]
            if tid < 0:
                continue
            if (tid - oldid) & TRKID_SGN:
                oldest, oldid = slot, tid
            count += 1
        self._key(BTN_TOUCH, int(count > 0))
        for code, n in TOOL_KEYS:
            self._key(code, int(count == n))
        if oldest is not None:
            self._abs(ABS_X, oldest.val.get(ABS_MT_POSITION_X, 0))
            self._abs(ABS_Y, oldest.val.get(ABS_MT_POSITION_Y, 0))

    # ---- hid-multitouch -------------------------------------------------------------------------
    def _process(self, t):
        """mt_process_slot(): returns True if the report counts towards the frame's contact count."""
        if self.num_received >= self.num_expected:            # MT_QUIRK_CONTACT_CNT_ACCURATE
            return False
        i = self._slot_by_key(t.id)
        if i < 0:
            return True                                     # no slot left: the kernel ignores it too
        slot = self.slots[i]
        if slot.val[ABS_MT_TRACKING_ID] >= 0 and slot.frame == self.frame:   # IGNORE_DUPLICATES
            return False
        active = t.tip
        tool = MT_TOOL_FINGER
        if self.filtered:
            if t.tip and not t.valid:
                self.stats["hover"] += 1
                active = False                     # "touch valid" cleared: not a finger
            elif active and self.ghost(t):
                self.stats["ghosts"] += 1
                active = False
        elif not t.valid:
            # MT_QUIRK_CONFIDENCE with "touch valid" as the confidence flag
            tool = MT_TOOL_PALM
            if not active and slot.val[ABS_MT_TRACKING_ID] >= 0:
                # a finger that lost confidence and lifted in one report: a palm first, then the lift
                active = True
                self.pending_palms.add(i)
        self.mt_slot = i
        if self._slot_state(tool, active):
            self._abs(ABS_MT_POSITION_X, t.x)
            self._abs(ABS_MT_POSITION_Y, t.y)
            self.active.add(i)
        else:
            self.active.discard(i)
        return True

    def _emit_frame(self):
        self._pointer_emulation()
        self.frame += 1
        self.out.append((EV_SYN, SYN_REPORT, 0))
        events, self.out = self.out, []
        self.stats["frames"] += 1
        if self.sink is not None and (len(events) > 1 or not (self.filtered and self.skip_empty)):
            self.sink(events)

    def _sync(self):
        if self.filtered and self.active:
            for i in sorted(self.active):
                slot = self.slots[i]
                if slot.frame == self.frame:
                    slot.missed = 0
                    continue
                slot.missed += 1
                if slot.missed >= STALE_FRAMES:
                    self.stats["stale"] += 1
                    self.mt_slot = i
                    self._slot_state(MT_TOOL_FINGER, False)
                    self.active.discard(i)
        self._key(BTN_LEFT, self.left_button)                # MT_QUIRK_WIN8_PTP_BUTTONS
        self._emit_frame()
        self.num_received = 0
        self.left_button = 0
        if self.pending_palms:                               # mt_release_pending_palms()
            for i in sorted(self.pending_palms):
                self.mt_slot = i
                self._slot_state(MT_TOOL_PALM, False)
                self.active.discard(i)
            self.pending_palms.clear()
            self._emit_frame()

    def feed(self, t, t_ms=None):
        """One touch report; t_ms (monotonic milliseconds) is only needed for expire()."""
        self.stats["reports"] += 1
        if t_ms is not None:
            self.last_t = t_ms
        if (self.filtered and 0 < self.num_received < self.num_expected
                and self.prev_scan is not None and self.prev_scan != t.scan):
            self._sync()        # an incomplete frame: close it instead of merging it into the next one
        if t.cc > 0:
            self.num_expected = t.cc
        elif self.num_received == 0 and self.prev_scan != t.scan:
            # a frame that announces nothing: a button-only report, or a sentinel that clears all
            self.num_expected = 0
        self.prev_scan = t.scan
        first = self.num_received == 0
        if self._process(t):
            self.num_received += 1
        if first:
            self.left_button |= t.f9 & 1     # only the first report of a frame carries the button
        if self.num_received >= self.num_expected:
            self._sync()

    def expire(self, t_ms):
        """The kernel's STICKY_FINGERS timer: 100 ms without any report release everything."""
        if self.active and self.last_t is not None and t_ms - self.last_t >= RELEASE_MS:
            self.stats["timeouts"] += 1
            self.release_all()

    def release_all(self):
        for i in range(self.nslots):
            if self.slots[i].val[ABS_MT_TRACKING_ID] >= 0:
                self.mt_slot = i
                self._slot_state(MT_TOOL_FINGER, False)
        self.active.clear()
        self.pending_palms.clear()
        self._key(BTN_LEFT, 0)
        self._sync()

    def ghost(self, t):
        """A contact that looks valid but sits in one of the strips where the false touches live."""
        return self.filtered and (t.x <= GHOST_LEFT_X or t.x >= GHOST_RIGHT_X)
