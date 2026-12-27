# Останавливает фоновый детектор сбоя тачпада (touchpad-watch.ps1): создаёт файл-сигнал,
# детектор замечает его в течение секунды и выходит. Сам детектор запускается
# touchpad-watch-start.vbs и ярлыком в папке «Автозагрузка».
$stop = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) 'watch.stop'
Set-Content -LiteralPath $stop -Value 'stop'
Write-Host 'Сигнал остановки отправлен. Чтобы детектор не запускался при входе в Windows, удалите ярлык "Touchpad watch" в папке Автозагрузка (Win+R -> shell:startup).'
