# Установка фиксa тачпада для Windows. Запустить в PowerShell от имени администратора:
#   правый клик по install.ps1 -> «Выполнить с помощью PowerShell»
# Создаёт две задачи планировщика: «TouchpadReinit» (перезапуск тачпада, с правами администратора,
# без запроса UAC; срабатывает при разблокировке и после выхода из сна) и «TouchpadWatch» (детектор
# сбоев и хоткей Ctrl+Alt+T; запускается при входе и каждые 5 минут, если он не работает).
$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ps  = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File'
$me  = "$env:USERDOMAIN\$env:USERNAME"
Unregister-ScheduledTask -TaskName 'TouchpadReinit' -Confirm:$false -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName 'TouchpadWatch'  -Confirm:$false -ErrorAction SilentlyContinue
$act = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "$ps `"$dir\touchpad-reinit-task.ps1`""
$trg = @(New-ScheduledTaskTrigger -AtLogOn -User $me)
Register-ScheduledTask -TaskName 'TouchpadReinit' -Action $act -Trigger $trg -Principal (New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Highest) -Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)) | Out-Null
$act  = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "$ps `"$dir\touchpad-watch.ps1`""
$trg  = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration ([TimeSpan]::MaxValue)
Register-ScheduledTask -TaskName 'TouchpadWatch' -Action $act -Trigger @(New-ScheduledTaskTrigger -AtLogOn -User $me) + $trg -Principal (New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited) -Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew) | Out-Null
Start-ScheduledTask -TaskName 'TouchpadWatch'
Write-Host 'Готово. Тачпад перезапускается клавишей Ctrl+Alt+T (уберите палец на 5 секунд).'
