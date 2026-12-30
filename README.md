# touchpad-fix — a misbehaving ELAN touchpad on ASUS Zenbooks (04F3:31B9 / ASUE140D)

**Symptoms** (one owner's words, ASUS Zenbook 14 OLED UM3402YA): the cursor jumps, clicks on its own,
zooms with "two or three fingers", freezes dead — usually as a reaction to a touch; in a really bad spell it
starts trembling by itself. Turning the touchpad off and on with a hotkey does **not** help. The NumPad toggle
key *seems* to make it worse (unverified). A reboot always brings it back to the initial state.

**Models it is likely to fit:** ASUS Zenbook 14 OLED UM3402YA / UM3402Y / UM3402HA / UM3402H / UM3402R / UM3402RC,
UM3406KA, UM3405GA, UX3405MA, UM5302TA, Zenbook 14 Flip, Vivobook / ProArt with an ELAN 04F3:31B9 touchpad.
Check: on Linux `cat /sys/class/input/event*/device/name` must show a line with `04F3:31B9`; on Windows,
Device Manager → the touchpad device shows `ASUE140D:00 04F3:31B9 Touchpad`.

Keywords: Linux, Windows 11, Arch, Ubuntu, Fedora, KDE, Wayland, Xorg, i2c-hid, hid-multitouch, libinput,
ELAN, Elantech, ASUE140D, phantom touch, ghost touch, jumping cursor, cursor freeze, pinch zoom by itself,
kernel bug 214597.

## Install (Arch Linux, KDE Plasma)

1. **Code → Download ZIP** (the green button on GitHub). Unzip it. Open the folder `linux`.
2. Open a terminal in that folder and run `sudo sh install.sh` — type your password. That is all.
3. Run `./setup-hotkey.sh` — this makes **F6** restart the touchpad. It works after the next login.

Check: `touchpad-status` says the filter is running.
Remove: `sudo sh uninstall.sh`, then `./setup-hotkey.sh --remove`.

## Install (Windows 10 / 11)

1. **Code → Download ZIP**. Unzip the folder `windows` to a short path, for example `C:\touchpad`.
2. Right-click `install.ps1` → **Run with PowerShell** → confirm the administrator prompt.
3. If Windows refuses to run the script: right-click `touchpad-watch.ps1` → Properties → tick
   **Unblock** → repeat step 2.

If the touchpad goes crazy: press **Ctrl+Alt+T** and keep your finger off the pad for 5 seconds.
Remove (administrator PowerShell):
`schtasks /delete /tn TouchpadReinit /f` and `schtasks /delete /tn TouchpadWatch /f`.

The Linux part filters the false touches out (the owner's estimate: about 95 % of the trouble is gone, rare
spells remain). The Windows part only detects and restarts — it cannot filter (see below).

## What is wrong with the touchpad

The controller (ELAN 04F3:31B9 over I2C-HID; report ID 4, 14 bytes; 143 reports/s; 5 slots; 3880×2299 units,
125×71 mm) keeps inventing contacts:

* **false touches at the edges**, mostly at x≈3818 and x≈105: 83 % of them as *hover* (tip switch set,
  "touch valid" cleared), sometimes as fully *pressed* contacts lasting seconds to minutes;
* **a still second finger** in the middle of the pad while the real finger moves;
* **teleports**: a contact jumping 400+ units between two frames (the normal maximum is ~230);
* a **"bad mode"** lasting seconds to 20 minutes: bit 0x40 set in byte 9 and byte 10 frozen at 0x30.
  On Windows this mode is known as the "sluggish cursor"; the owner's lag complaints fall inside it.

Windows ignores hover, so only the pressed ghosts remain: a false second finger. On Linux the kernel
(hid-multitouch) uses "touch valid" as a *confidence* flag: hover becomes a palm that never lifts, and a
pressed ghost becomes a second finger — one finger turns into scrolling or zooming.

## What the tool does

**touchpad-filter (Linux).** It grabs the real event node (`EVIOCGRAB`), creates a virtual touchpad with
uinput (same name, ids and axes), reads the raw reports from hidraw and writes only real fingers:

| rule | number |
|---|---|
| a finger needs the tip switch **and** "touch valid" (as Windows does); hover is dropped | — |
| a valid contact in the outer strips is false | x ≤ 150 or x ≥ 3785 of 0…3880 |
| a contact missing from completed frames is released | 3 frames |
| nothing for a while → everything is released (as the kernel does) | 100 ms |
| the controller is switched to its low-latency mode (HID feature "Latency Mode"; it boots with 0) | at every start and re-init |
| every frame keeps the time of the kernel's frame it was made from | — |

On 50 minutes of recordings (237 000 reports): false fingers were down for 120 s and "palms" for 670 s —
the filter lets through 0 s and 0 s, while real touches pass frame for frame (the tests replay the kernel's
own event stream and must reproduce it 1:1). The filter adds 0.2 ms on average (3 ms at most in a session).

**touchpad-guard (Linux): the log and the detector.** Raw reports go to a ring log. Counted as anomalies:
`ghost` / `ghost_end` (a pressed contact in a strip), `teleport` (> 400 units per frame), `badmode`
(bit 0x40 + byte 10 = 0x30), `badlen` / `badid` (a corrupted report). Over three days on the owner's
machine: 5.0 M reports, 960 anomalies.

**Manual restart.** F6 → re-init of i2c-hid (`unbind` / `bind`; 1.3–6 s without the touchpad). Explicitly:
`touchpad-reinit 1` (hid-multitouch), `2` (i2c-hid), `3` (the I2C controller — never by a repeated key press).
It brings the touchpad back when it died, but it does **not** reliably end a bad spell (see below).

**Windows.** A detector (`touchpad-watch.ps1`) with the same signatures, a scheduled task that re-initialises
the touchpad, and the hotkey Ctrl+Alt+T. No filtering: Windows gives a user program no way to replace the
device.

## What was tried and did not work

* **Hotkey off/on (driver re-init).** In an 18-minute bad spell the owner pressed it 7 times: the spell went
  on and ended by itself. It only helps when the touchpad is completely dead.
* **Restarting the I2C controller.** The same: the bad mode stayed.
* **Bus speed 400 → 100 kHz.** Upstream forces 100 kHz for ASUE140D in kernel 7.4 (commit 249fa862deccee0d,
  "lagging shortly after boot"). Reproduced live on 7.3 with a BPF override of `i2c_acpi_find_bus_speed()`
  and a controller re-probe: the function returned 100000, but transfer durations did not change
  (0.6–0.8 ms with and without). The firmware tables carry no speed at all; the driver's default applies.
  An i2c-hid rebind is not a re-probe: the speed is set only when the controller is probed.
* **NumPad hypothesis** (the bad mode = NumPad on). The controller has a keyboard collection for the NumPad,
  but not a single keyboard report was logged in three days.
* **Stalls of the controller.** By an honest count (contact held, no data) only 0.3 % of the touching time.
  A first figure of 25 % was wrong: it counted lifted fingers.
* **System load, the filter, the desktop.** Excluded: 16 cores idle, filter latency 0.2 ms.
* **A wider rule for the still second finger.** In 1.2 M reports there are 1065 short still contacts appearing
  while another finger is down; the strips catch 11 %. But they cannot be told from a real two-finger tap:
  the birth distance to the first finger is the same (median 765 vs 749 units), and the first finger's speed
  is the same (207 phantom-like vs 364 real-like land while it moves). A blind rule would break right-click
  and gestures. Not done.
* **Sleep/resume as a reset.** The two suspend attempts in the log aborted within a second.
* **Latency Mode.** It was 0 on Linux (the Windows driver sets it, the Linux one never does). It is now set
  to 1; the effect is not proven: the bad spells are irregular and did not come back in the first hours.
* **Pairing frames with the kernel's timestamps by frame number** — our own bug for three days. The kernel
  sends a SYN only for frames that changed something, so while a finger rests still the numbers drift and
  frames carried times from the past (up to 5 s; a third of all frames older than 50 ms). libinput read that
  as a jumping pointer. Fixed: a frame takes the first SYN_REPORT not used yet; outgoing times never go
  backwards.

## Limits

* The sensor is still faulty: the controller keeps producing its false contacts (and does not sleep — a bit
  more battery use). Only hardware fixes that. ASUS advice: BIOS update, EC reset (shut down, hold the power
  button 40 s), then service (touchpad module 90NB0W90-R90030, the I2C line or the board). Kernel bug 214597
  reports the same signature; for some people a new touchpad and better grounding (copper tape) helped.
* False contacts outside the strips and still second fingers pass through.
* A real finger put down directly into the outer 2 mm is not seen.
* The thresholds come from one unit's recordings.
* `windows/install.ps1` was written from a working manual setup and has not been run on a second machine.

## Files

```
linux/    install.sh, uninstall.sh, setup-hotkey.sh, touchpad-filter.service, touchpad-guard.service,
          tp_filter.py, tp_guard.py, tp_mt.py (the kernel's slot logic, re-implemented), tp_common.py,
          tp_replay.py, test_tp_guard.py (47 tests: python3 -I test_tp_guard.py), README.md (details, Russian)
windows/  install.ps1, touchpad-watch.ps1 (detector + hotkey), touchpad-reinit-task.ps1, touchpad-restart.ps1,
          touchpad-selftest.ps1, touchpad-settings.ps1, touchpad-admin-fix.ps1, touchpad-log.ps1
```
