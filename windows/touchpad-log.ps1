<#
  Журнал ввода: записывает, ОТ КАКОГО устройства приходят события мыши и клавиатуры,
  чтобы понять, кто именно "сходит с ума" — тачпад, USB-мышь или что-то программное.
  Права администратора НЕ нужны. Содержимое клавиш НЕ записывается (только служебные
  клавиши, которые сам тачпад отправляет в режиме NumberPad).

  Как пользоваться: запустить, когда тачпад ведёт себя плохо (или оставить работать
  "на всякий случай"), результат — файл touchpad-input-<дата-время>.log рядом со скриптом.

    powershell -ExecutionPolicy Bypass -File .\touchpad-log.ps1            (60 секунд)
    powershell -ExecutionPolicy Bypass -File .\touchpad-log.ps1 -Seconds 300

  Как читать журнал:
    usb-VID_...            события от USB-устройства (мышь/приёмник)
    touchpad-ASUE140D...   события от тачпада, у которых видно устройство
    no-device(...)         события, которые система вставила сама: так выглядит ввод
                           от тачпада в режиме Precision, а также ввод от программ
    MOVE n=.. dx=.. dy=.. max=..   перемещение: число отчётов, сумма смещений за 0.2 с,
                           максимальный скачок за один отчёт
    L-down/L-up, R-down...         нажатия кнопок; wheel/hwheel — прокрутка
    KEY ... vk=..          клавиша, отправленная самим тачпадом (режим NumberPad)
#>
param([int]$Seconds = 60, [switch]$NoPause)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
Add-Type -AssemblyName System.Windows.Forms
Add-Type -ReferencedAssemblies System.Windows.Forms -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

public class RawInputLogger : Form
{
    const int WM_INPUT = 0x00FF;
    const uint RIDEV_INPUTSINK = 0x00000100;
    const uint RID_INPUT = 0x10000003;
    const uint RIDI_DEVICENAME = 0x20000007;

    [StructLayout(LayoutKind.Sequential)]
    struct RAWINPUTDEVICE { public ushort usUsagePage; public ushort usUsage; public uint dwFlags; public IntPtr hwndTarget; }
    [StructLayout(LayoutKind.Sequential)]
    struct RAWINPUTHEADER { public uint dwType; public uint dwSize; public IntPtr hDevice; public IntPtr wParam; }
    [StructLayout(LayoutKind.Sequential)]
    struct RAWMOUSE { public ushort usFlags; public ushort pad; public ushort usButtonFlags; public ushort usButtonData; public uint ulRawButtons; public int lLastX; public int lLastY; public uint ulExtraInformation; }
    [StructLayout(LayoutKind.Sequential)]
    struct RAWKEYBOARD { public ushort MakeCode; public ushort Flags; public ushort Reserved; public ushort VKey; public uint Message; public uint ExtraInformation; }

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool RegisterRawInputDevices(RAWINPUTDEVICE[] pRawInputDevices, uint uiNumDevices, uint cbSize);
    [DllImport("user32.dll")]
    static extern uint GetRawInputData(IntPtr hRawInput, uint uiCommand, IntPtr pData, ref uint pcbSize, uint cbSizeHeader);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern uint GetRawInputDeviceInfoW(IntPtr hDevice, uint uiCommand, IntPtr pData, ref uint pcbSize);

    class Bucket { public int Count, Dx, Dy, Max; public bool Abs; }
    class Stat { public int Moves, Buttons, Keys, MaxStep; }

    System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    System.IO.StreamWriter w;
    int secondsLeft, ticks;
    public string LogFile;
    Dictionary<IntPtr, string> nameCache = new Dictionary<IntPtr, string>();
    Dictionary<string, Stat> stats = new Dictionary<string, Stat>();
    Dictionary<string, Bucket> buckets = new Dictionary<string, Bucket>();
    int otherKeys;

