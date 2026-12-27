# touchpad-fix — фикс тачпада ASUS Zenbook (ELAN 04F3:31B9, ASUE140D)

**Симптомы:** курсор скачет, сам прокручивает и масштабирует, один палец работает как два, тачпад «сходит с ума»,
зависает, ложные касания у краёв, phantom / ghost touch, jumping cursor.

**Подходит (скорее всего):** ASUS Zenbook 14 OLED UM3402YA, UM3402Y, UM3402HA, UM3402H, UM3402R, UM3402RC,
UM3402KA, UM3406KA, UM3405GA, UX3405MA, UM5302TA, Zenbook 14 Flip, Vivobook / ProArt с тачпадом ELAN 04F3:31B9.
Проверка: в Linux — `cat /sys/class/input/event*/device/name` должна показать строку с `04F3:31B9`; в Windows —
Диспетчер устройств → «Устройство ввода, соответствующее HID» → ASUE140D:00 04F3:31B9 Touchpad.
Ключевые слова: Linux, Windows 11, Arch, Ubuntu, KDE, Wayland, i2c-hid, hid-multitouch, libinput, ELAN, ASUE140D.

## Linux (Arch, KDE Plasma)

1. Скачайте папку `linux` (зелёная кнопка **Code → Download ZIP**), распакуйте, откройте терминал в ней.
2. `sudo sh install.sh` — введите пароль. Всё, дальше работает само.
3. `./setup-hotkey.sh` — клавиша перезапуска: **F6**. Заработает после повторного входа в систему.

Состояние: команда `touchpad-status`. Удалить: `sudo sh uninstall.sh`.

## Windows 10/11

1. Скачайте папку `windows` (**Code → Download ZIP**), распакуйте, например в `C:\touchpad`.
2. Правый клик по `install.ps1` → **Выполнить с помощью PowerShell**, подтвердите запрос администратора.
3. Если Windows запретит запуск: правый клик по `touchpad-watch.ps1` → Свойства → поставьте галочку «Разблокировать» и повторите шаг 2.

Если тачпад забесился — нажмите **Ctrl+Alt+T** и не трогайте тачпад 5 секунд. Не помогло — нажмите ещё раз.
Удалить: в PowerShell от администратора `schtasks /delete /tn TouchpadReinit /f` и `schtasks /delete /tn TouchpadWatch /f`.
