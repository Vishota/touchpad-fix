<#
  Переинициализация тачпада вручную — запасной путь, если не работает хоткей Ctrl+Alt+T
  (детектор не запущен) или нужен именно глубокий сброс.

    без параметров — переинициализация тачпада (удаление узла устройства и пересканирование,
                     2–3 секунды без тачпада); то же самое делает хоткей Ctrl+Alt+T;
    -Deep          — глубокий сброс: перезапускается и I2C-контроллер, на котором висит тачпад
                     (ближе к перезагрузке, 5–10 секунд без тачпада); то же — второе нажатие
                     хоткея в течение 2 минут.

  Обычное «Отключить устройство» Windows для этого тачпада не разрешает (у него есть клавиатурный
  интерфейс, такие устройства считаются критичными). Драйверы остаются на месте.
  Нужны права администратора — подтвердите запрос UAC (можно клавиатурой: Alt+Y).
  Результат пишется в reinit.log. Если интерфейсы тачпада не вернулись — появится после перезагрузки.
#>
param([switch]$Deep)
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $PSCommandPath))
    if ($Deep) { $a += '-Deep' }
    Start-Process powershell -Verb RunAs -Wait -ArgumentList $a
    return
}
try { chcp 65001 | Out-Null; [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$ErrorActionPreference = 'Continue'
$log = Join-Path $PSScriptRoot 'reinit.log'
$before = @(Get-Content -LiteralPath $log -Encoding UTF8 -ErrorAction SilentlyContinue).Count
if ($Deep) { Write-Host 'Глубокий сброс: перезапуск I2C-контроллера тачпада...' } else { Write-Host 'Переинициализирую тачпад (удаление узла устройства и пересканирование)...' }
& (Join-Path $PSScriptRoot 'touchpad-reinit-task.ps1') -Level $(if ($Deep) { 2 } else { 1 }) -Force -Source manual | Out-Null
Write-Host ''
Write-Host 'Журнал:'
Get-Content -LiteralPath $log -Encoding UTF8 | Select-Object -Skip $before | ForEach-Object { Write-Host "  $_" }
Write-Host ''
Write-Host 'Состояние устройств тачпада:'
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'ASUE140D' } | ForEach-Object { '  {0,-10} {1,-38} {2}' -f $_.Status, $_.FriendlyName, $_.InstanceId }
Read-Host 'Готово. Нажмите Enter, чтобы закрыть'