    public void Init(int seconds)
    {
        secondsLeft = seconds;
        // Свойства окна задаются ДО создания handle: регистрация raw input должна указывать на итоговый handle.
        this.ShowInTaskbar = false;
        this.Opacity = 0;
        this.WindowState = FormWindowState.Minimized;
        w = new System.IO.StreamWriter(LogFile, false, System.Text.Encoding.UTF8);
        w.WriteLine("# журнал ввода, старт " + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + ", длительность " + seconds + " с");
        w.WriteLine("# MOVE n=число отчётов  dx/dy=сумма смещений за 0.2 с  max=максимальный скачок за один отчёт  abs=абсолютные координаты");
        RAWINPUTDEVICE[] d = new RAWINPUTDEVICE[2];
        d[0].usUsagePage = 1; d[0].usUsage = 2; d[0].dwFlags = RIDEV_INPUTSINK; d[0].hwndTarget = this.Handle;
        d[1].usUsagePage = 1; d[1].usUsage = 6; d[1].dwFlags = RIDEV_INPUTSINK; d[1].hwndTarget = this.Handle;
        if (!RegisterRawInputDevices(d, 2, (uint)Marshal.SizeOf(typeof(RAWINPUTDEVICE))))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        timer.Interval = 200;
        timer.Tick += new EventHandler(Tick);
        timer.Start();
    }

    void Tick(object s, EventArgs e)
    {
        ticks++;
        Flush();
        if (ticks % 5 == 0)
        {
            secondsLeft--;
            if (secondsLeft <= 0)
            {
                Finish();
                timer.Stop();
                this.Close();
            }
        }
    }

    void Flush()
    {
        foreach (KeyValuePair<string, Bucket> kv in buckets)
        {
            Bucket b = kv.Value;
            if (b.Count == 0) continue;
            LogLine(kv.Key + " MOVE n=" + b.Count + " dx=" + b.Dx + " dy=" + b.Dy + " max=" + b.Max + (b.Abs ? " abs" : ""));
        }
        buckets.Clear();
    }

