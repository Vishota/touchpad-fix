<#
  Системный фикс для тачпада. Нужны права администратора: скрипт сам запросует повышение (UAC),
  ответьте «Да». Если экран заблокирован — разблокируйте, иначе запрос не увидите.

  Что делает:
    1. Для контроллера «AMD GPIO Controller» снимает галочку
       «Разрешить отключение этого устройства для экономии энергии».
       Через этот контроллер идёт прерывание тачпада; с галочкой он может засыпать в простое,
       и первое касание после паузы обрабатывается с пробуждением шины. Для самого тачпада
       эта галочка уже снята (проверено), для I2C-контроллера такой настройки нет.
    2. Показывает настройки питания и состояние всех устройств цепочки тачпада.

  Откат: Диспетчер устройств -> Системные устройства -> AMD GPIO Controller ->
         вкладка «Управление электропитанием» -> вернуть галочку.
#>
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Start-Process powershell -Verb RunAs -Wait -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $PSCommandPath))
    return
}
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$ErrorActionPreference = 'Continue'

Write-Host '== 1. Питание контроллера AMD GPIO =='
$gp = Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable | Where-Object { $_.InstanceName -like 'ACPI\AMDI0030\*' }
if (-not $gp) { Write-Host 'Настройки питания у AMD GPIO Controller нет — менять нечего.' }
foreach ($g in $gp) {
    if ($g.Enable) {
        Write-Host ("{0}: отключение для экономии энергии РАЗРЕШЕНО — снимаю галочку..." -f $g.InstanceName)
        try {
            $g | Set-CimInstance -Property @{ Enable = $false }
            Write-Host '   -> готово, галочка снята.'
        } catch { Write-Host ("   -> НЕ удалось: {0}" -f $_.Exception.Message) }
    } else {
        Write-Host ("{0}: отключение для экономии энергии уже запрещено." -f $g.InstanceName)
    }
}

Write-Host ''
Write-Host '== 2. Настройки питания цепочки тачпада (состояние после изменения) =='
Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable | Where-Object { $_.InstanceName -match 'AMDI0030|AMDI0010|ASUE140D' } |
    ForEach-Object { '  {0,-26} отключение для экономии энергии разрешено: {1}' -f $_.InstanceName, $_.Enable }

Write-Host ''
Write-Host '== 3. Устройства цепочки тачпада =='
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'AMDI0010|AMDI0030|ASUE140D' } | ForEach-Object {
    $v = (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_DriverVersion' -ErrorAction SilentlyContinue).Data
    '  {0,-7} {1,-36} драйвер {2,-18} {3}' -f $_.Status, $_.FriendlyName, ($v -join ''), $_.InstanceId
}
Read-Host 'Готово. Нажмите Enter, чтобы закрыть'
