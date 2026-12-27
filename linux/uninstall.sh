#!/bin/sh
# Removes touchpad-guard. Run as root:  sudo sh uninstall.sh
# The keyboard shortcut is removed separately as your user:  ./setup-hotkey.sh --remove
# The logs in /var/log/touchpad-guard are kept.
set -eu
LIB=/usr/local/lib/touchpad-guard
BIN=/usr/local/bin

if [ "$(id -u)" != 0 ]; then
    echo "Запустите от root:  sudo sh $0" >&2
    exit 1
fi
systemctl disable --now touchpad-filter.service 2>/dev/null || true
systemctl disable --now touchpad-guard.service 2>/dev/null || true
rm -f /etc/systemd/system/touchpad-guard.service /etc/systemd/system/touchpad-filter.service
rm -rf /run/touchpad-filter            # kept on purpose while the filter unit exists (its last state)
rm -f /etc/udev/rules.d/75-touchpad-filter.rules
udevadm control --reload
systemctl daemon-reload
rm -f "$BIN/touchpad-reinit" "$BIN/touchpad-status" "$BIN/touchpad-dump"
rm -rf "$LIB"
echo "touchpad-guard удалён. Журналы оставлены в /var/log/touchpad-guard (удалить: rm -r /var/log/touchpad-guard)."
