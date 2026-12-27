#!/bin/sh
# Подключает в Plasma (KDE) глобальную клавишу для перезапуска тачпада. Запускать от имени пользователя,
# после install.sh.
#   ./setup-hotkey.sh                 добавить или обновить (по умолчанию F6)
#   ./setup-hotkey.sh Ctrl+Alt+T      другая комбинация
#   ./setup-hotkey.sh --restart-kwin  ... и сразу перезапустить KWin, чтобы клавиша заработала сейчас
#   ./setup-hotkey.sh --remove        убрать клавишу
#
# В Plasma служба глобальных клавиш (KGlobalAccel) работает внутри самого KWin, отдельного
# plasma-kglobalaccel.service больше нет. Список клавиш KWin читает при своём запуске, поэтому новая
# клавиша начинает работать после повторного входа в систему -- или сразу после перезапуска KWin
# (kwin_wayland --replace: экран мигает на секунду-две, окна остаются на месте).
set -eu
NAME=touchpad-reinit
DESK_DIR="$HOME/.local/share/kglobalaccel"
DESK="$DESK_DIR/$NAME.desktop"
CFG=kglobalshortcutsrc
GROUP="$NAME.desktop"
RESTART=0

case "${1:-}" in
    --restart-kwin) RESTART=1; shift ;;
esac
KEYS="${1:-F6}"

if ! command -v kwriteconfig6 >/dev/null 2>&1 || ! command -v gdbus >/dev/null 2>&1; then
    echo "Не найдены инструменты Plasma (kwriteconfig6, gdbus): эта сессия не KDE?" >&2
    exit 1
fi

registered() {
    # KGlobalAccel знает компонент только после того, как KWin прочитал настройки
    gdbus call --session --dest org.kde.kglobalaccel --object-path /kglobalaccel \
        --method org.kde.KGlobalAccel.getComponent "$GROUP" >/dev/null 2>&1
}

if [ "$KEYS" = "--remove" ]; then
    rm -f "$DESK"
    kwriteconfig6 --file "$CFG" --group "$GROUP" --key _launch --delete
    kwriteconfig6 --file "$CFG" --group "$GROUP" --key _k_friendly_name --delete
    echo "Клавиша удалена из настроек (исчезнет и из системы после перезапуска KWin или повторного входа)."
    exit 0
fi

if [ ! -x /usr/local/bin/touchpad-reinit ]; then
    echo "Сначала установите touchpad-guard:  sudo sh install.sh" >&2
    exit 1
fi
# which group of kglobalshortcutsrc already uses this combination, if any
owner=$(awk -v keys="$KEYS," '
    /^\[/ { group = $0 }
    index($0, "=" keys) || index($0, "," keys) { print group }
' "$HOME/.config/$CFG" 2>/dev/null | grep -v -F "[$GROUP]" | head -1)
if [ -n "$owner" ]; then
    echo "Комбинация $KEYS уже используется группой $owner файла $CFG. Выберите другую или снимите её там." >&2
    exit 1
fi

install -d "$DESK_DIR"
cat > "$DESK" <<EOF
[Desktop Entry]
Type=Application
Name=Touchpad: re-init
Name[ru]=Тачпад: перезапуск
Comment=Re-initialise the touchpad; press again within 2 minutes for a deeper reset
Comment[ru]=Перезапускает тачпад; повторное нажатие в течение 2 минут делает более глубокий сброс
Exec=/usr/local/bin/touchpad-reinit
Icon=input-touchpad
NoDisplay=true
X-KDE-GlobalAccel-CommandShortcut=true
EOF
kwriteconfig6 --file "$CFG" --group "$GROUP" --key _launch "$KEYS,none,Touchpad: re-init"
echo "Записано: $KEYS -> touchpad-reinit ($DESK, группа [$GROUP] в ~/.config/$CFG)"

if registered; then
    echo "KWin уже знает эту клавишу -- она работает."
elif [ "$RESTART" = 1 ]; then
    echo "Перезапускаю KWin..."
    if command -v systemd-run >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
        systemd-run --user --unit="kwin-replace-$$" --collect --quiet kwin_wayland --replace
    else
        nohup kwin_wayland --replace >/dev/null 2>&1 &
    fi
    n=0
    while [ $n -lt 40 ]; do
        sleep 0.5
        n=$((n + 1))
        if registered; then
            echo "Готово: клавиша $KEYS зарегистрирована."
            exit 0
        fi
    done
    echo "KWin перезапущен, но клавиша пока не видна через D-Bus. Проверьте нажатием." >&2
    exit 1
else
    echo "KWin читает список клавиш при своём запуске, поэтому клавиша начнёт работать после повторного входа"
    echo "в систему. Чтобы применить сейчас (экран мигнёт на секунду-две, окна останутся на месте):"
    echo "    $0 --restart-kwin"
    echo "или просто:  kwin_wayland --replace"
fi
