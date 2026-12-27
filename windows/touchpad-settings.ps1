<#
  Настройки тачпада (Windows Precision Touchpad). Права администратора НЕ нужны.
  Изменения применяются сразу. Все параметры можно комбинировать в одном запуске.

  Примеры (PowerShell):
    powershell -ExecutionPolicy Bypass -File .\touchpad-settings.ps1 -Show
    powershell -ExecutionPolicy Bypass -File .\touchpad-settings.ps1 -Sensitivity Medium
    powershell -ExecutionPolicy Bypass -File .\touchpad-settings.ps1 -Taps off
    powershell -ExecutionPolicy Bypass -File .\touchpad-settings.ps1 -RightClickZone off -Zoom off
    powershell -ExecutionPolicy Bypass -File .\touchpad-settings.ps1 -LeaveOnWithMouse off
    powershell -ExecutionPolicy Bypass -File .\touchpad-settings.ps1 -Reset

  Что делает каждый параметр:
    -Sensitivity Most|High|Medium|Low   чувствительность; Low сильнее всего отсекает ладонь и фантомные касания
    -Taps on|off                        клик касанием; off = клик только нажатием (убирает случайные клики)
    -TapAndDrag on|off                  перетаскивание касанием
    -RightClickZone on|off              правый клик касанием правого нижнего угла (правый клик остаётся двумя пальцами)
    -Zoom on|off                        изменение масштаба щипком
    -Pan on|off                         прокрутка/перетаскивание тремя пальцами
    -ThreeFingerTap none|search|notifications|media|middle   тройное касание
    -LeaveOnWithMouse on|off            off = тачпад выключается, когда подключена мышь
    -CursorSpeed 1..10                  скорость курсора
    -Show                               показать текущие значения
    -Reset                              вернуть значения Windows по умолчанию
#>
param(
    [switch]$Show,
    [switch]$Reset,
    [ValidateSet('Most', 'High', 'Medium', 'Low')][string]$Sensitivity,
    [ValidateSet('on', 'off')][string]$Taps,
    [ValidateSet('on', 'off')][string]$TapAndDrag,
    [ValidateSet('on', 'off')][string]$RightClickZone,
    [ValidateSet('on', 'off')][string]$Zoom,
    [ValidateSet('on', 'off')][string]$Pan,
    [ValidateSet('none', 'search', 'notifications', 'media', 'middle')][string]$ThreeFingerTap,
    [ValidateSet('on', 'off')][string]$LeaveOnWithMouse,
    [ValidateRange(1, 10)][int]$CursorSpeed
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\PrecisionTouchPad'
$sens = @{ Most = 0; High = 1; Medium = 2; Low = 3 }
$sensName = @{ 0 = 'Максимальная'; 1 = 'Высокая'; 2 = 'Средняя'; 3 = 'Низкая' }
$tap3 = @{ none = 0; search = 1; notifications = 2; media = 3; middle = 4 }
$tap3Name = @{ 0 = 'нет'; 1 = 'поиск'; 2 = 'уведомления'; 3 = 'медиа: пауза/воспроизведение'; 4 = 'средняя кнопка мыши' }

function OnOff([string]$v) { if ($v -eq 'on') { return 1 } else { return 0 } }

if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }

if ($Reset) {
    foreach ($n in 'AAPThreshold', 'TapsEnabled', 'TapAndDrag', 'RightClickZoneEnabled', 'ZoomEnabled', 'PanEnabled',
            'ThreeFingerTapEnabled', 'LeaveOnWithMouse', 'CursorSpeed', 'EnableEdgy', 'ScrollDirection') {
        Remove-ItemProperty -Path $key -Name $n -ErrorAction SilentlyContinue
    }
    Write-Host 'Настройки тачпада сброшены к значениям Windows по умолчанию.'
}

$changed = @()
if ($PSBoundParameters.ContainsKey('Sensitivity'))      { Set-ItemProperty $key -Name AAPThreshold -Value $sens[$Sensitivity];         $changed += "чувствительность = $Sensitivity" }
if ($PSBoundParameters.ContainsKey('Taps'))              { Set-ItemProperty $key -Name TapsEnabled -Value (OnOff $Taps);                $changed += "клик касанием = $Taps" }
if ($PSBoundParameters.ContainsKey('TapAndDrag'))        { Set-ItemProperty $key -Name TapAndDrag -Value (OnOff $TapAndDrag);            $changed += "перетаскивание касанием = $TapAndDrag" }
if ($PSBoundParameters.ContainsKey('RightClickZone'))    { Set-ItemProperty $key -Name RightClickZoneEnabled -Value (OnOff $RightClickZone); $changed += "правый клик углом = $RightClickZone" }
if ($PSBoundParameters.ContainsKey('Zoom'))              { Set-ItemProperty $key -Name ZoomEnabled -Value (OnOff $Zoom);                $changed += "масштабирование щипком = $Zoom" }
if ($PSBoundParameters.ContainsKey('Pan'))               { Set-ItemProperty $key -Name PanEnabled -Value (OnOff $Pan);                  $changed += "жесты тремя пальцами = $Pan" }
if ($PSBoundParameters.ContainsKey('ThreeFingerTap'))    { Set-ItemProperty $key -Name ThreeFingerTapEnabled -Value $tap3[$ThreeFingerTap]; $changed += "тройное касание = $ThreeFingerTap" }
if ($PSBoundParameters.ContainsKey('LeaveOnWithMouse'))  { Set-ItemProperty $key -Name LeaveOnWithMouse -Value (OnOff $LeaveOnWithMouse); $changed += "тачпад при подключённой мыши = $LeaveOnWithMouse" }
if ($PSBoundParameters.ContainsKey('CursorSpeed'))       { Set-ItemProperty $key -Name CursorSpeed -Value $CursorSpeed;                 $changed += "скорость курсора = $CursorSpeed" }
foreach ($c in $changed) { Write-Host "Изменено: $c" }

if ($Show -or $changed.Count -eq 0) {
    $p = Get-ItemProperty $key
    function BoolTxt($v, $default) { if ($null -eq $v) { $v = $default }; if ($v -ne 0) { 'вкл' } else { 'выкл' } }
    Write-Host ''
    Write-Host 'Текущие настройки тачпада:'
    $s = $p.AAPThreshold; if ($null -eq $s) { $s = 2 }
    Write-Host ('  Чувствительность                 : {0}' -f $sensName[[int]$s])
    Write-Host ('  Клик касанием                    : {0}' -f (BoolTxt $p.TapsEnabled 1))
    Write-Host ('  Перетаскивание касанием          : {0}' -f (BoolTxt $p.TapAndDrag 1))
    Write-Host ('  Правый клик правым нижним углом  : {0}' -f (BoolTxt $p.RightClickZoneEnabled 0))
    Write-Host ('  Масштабирование щипком           : {0}' -f (BoolTxt $p.ZoomEnabled 1))
    Write-Host ('  Жесты тремя пальцами             : {0}' -f (BoolTxt $p.PanEnabled 0))
    $t = $p.ThreeFingerTapEnabled; if ($null -eq $t) { $t = 0 }
    Write-Host ('  Тройное касание                  : {0}' -f $tap3Name[[int]$t])
    Write-Host ('  Тачпад при подключённой мыши     : {0}' -f (BoolTxt $p.LeaveOnWithMouse 0))
    $c = $p.CursorSpeed; if ($null -eq $c) { $c = 5 }
    Write-Host ('  Скорость курсора (1..10)         : {0}' -f $c)
}