    void Finish()
    {
        LogLine("# --- итоги ---");
        foreach (KeyValuePair<string, Stat> kv in stats)
            LogLine("# " + kv.Key + ": перемещения=" + kv.Value.Moves + "  макс.скачок=" + kv.Value.MaxStep + "  кнопки/прокрутка=" + kv.Value.Buttons + "  клавиши=" + kv.Value.Keys);
        LogLine("# события клавиатуры от других устройств (не записывались): " + otherKeys);
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        base.OnFormClosed(e);
        if (w != null) { w.Flush(); w.Dispose(); w = null; }
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == WM_INPUT)
        {
            try { Process(m.LParam); }
            catch (Exception ex) { w.WriteLine("# ошибка: " + ex.Message); }
        }
        base.WndProc(ref m);
    }

    Stat StatOf(string dev)
    {
        Stat s;
        if (!stats.TryGetValue(dev, out s)) { s = new Stat(); stats[dev] = s; }
        return s;
    }

    void LogLine(string s) { w.WriteLine(DateTime.Now.ToString("HH:mm:ss.fff") + "  " + s); }

    string DevName(IntPtr h)
    {
        if (h == IntPtr.Zero) return "no-device(вставлено системой: тачпад-Precision или программа)";
        string n;
        if (nameCache.TryGetValue(h, out n)) return n;
        uint size = 0;
        GetRawInputDeviceInfoW(h, RIDI_DEVICENAME, IntPtr.Zero, ref size);
        if (size == 0 || size > 4096) { n = "dev:" + h.ToInt64().ToString("X"); }
        else
        {
            IntPtr p = Marshal.AllocHGlobal((int)size * 2 + 2);
            try
            {
                GetRawInputDeviceInfoW(h, RIDI_DEVICENAME, p, ref size);
                n = Classify(Marshal.PtrToStringUni(p));
            }
            finally { Marshal.FreeHGlobal(p); }
        }
        nameCache[h] = n;
        return n;
    }

    string Classify(string raw)
    {
        if (raw == null) return "dev:unknown";
        string r = raw.ToUpperInvariant();
        int i = r.IndexOf("HID#");
        if (i >= 0)
        {
            int j = r.IndexOf('#', i + 4);
            string id = j > i ? r.Substring(i + 4, j - i - 4) : r.Substring(i + 4);
            if (id.Contains("ASUE") || id.Contains("ELAN") || id.Contains("ETD") || id.Contains("SYN")) return "touchpad-" + id;
            return "usb-" + id;
        }
        return "dev:" + (raw.Length > 100 ? raw.Substring(0, 100) : raw);
    }

    void Process(IntPtr hRawInput)
    {
        uint size = 0;
        uint hs = (uint)Marshal.SizeOf(typeof(RAWINPUTHEADER));
        if (GetRawInputData(hRawInput, RID_INPUT, IntPtr.Zero, ref size, hs) != 0 || size == 0 || size > 65536) return;
        IntPtr buf = Marshal.AllocHGlobal((int)size);
        try
        {
            if (GetRawInputData(hRawInput, RID_INPUT, buf, ref size, hs) != size) return;
            RAWINPUTHEADER h = (RAWINPUTHEADER)Marshal.PtrToStructure(buf, typeof(RAWINPUTHEADER));
            string dev = DevName(h.hDevice);
            if (h.dwType == 0)
            {
                RAWMOUSE mo = (RAWMOUSE)Marshal.PtrToStructure(new IntPtr(buf.ToInt64() + hs), typeof(RAWMOUSE));
                ushort bf = mo.usButtonFlags;
                StringBuilder sb = new StringBuilder();
                if ((bf & 0x0001) != 0) sb.Append(" L-down");
                if ((bf & 0x0002) != 0) sb.Append(" L-up");
                if ((bf & 0x0004) != 0) sb.Append(" R-down");
                if ((bf & 0x0008) != 0) sb.Append(" R-up");
                if ((bf & 0x0010) != 0) sb.Append(" M-down");
                if ((bf & 0x0020) != 0) sb.Append(" M-up");
                if ((bf & 0x0040) != 0) sb.Append(" X1-down");
                if ((bf & 0x0080) != 0) sb.Append(" X1-up");
                if ((bf & 0x0100) != 0) sb.Append(" X2-down");
                if ((bf & 0x0200) != 0) sb.Append(" X2-up");
                if ((bf & 0x0400) != 0) sb.Append(" wheel=" + (short)mo.usButtonData);
                if ((bf & 0x0800) != 0) sb.Append(" hwheel=" + (short)mo.usButtonData);
                if (sb.Length > 0) { LogLine(dev + sb.ToString()); StatOf(dev).Buttons++; }
                if (mo.lLastX != 0 || mo.lLastY != 0)
                {
                    Bucket b;
                    if (!buckets.TryGetValue(dev, out b)) { b = new Bucket(); buckets[dev] = b; }
                    b.Count++; b.Dx += mo.lLastX; b.Dy += mo.lLastY;
                    int mx = Math.Max(Math.Abs(mo.lLastX), Math.Abs(mo.lLastY));
                    if (mx > b.Max) b.Max = mx;
                    b.Abs = (mo.usFlags & 0x0001) != 0;
                    Stat s2 = StatOf(dev); s2.Moves++; if (mx > s2.MaxStep) s2.MaxStep = mx;
                }
            }
            else if (h.dwType == 1)
            {
                RAWKEYBOARD kb = (RAWKEYBOARD)Marshal.PtrToStructure(new IntPtr(buf.ToInt64() + hs), typeof(RAWKEYBOARD));
                if (dev.StartsWith("touchpad"))
                {
                    bool down = (kb.Flags & 0x0001) == 0;
                    LogLine(dev + " KEY " + (down ? "down" : "up") + " vk=0x" + kb.VKey.ToString("X2"));
                    StatOf(dev).Keys++;
                }
                else otherKeys++;
            }
        }
        finally { Marshal.FreeHGlobal(buf); }
    }
}
'@

$file = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) ('touchpad-input-{0:yyyyMMdd-HHmmss}.log' -f (Get-Date))
$f = New-Object RawInputLogger
$f.LogFile = $file
try { $f.Init($Seconds) } catch { Write-Host ("Не удалось запустить запись ввода: {0}" -f $_.Exception.Message); if (-not $NoPause) { Read-Host 'Enter — закрыть' }; exit 1 }
Write-Host ("Записываю ввод {0} с... Если проверяете фантомные события — не трогайте тачпад и мышь." -f $Seconds)
Write-Host ("Файл журнала: {0}" -f $file)
[System.Windows.Forms.Application]::Run($f)
Write-Host 'Готово. Содержимое журнала:'
Get-Content -LiteralPath $file -Encoding UTF8 | ForEach-Object { Write-Host $_ }
if (-not $NoPause) { Read-Host 'Enter — закрыть' }
