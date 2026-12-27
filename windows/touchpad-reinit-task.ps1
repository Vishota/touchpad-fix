# Re-initialises the ASUS touchpad. Runs elevated via the Task Scheduler task "TouchpadReinit":
# started by unlock / resume triggers, by touchpad-watch.ps1 (the detector, including its hotkey)
# or by hand (touchpad-restart.ps1). No console output; everything goes to reinit.log.
#
# Levels:
#   1 = remove the touchpad device node and rescan (2-3 s without touchpad);
#   2 = also remove and restart the I2C controller the touchpad hangs on - deeper reset, closer
#       to what a reboot does. Allowed only while the touchpad is that controller's only child
#       (checked at run time); otherwise level 1 is done.
# The detector may leave reinit-request.txt ("level=2 force=1 source=hotkey"); it overrides the
# defaults and is consumed here.
# Before touching anything the script waits (up to 20 s) until the touchpad has been idle for 2 s
# according to the detector (watch-state.txt), so the controller is never re-initialised under a
# finger. Without the detector running it proceeds immediately.
param([int]$Level = 1, [switch]$Force, [string]$Source = 'scheduled')
$ErrorActionPreference = 'Continue'
$log    = Join-Path $PSScriptRoot 'reinit.log'
$req    = Join-Path $PSScriptRoot 'reinit-request.txt'
$stateF = Join-Path $PSScriptRoot 'watch-state.txt'
# Touchpad device node. The tested machine (Zenbook UM3402YA) has ACPI\ASUE140D\5; other models may
# use another instance number, so fall back to any present ACPI\ASUE140D\* node. The I2C controller
# is whatever the touchpad's parent is (ACPI\AMDI0010\0 on the tested machine).
$parent = 'ACPI\ASUE140D\5'
$i2c    = 'ACPI\AMDI0010\0'
function L($m) { Add-Content -LiteralPath $log -Value ('{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $m) }
try {
    $present = @(Get-PnpDevice -PresentOnly -ErrorAction Stop)
    if (-not ($present | Where-Object { $_.InstanceId -eq $parent })) {
        $alt = $present | Where-Object { $_.InstanceId -like 'ACPI\ASUE140D\*' } | Select-Object -First 1
        if ($alt) { $parent = $alt.InstanceId }
    }
    $par = (Get-PnpDeviceProperty -InstanceId $parent -KeyName 'DEVPKEY_Device_Parent' -ErrorAction SilentlyContinue).Data
    if ($par -and ($present | Where-Object { $_.InstanceId -eq $par })) { $i2c = $par }
} catch { L ("device lookup failed, using defaults: " + $_.Exception.Message) }

# --- request file from the detector -------------------------------------------------------------
if (Test-Path -LiteralPath $req) {
    $age = 999.0
    try { $age = ((Get-Date) - (Get-Item -LiteralPath $req).LastWriteTime).TotalSeconds } catch { }
    if ($age -gt 90) { L ('stale request file ({0:n0} s old) ignored' -f $age) }
    else {
        try {
            foreach ($line in ([IO.File]::ReadAllText($req) -split "`n")) {
                if ($line -match '^\s*level\s*=\s*(\d+)') { $Level = [int]$Matches[1] }
                elseif ($line -match '^\s*force\s*=\s*(\d+)') { if ($Matches[1] -ne '0') { $Force = $true } }
                elseif ($line -match '^\s*source\s*=\s*(\w+)') { $Source = $Matches[1] }
            }
        } catch { L ("request file unreadable: " + $_.Exception.Message) }
    }
    Remove-Item -LiteralPath $req -Force -ErrorAction SilentlyContinue
}
if ($Level -lt 1) { $Level = 1 }
if ($Level -gt 2) { $Level = 2 }
L ('--- run: level {0} force={1} source={2}' -f $Level, [bool]$Force, $Source)

function Markers {
    $e = (Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable -ErrorAction SilentlyContinue | Where-Object { $_.InstanceName -like ($parent + '*') } | Select-Object -First 1).Enable
    $dp = Get-ItemProperty ('HKLM:\SYSTEM\CurrentControlSet\Enum\' + $parent + '\Device Parameters') -ErrorAction SilentlyContinue
    'MSPowerEnable={0} SelectiveSuspendOn={1} FirmwareIdentified={2}' -f $e, $dp.SelectiveSuspendOn, $dp.FirmwareIdentified
}

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { L 'ERROR: not elevated, nothing done'; exit 1 }

# --- duplicate-run guard: unlock and resume triggers fire within seconds of each other ----------
if (-not $Force) {
    $last = $null
    foreach ($line in (Get-Content -LiteralPath $log -Tail 15 -ErrorAction SilentlyContinue)) {
        if ($line -match '^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) done:') { $last = [datetime]::ParseExact($Matches[1], 'yyyy-MM-dd HH:mm:ss', [Globalization.CultureInfo]::InvariantCulture) }
    }
    if ($last -and ((Get-Date) - $last).TotalSeconds -lt 45) {
        L ('skipped: previous re-init finished {0:n0} s ago (not forced)' -f ((Get-Date) - $last).TotalSeconds)
        exit 0
    }
}
L ('before: ' + (Markers))

# --- wait until the touchpad is idle (no finger on it) -------------------------------------------
try {
    if (Test-Path -LiteralPath $stateF) {
        $deadline = (Get-Date).AddSeconds(20); $idleSince = $null; $beat = $null
        do {
            foreach ($line in [IO.File]::ReadAllLines($stateF)) {
                if ($line -match '^lastTouch=(-?\d+)') { $idleSince = [datetime]::FromFileTime([int64]$Matches[1]) }
                elseif ($line -match '^heartbeat=(-?\d+)') { $beat = [datetime]::FromFileTime([int64]$Matches[1]) }
            }
            $alive = $beat -and ((Get-Date) - $beat).TotalSeconds -lt 10
            if (-not $alive) { L 'detector not running -> no idle wait'; break }
            if ($idleSince -and ((Get-Date) - $idleSince).TotalSeconds -ge 2) { break }
            Start-Sleep -Milliseconds 500
        } while ((Get-Date) -lt $deadline)
        L ('touchpad idle since {0:HH:mm:ss}' -f $idleSince)
    } else { L 'no detector state file -> no idle wait' }
} catch { L ("idle wait skipped: " + $_.Exception.Message) }

$removedI2c = $false
if ($Level -ge 2) {
    # the deep reset restarts everything on that I2C controller: only allowed while the touchpad is its only child
    $cands = @($present | Where-Object { $_.InstanceId -like 'ACPI\*' -and $_.InstanceId -ne $parent })
    $props = @()
    if ($cands.Count -gt 0) { $props = @(Get-PnpDeviceProperty -InstanceId @($cands | ForEach-Object { $_.InstanceId }) -KeyName 'DEVPKEY_Device_Parent' -ErrorAction SilentlyContinue) }
    $others = @($props | Where-Object { $_.Data -eq $i2c } | ForEach-Object { $_.InstanceId })
    if ($others.Count -gt 0) {
        L ('level 2 skipped: the I2C controller ' + $i2c + ' also hosts ' + ($others -join ', ') + ' -> level 1 only')
    }
    else {
    L 'level 2: removing I2C controller subtree'
    pnputil /remove-device $i2c /subtree | Out-Null
    $rc = $LASTEXITCODE
    L "remove I2C controller exit code $rc"
    if ($rc -ne 0) { L 'I2C controller not removable -> falling back to level 1' }
    else {
        $removedI2c = $true
        Start-Sleep -Seconds 2
        pnputil /scan-devices | Out-Null
        L "scan-devices exit code $LASTEXITCODE"
        $deadline = (Get-Date).AddSeconds(30); $back = $false
        do {
            Start-Sleep -Seconds 2
            $back = [bool](Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -eq $i2c })
        } until ($back -or ((Get-Date) -gt $deadline))
        L ('I2C controller back: ' + $back)
    }
    }
}
if (($Level -le 1) -or -not $removedI2c) {
    pnputil /remove-device $parent /subtree | Out-Null
    $rc = $LASTEXITCODE
    L "remove-device exit code $rc"
    if ($rc -ne 0) { L 'aborted'; exit 1 }
    Start-Sleep -Seconds 2
    pnputil /scan-devices | Out-Null
    L "scan-devices exit code $LASTEXITCODE"
}
else {
    # the restarted controller brings the touchpad back by itself; if not, remove the touchpad node too
    $deadline = (Get-Date).AddSeconds(15)
    $kids = @()
    do {
        Start-Sleep -Seconds 2
        $kids = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'HID\ASUE140D*' })
    } until ($kids.Count -ge 4 -or ((Get-Date) -gt $deadline))
    L ('HID collections after the I2C restart: ' + $kids.Count)
    if ($kids.Count -lt 4) {
        pnputil /remove-device $parent /subtree | Out-Null
        L "remove-device exit code $LASTEXITCODE"
        Start-Sleep -Seconds 2
        pnputil /scan-devices | Out-Null
        L "scan-devices exit code $LASTEXITCODE"
    }
}

$deadline = (Get-Date).AddSeconds(40)
$kids = @()
do {
    Start-Sleep -Seconds 2
    $kids = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'HID\ASUE140D*' })
} until ($kids.Count -ge 4 -or ((Get-Date) -gt $deadline))
Start-Sleep -Seconds 1
$stat = ($kids | ForEach-Object { $_.Status }) -join ','
L ('HID collections: ' + $kids.Count + ' [' + $stat + ']')
try {
    Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable | Where-Object { $_.InstanceName -like ($parent + '*') -or $_.InstanceName -like ($i2c + '*') } | Set-CimInstance -Property @{ Enable = $false } -ErrorAction Stop
    L 'idle power-off disallowed for the touchpad (and I2C controller where offered)'
} catch { L ("could not change MSPower_DeviceEnable: " + $_.Exception.Message) }
$ok = ($kids.Count -ge 4) -and ($stat -eq 'OK,OK,OK,OK')
L ('done: level {0} i2c={1} result={2}' -f $Level, $removedI2c, $(if ($ok) { 'OK' } else { 'INCOMPLETE' }))
L ('after:  ' + (Markers))
if (-not $ok) { exit 2 }
