<#
  Самопроверка механизма исправления тачпада. Права администратора НЕ нужны.
  Прогоняет весь путь целиком: детектор -> запрос -> задача «TouchpadReinit» (переинициализация
  тачпада, 3–5 секунд без него) -> возврат устройства -> наблюдение после возврата.
  После теста обычный детектор (с хоткеем Ctrl+Alt+T) запускается заново автоматически.
  Параметр -Deep — вместо обычной переинициализации проверить глубокий сброс
  (перезапуск I2C-контроллера тачпада).
#>
param([switch]$Deep)
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$needle = 'touchpad-wa' + 'tch.ps1'
function Detectors { @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object { $_.CommandLine -like ('*' + $needle + '*') -and $_.ProcessId -ne $PID }) }
function StopDetector {
    Set-Content -LiteralPath (Join-Path $dir 'watch.stop') -Value 'stop'
    $deadline = (Get-Date).AddSeconds(12)
    do { Start-Sleep -Milliseconds 700; $n = @(Detectors).Count } until ($n -eq 0 -or (Get-Date) -gt $deadline)
    if (Test-Path (Join-Path $dir 'watch.stop')) { Remove-Item (Join-Path $dir 'watch.stop') -Force }
}
function StartDetector { Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wscript.exe') -ArgumentList ('//B "{0}"' -f (Join-Path $dir 'touchpad-watch-start.vbs')) -WorkingDirectory $dir }
function New-Lines([string]$file, [int]$skip) { ,@(Get-Content -LiteralPath $file -Encoding UTF8 | Select-Object -Skip $skip) }

try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$ErrorActionPreference = 'Continue'
Write-Host 'Останавливаю обычный детектор...'
StopDetector
$watch = Join-Path $dir 'watch.log'
$reinit = Join-Path $dir 'reinit.log'
$wBefore = @(Get-Content -LiteralPath $watch -Encoding UTF8).Count
$rBefore = @(Get-Content -LiteralPath $reinit -Encoding UTF8).Count
$level = if ($Deep) { 2 } else { 1 }
Write-Host ("Запускаю тестовый детектор: через 4 секунды он запросит {0}..." -f $(if ($Deep) { 'глубокий сброс' } else { 'переинициализацию' }))
$p = Start-Process -FilePath powershell -WindowStyle Hidden -PassThru -WorkingDirectory $dir -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f (Join-Path $dir 'touchpad-watch.ps1')), '-SelfTestSec', '4', '-SelfTestLevel', "$level")
if (-not $p.WaitForExit(150000)) { Write-Host 'Тестовый детектор не завершился за 150 секунд — останавливаю.'; StopDetector }
Start-Sleep -Seconds 2
$w = @(New-Lines $watch $wBefore)
$r = @(New-Lines $reinit $rBefore)
Write-Host ''
Write-Host '--- watch.log (новые строки):'
$w | ForEach-Object { Write-Host "  $_" }
Write-Host '--- reinit.log (новые строки):'
$r | ForEach-Object { Write-Host "  $_" }
Write-Host ''
$res = @($w | Where-Object { $_ -match 'SELF-TEST RESULT' })
if ($res.Count -eq 0) { Write-Host 'НЕ ПРОЙДЕНО: тест не дошёл до результата (смотрите строки выше).' }
elseif ($res[-1] -match 'RESULT: PASS') { Write-Host 'ПРОЙДЕНО: запрос дошёл до задачи, тачпад переинициализирован и вернулся.' }
else { Write-Host ('НЕ ПРОЙДЕНО: ' + $res[-1]) }
Write-Host ''
Write-Host 'Запускаю обычный детектор...'
StopDetector
StartDetector
Start-Sleep -Seconds 6
Write-Host ('Обычный детектор запущен, экземпляров: {0}' -f @(Detectors).Count)
Read-Host 'Готово. Нажмите Enter, чтобы закрыть'
