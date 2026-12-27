#!/bin/sh
# Installs touchpad-guard system-wide. Run as root:  sudo sh install.sh
#
# Installs:
#   /usr/local/lib/touchpad-guard/               the daemon (journal, re-init) and the filter, modules, tests
#   /usr/local/bin/touchpad-reinit|status|dump
#   touchpad-guard.service                       journal and re-init helper (enabled, started)
#   touchpad-filter.service                      the clean virtual copy of the touchpad (enabled, started)
#   /etc/udev/rules.d/75-touchpad-filter.rules   the virtual copy is an internal touchpad, like the original
#   /run/touchpad-guard, /run/touchpad-filter    status files of the services (runtime directories)
# The keyboard shortcut is set up separately as your user:  ./setup-hotkey.sh
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)
LIB=/usr/local/lib/touchpad-guard
BIN=/usr/local/bin
RULES=/etc/udev/rules.d/75-touchpad-filter.rules

if [ "$(id -u)" != 0 ]; then
    echo "Запустите от root:  sudo sh $0" >&2
    exit 1
fi
if [ ! -x /usr/bin/python3 ]; then
    echo "Нужен python3:  pacman -S python" >&2
    exit 1
fi
if [ ! -c /dev/uinput ]; then
    echo "Внимание: нет /dev/uinput — фильтр не сможет показать системе виртуальный тачпад." >&2
fi

# The virtual touchpad can only be created by root: try it before anything on the system is changed.
if [ -c /dev/uinput ]; then
    out=$(mktemp)
    trap 'rm -f "$out"' EXIT
    if ! /usr/bin/python3 -I "$SRC/test_tp_guard.py" FilterTests.test_virtual_copy_of_the_device >"$out" 2>&1; then
        cat "$out" >&2
        echo "Виртуальный тачпад через uinput не создаётся — ничего не установлено." >&2
        exit 1
    fi
fi

install -d "$LIB/testdata"
install -m 755 "$SRC/tp_guard.py" "$SRC/tp_filter.py" "$LIB/"
install -m 644 "$SRC/tp_common.py" "$SRC/tp_mt.py" "$SRC/tp_replay.py" "$SRC/test_tp_guard.py" "$SRC/README.md" "$LIB/"
install -m 644 "$SRC"/testdata/*.bin.gz "$LIB/testdata/"
install -m 755 "$SRC/touchpad-reinit" "$SRC/touchpad-status" "$SRC/touchpad-dump" "$BIN/"
install -m 644 "$SRC/touchpad-guard.service" "$SRC/touchpad-filter.service" /etc/systemd/system/
install -d -m 755 /var/log/touchpad-guard

# The filter's virtual device carries the name of the real one; tell udev it is the same internal touchpad.
NODE=$(/usr/bin/python3 -I -c '
import sys
sys.path.insert(0, sys.argv[1])
import tp_common as tp
print(tp.find_touchpad_event() or "")' "$LIB")
NAME=""
[ -n "$NODE" ] && NAME=$(cat "/sys/class/input/$(basename "$NODE")/device/name")
if [ -n "$NAME" ]; then
    cat > "$RULES" <<EOF
# touchpad-filter: the virtual copy of the touchpad is an internal touchpad, like the original
ACTION=="remove", GOTO="touchpad_filter_end"
SUBSYSTEM!="input", GOTO="touchpad_filter_end"
KERNEL!="event*", GOTO="touchpad_filter_end"
ENV{DEVPATH}=="/devices/virtual/*", ATTRS{name}=="$NAME", ENV{ID_BUS}:="i2c", ENV{ID_VENDOR_ID}:="04f3", ENV{ID_MODEL_ID}:="31b9", ENV{ID_INPUT_TOUCHPAD}:="1", ENV{ID_INPUT_TOUCHPAD_INTEGRATION}:="internal"
LABEL="touchpad_filter_end"
EOF
    udevadm control --reload
else
    echo "Внимание: тачпад ASUE140D (ELAN 04F3:31B9) не найден, udev-правило для виртуальной копии не записано." >&2
fi

systemctl daemon-reload
systemctl enable touchpad-guard.service touchpad-filter.service
systemctl restart touchpad-guard.service
systemctl restart touchpad-filter.service
sleep 4
systemctl --no-pager --lines=0 status touchpad-guard.service touchpad-filter.service || true
echo
if ! systemctl is-active --quiet touchpad-filter.service; then
    # nothing to repair by hand: the touchpad works without the filter, through the original device
    echo "Внимание: фильтр не запустился, тачпад работает без него. Подробности:" >&2
    journalctl --no-pager --lines=15 -u touchpad-filter.service >&2 || true
    echo
fi
"$BIN/touchpad-status" || true
echo
echo "Готово. Горячая клавиша подключается от имени пользователя:"
echo "    $SRC/setup-hotkey.sh"
