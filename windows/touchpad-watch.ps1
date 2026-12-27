<#
  Детектор сбоя тачпада, версия 2. Работает в фоне без прав администратора и без окна.

  Смотрит на сырые отчёты контроллера тачпада (не только на курсор) и на перемещения курсора.
  Признаки сбоя:
    * «телепорт»: палец не отрывался, но координата прыгает на 400+ единиц за один кадр;
    * «фантомный второй палец»: через 0,25 с после первого пальца появляется второй контакт
      далеко от первого, неподвижный, и пропадает через максимум 0,7 с (Windows из-за такого
      контакта видит двухпальцевые жесты);
    * «полёт курсора»: 650+ пикселей за 0,45 с, которых отчёты контроллера не объясняют.
  Что делает при сбое:
    1. сохраняет дамп (watch-detect-<дата>.log);
    2. ждёт, пока с тачпада уберут палец (до 2,5 с), и запускает задачу «TouchpadReinit»
       (переинициализация тачпада, без запроса UAC);
    3. 25 секунд после возврата тачпада следит: сбой повторился — запускает глубокий сброс
       (перезапуск I2C-контроллера); повторился и после него — сообщение «нужна перезагрузка»
       и пауза автоматики на 10 минут.
    Пауза между автоматическими запусками — 60 секунд.

  ХОТКЕЙ: Ctrl+Alt+T — принудительная переинициализация. Нажали ещё раз в течение 2 минут —
  глубокий сброс. Работает всегда, даже когда детектор не видит признаков сбоя.

  Управление:
    старт   — touchpad-watch-start.vbs (автозапуск — ярлык в папке «Автозагрузка»);
    стоп    — touchpad-watch-stop.ps1 (создаёт файл watch.stop, детектор видит его и выходит);
    -Observe          — только наблюдать и писать дампы, задачу не запускать;
    -SelfTestSec N    — через N секунд прогнать весь путь (запуск задачи, возврат устройства).
#>
param([int]$CooldownSec = 60, [int]$GuardSec = 25, [int]$SelfTestSec = 0, [int]$SelfTestLevel = 1, [switch]$Observe, [switch]$NoHotkey)
$ErrorActionPreference = 'Stop'
$mutex = New-Object System.Threading.Mutex($false, 'Local\TouchpadWatch')
if (-not $mutex.WaitOne(0)) { return }
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing, System.Management -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Management;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
using Microsoft.Win32;

public class Toast : Form
{
    System.Windows.Forms.Timer t;
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams
    {
        get { CreateParams cp = base.CreateParams; cp.ExStyle |= 0x08000000 | 0x00000080; return cp; }
    }
    public Toast(string text, int ms)
    {
        FormBorderStyle = FormBorderStyle.None; ShowInTaskbar = false; TopMost = true; StartPosition = FormStartPosition.Manual;
        BackColor = Color.FromArgb(24, 24, 28);
        Label lbl = new Label();
        lbl.Text = text; lbl.ForeColor = Color.White; lbl.Font = new Font("Segoe UI", 10f, FontStyle.Bold);
        lbl.AutoSize = true; lbl.Padding = new Padding(16, 9, 16, 9); lbl.BackColor = BackColor;
        Controls.Add(lbl);
        Rectangle wa = Screen.PrimaryScreen.WorkingArea;
        Size sz = lbl.PreferredSize;
        this.Size = sz;
        this.Location = new Point(wa.Left + (wa.Width - sz.Width) / 2, wa.Bottom - sz.Height - 14);
        t = new System.Windows.Forms.Timer(); t.Interval = ms; t.Tick += new EventHandler(CloseMe); t.Start();
    }
    void CloseMe(object s, EventArgs e) { t.Stop(); this.Close(); }
}

public class TouchpadWatch : Form
{
    const int WM_INPUT = 0x00FF, WM_INPUT_DEVICE_CHANGE = 0x00FE, WM_HOTKEY = 0x0312;
    const int HOT_ID = 0xB01D;
    const uint MOD_ALT = 0x0001, MOD_CONTROL = 0x0002, MOD_NOREPEAT = 0x4000;
    const uint RIDEV_INPUTSINK = 0x00000100, RIDEV_DEVNOTIFY = 0x00002000;
    const uint RID_INPUT = 0x10000003, RIDI_DEVICENAME = 0x20000007;
    const int TeleportUnits = 400;
    const int PhantomDist = 1500, PhantomMinAgeMs = 250, PhantomMaxMs = 700, PhantomMaxDisp = 180;
    const int FlightMs = 450, FlightPx = 650, FlightMinEvents = 14;

    enum State { Idle, WaitLift, Reinit, Guard, Lost }

    [StructLayout(LayoutKind.Sequential)] struct RAWINPUTDEVICE { public ushort usUsagePage; public ushort usUsage; public uint dwFlags; public IntPtr hwndTarget; }
    [StructLayout(LayoutKind.Sequential)] struct RAWINPUTHEADER { public uint dwType; public uint dwSize; public IntPtr hDevice; public IntPtr wParam; }
    [StructLayout(LayoutKind.Sequential)] struct RAWHID { public uint dwSizeHid; public uint dwCount; }
    [StructLayout(LayoutKind.Sequential)] struct RAWMOUSE { public ushort usFlags; public ushort pad; public ushort usButtonFlags; public ushort usButtonData; public uint ulRawButtons; public int lLastX; public int lLastY; public uint ulExtraInformation; }
    [StructLayout(LayoutKind.Sequential)] struct RAWKEYBOARD { public ushort MakeCode; public ushort Flags; public ushort Reserved; public ushort VKey; public uint Message; public uint ExtraInformation; }

    [DllImport("user32.dll", SetLastError = true)] static extern bool RegisterRawInputDevices(RAWINPUTDEVICE[] p, uint n, uint cbSize);
    [DllImport("user32.dll")] static extern uint GetRawInputData(IntPtr h, uint cmd, IntPtr pData, ref uint pcbSize, uint cbSizeHeader);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern uint GetRawInputDeviceInfoW(IntPtr h, uint cmd, IntPtr pData, ref uint pcbSize);
    [DllImport("user32.dll", SetLastError = true)] static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);
    [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr hWnd, int id);
    [DllImport("kernel32.dll")] static extern bool Beep(uint freq, uint dur);

    public string LogFile, StopFile, StateFile, RequestFile, DetectDir, TaskName;
    public int CooldownSec = 60, GuardSec = 25, SelfTestSec = 0, SelfTestLevel = 1;
    public bool Observe = false, NoHotkey = false;

    class Fr { public DateTime T; public string Raw; public int F1, X, Y, Sc, F8, F9, A; public string Tag; }
    class Mv { public DateTime T; public int Dx, Dy; }
    class Slot { public bool On, Cand; public DateTime T0, TLast; public int X0, Y0, X, Y, Frames, MaxDisp, OtherX, OtherY; }

    Queue<Fr> fr = new Queue<Fr>();
    Queue<Mv> mv = new Queue<Mv>();
    Queue<Mv> mvh = new Queue<Mv>();
    Queue<string> ex = new Queue<string>();
    Dictionary<int, Slot> slots = new Dictionary<int, Slot>();
    Dictionary<IntPtr, string> nameCache = new Dictionary<IntPtr, string>();
    Dictionary<IntPtr, bool> isTouch = new Dictionary<IntPtr, bool>();
    System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    StreamWriter log;
    State state = State.Idle;
    DateTime startUp = DateTime.Now, lastStatus = DateTime.MinValue, lastStateWrite = DateTime.MinValue;
    DateTime lastAuto = DateTime.MinValue, lastLaunch = DateTime.Now.AddMinutes(-10);
    DateTime waitStart, reinitStart, removalAt, guardEnd, lostSince, lastTouch = DateTime.Now, giveUpUntil = DateTime.MinValue;
    int reqLevel = 1; bool reqForced; string reqReason = "";
    bool removalSeen, hotRegistered, selftestFired; int launchRetries, guardReports; Process schtask;
    DateTime lastDevEvent = DateTime.MinValue;
    int candOtherDisp; bool candOtherLifted;
    int hidTotal, tpMoves, usbMoves, maxStepSeen, f9Bit6, a30, anomalies, reinitCount, keyFromTp; bool hidRegistered;

    public bool Init()
    {
        this.ShowInTaskbar = false;
        this.Opacity = 0;
        this.WindowState = FormWindowState.Minimized;
        if (File.Exists(StopFile)) File.Delete(StopFile);
        log = new StreamWriter(LogFile, true, Encoding.UTF8);
        log.AutoFlush = true;
        Log("start v2: rules = teleport>" + TeleportUnits + " units/frame, phantom 2nd contact, cursor flight " + FlightPx + " px/" + FlightMs + " ms; cooldown " + CooldownSec + " s; guard " + GuardSec + " s; task " + TaskName
            + (Observe ? "; OBSERVE ONLY (the task is never started)" : "") + (SelfTestSec > 0 ? "; SELF-TEST in " + SelfTestSec + " s" : ""));
        ushort[,] usages = new ushort[2, 2] { { 1, 2 }, { 0x0D, 0x05 } };
        bool okAll = true;
        for (int i = 0; i < 2; i++)
        {
            RAWINPUTDEVICE[] one = new RAWINPUTDEVICE[1];
            one[0].usUsagePage = usages[i, 0]; one[0].usUsage = usages[i, 1]; one[0].dwFlags = RIDEV_INPUTSINK | RIDEV_DEVNOTIFY; one[0].hwndTarget = this.Handle;
            bool ok = RegisterRawInputDevices(one, 1, (uint)Marshal.SizeOf(typeof(RAWINPUTDEVICE)));
            Log("register usage page 0x" + usages[i, 0].ToString("X") + " usage 0x" + usages[i, 1].ToString("X2") + " -> " + (ok ? "ok" : ("FAILED err " + Marshal.GetLastWin32Error())));
            if (!ok) okAll = false;
        }
        hidRegistered = okAll;
        if (!okAll) { Log("init failed, exiting"); log.Dispose(); log = null; return false; }
        if (!NoHotkey)
        {
            hotRegistered = RegisterHotKey(this.Handle, HOT_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x54);
            Log("hotkey Ctrl+Alt+T -> " + (hotRegistered ? "ok" : ("FAILED err " + Marshal.GetLastWin32Error())));
        }
        timer.Interval = 200;
        timer.Tick += new EventHandler(Tick);
        timer.Start();
        return true;
    }

    void Tick(object s, EventArgs e)
    {
        if (File.Exists(StopFile))
        {
            try { File.Delete(StopFile); } catch { }
            Log("stop file found -> exit");
            timer.Stop();
            this.Close();
            return;
        }
        DateTime now = DateTime.Now;
        if (SelfTestSec > 0 && !selftestFired && (now - startUp).TotalSeconds >= SelfTestSec)
        {
            selftestFired = true;
            Log("SELF-TEST: simulating a fault -> full path (request, task, removal, arrival, guard)");
            Dump("self-test");
            RequestReinit(SelfTestLevel, true, "self-test");
        }
        if (schtask != null)
        {
            try { if (schtask.HasExited) { Log("schtasks exit code " + schtask.ExitCode); schtask.Dispose(); schtask = null; } }
            catch { schtask = null; }
        }
        if (state == State.WaitLift)
        {
            if (!AnyContactOn() || (now - waitStart).TotalMilliseconds > 2500) Launch();
        }
        else if (state == State.Reinit)
        {
            if (!removalSeen)
            {
                if ((now - reinitStart).TotalMilliseconds > 5000 && launchRetries < 2 && File.Exists(RequestFile))
                {
                    launchRetries++; reinitStart = now;
                    Log("request not consumed after 5 s -> starting the task again (retry " + launchRetries + ")");
                    RunTask();
                }
                else if ((now - reinitStart).TotalSeconds > 25) Fail("no device removal within 25 s (task did not react)");
            }
            else if ((now - removalAt).TotalSeconds > 45) Fail("touchpad did not come back within 45 s");
        }
        else if (state == State.Guard)
        {
            if (now > guardEnd)
            {
                Log("guard passed: no anomalies " + GuardSec + " s after re-init, touchpad reports during guard: " + guardReports);
                state = State.Idle;
                if (SelfTestSec > 0) SelfTestDone("PASS (full path executed)");
            }
        }
        else if (state == State.Lost)
        {
            if ((now - lostSince).TotalSeconds > 45)
            {
                Log("touchpad removed and not back after 45 s -> requesting deep reset");
                RequestReinit(2, true, "touchpad did not return");
            }
        }
        if ((now - lastStatus).TotalSeconds >= 300) { lastStatus = now; Log(Status()); }
        if ((now - lastStateWrite).TotalMilliseconds >= 1000) { lastStateWrite = now; WriteState(); }
    }

    string Markers()
    {
        string en = "?", ss = "?", fw = "?";
        try
        {
            using (ManagementObjectSearcher s = new ManagementObjectSearcher("root\\wmi", "SELECT InstanceName, Enable FROM MSPower_DeviceEnable"))
            using (ManagementObjectCollection col = s.Get())
            {
                foreach (ManagementObject mo in col) { string n = "" + mo["InstanceName"]; if (n.StartsWith("ACPI\\ASUE140D")) { en = "" + mo["Enable"]; break; } }
            }
        }
        catch (Exception) { en = "err"; }
        using (RegistryKey root = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Enum\ACPI\ASUE140D"))
        {
            if (root != null)
            {
                foreach (string sub in root.GetSubKeyNames())
                {
                    using (RegistryKey k = root.OpenSubKey(sub + @"\Device Parameters"))
                    {
                        if (k == null) continue;
                        object a = k.GetValue("SelectiveSuspendOn"); object b = k.GetValue("FirmwareIdentified");
                        ss = a == null ? "absent" : a.ToString(); fw = b == null ? "absent" : b.ToString();
                        break;
                    }
                }
                if (ss == "?") { ss = "nokey"; fw = "nokey"; }
            }
            else { ss = "nokey"; fw = "nokey"; }
        }
        return "MSPowerEnable=" + en + " SelectiveSuspendOn=" + ss + " FirmwareIdentified=" + fw;
    }

    string Status()
    {
        string mode = hidTotal > 0 ? " f9bit6=" + (100 * f9Bit6 / Math.Max(1, hidTotal)) + "% a30=" + (100 * a30 / Math.Max(1, hidTotal)) + "%" : "";
        return "status: hidReports=" + hidTotal + " cursorMoves=" + tpMoves + " usbMoves=" + usbMoves + " maxCursorStep=" + maxStepSeen + mode
            + " anomalies=" + anomalies + " reinits=" + reinitCount + " keysFromTouchpad=" + keyFromTp + " state=" + state + " " + Markers();
    }

    void WriteState()
    {
        try { File.WriteAllText(StateFile, "heartbeat=" + DateTime.Now.ToFileTime() + "\nlastTouch=" + lastTouch.ToFileTime() + "\nstate=" + state + "\n"); }
        catch { }
    }

    void Log(string s) { if (log != null) log.WriteLine(DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + s); }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        base.OnFormClosed(e);
        try { if (hotRegistered) UnregisterHotKey(this.Handle, HOT_ID); } catch { }
        try { File.Delete(StateFile); } catch { }
        if (log != null) { log.Dispose(); log = null; }
    }

    protected override void WndProc(ref Message m)
    {
        try
        {
            if (m.Msg == WM_INPUT) HandleInput(m.LParam);
            else if (m.Msg == WM_HOTKEY && m.WParam.ToInt32() == HOT_ID) OnHotkey();
            else if (m.Msg == WM_INPUT_DEVICE_CHANGE) OnDeviceChange(m.WParam.ToInt32(), m.LParam);
        }
        catch (Exception exx) { Log("error: " + exx.Message); }
        base.WndProc(ref m);
    }

    void ToastShow(string text, int ms)
    {
        try { Toast t = new Toast(text, ms); t.Show(); }
        catch (Exception exx) { Log("toast failed: " + exx.Message); }
    }

    string DevName(IntPtr h)
    {
        if (h == IntPtr.Zero) return "no-device";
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
                string raw = Marshal.PtrToStringUni(p) ?? "";
                string r = raw.ToUpperInvariant();
                int i = r.IndexOf("HID#");
                if (i >= 0) { int j = r.IndexOf('#', i + 4); n = j > i ? r.Substring(i + 4, j - i - 4) : r.Substring(i + 4); }
                else n = raw.Length > 60 ? raw.Substring(0, 60) : raw;
            }
            finally { Marshal.FreeHGlobal(p); }
        }
        nameCache[h] = n;
        return n;
    }

    void OnDeviceChange(int evt, IntPtr h)
    {
        string nm = DevName(h);
        if (nm.IndexOf("ASUE140D") < 0) return;
        DateTime now = DateTime.Now;
        if (now - lastDevEvent < TimeSpan.FromMilliseconds(1200)) return;   // the collections of one device report together
        lastDevEvent = now;
        if (evt == 2)
        {
            if (state == State.Reinit) { removalSeen = true; removalAt = now; Log("touchpad removed (re-init in progress)"); }
            else { state = State.Lost; lostSince = now; Log("touchpad removed (by the scheduled task or the system)"); }
            ex.Enqueue(Stamp() + " DEVICE removed");
        }
        else
        {
            ex.Enqueue(Stamp() + " DEVICE arrived");
            if (state == State.Reinit)
            {
                state = State.Guard; guardEnd = now.AddSeconds(GuardSec); guardReports = 0; ResetSlots();
                Beep(880, 70); Beep(1320, 90);
                Log("touchpad is back " + (now - removalAt).TotalSeconds.ToString("0.0") + " s after removal; watching for " + GuardSec + " s");
                ToastShow("Тачпад: перезапущен", 2200);
            }
            else if (state == State.Lost) { state = State.Idle; Log("touchpad is back (after an unexpected removal)"); }
            else Log("touchpad re-appeared (state " + state + ")");
        }
        Trim(ex, 300);
    }

    void HandleInput(IntPtr hRawInput)
    {
        uint size = 0;
        uint hs = (uint)Marshal.SizeOf(typeof(RAWINPUTHEADER));
        if (GetRawInputData(hRawInput, RID_INPUT, IntPtr.Zero, ref size, hs) != 0 || size == 0 || size > 65536) return;
        IntPtr buf = Marshal.AllocHGlobal((int)size);
        try
        {
            if (GetRawInputData(hRawInput, RID_INPUT, buf, ref size, hs) != size) return;
            RAWINPUTHEADER h = (RAWINPUTHEADER)Marshal.PtrToStructure(buf, typeof(RAWINPUTHEADER));
            IntPtr body = new IntPtr(buf.ToInt64() + hs);
            if (h.dwType == 0)
            {
                RAWMOUSE mo = (RAWMOUSE)Marshal.PtrToStructure(body, typeof(RAWMOUSE));
                if (mo.lLastX == 0 && mo.lLastY == 0) return;
                int step = Math.Max(Math.Abs(mo.lLastX), Math.Abs(mo.lLastY));
                if (h.hDevice != IntPtr.Zero) { usbMoves++; return; }
                tpMoves++;
                if (step > maxStepSeen) maxStepSeen = step;
                OnCursor(DateTime.Now, mo.lLastX, mo.lLastY);
            }
            else if (h.dwType == 2)
            {
                RAWHID rh = (RAWHID)Marshal.PtrToStructure(body, typeof(RAWHID));
                int per = (int)rh.dwSizeHid, cnt = (int)rh.dwCount;
                if (per <= 0 || per > 256 || cnt <= 0 || cnt > 64) return;
                bool tp;
                if (!isTouch.TryGetValue(h.hDevice, out tp)) { tp = DevName(h.hDevice).IndexOf("ASUE140D") >= 0; isTouch[h.hDevice] = tp; }
                if (!tp) return;
                byte[] b = new byte[per];
                StringBuilder sb = new StringBuilder(per * 2);
                for (int i = 0; i < cnt; i++)
                {
                    Marshal.Copy(new IntPtr(body.ToInt64() + 8 + (long)i * per), b, 0, per);
                    sb.Length = 0;
                    for (int j = 0; j < per; j++) sb.Append(b[j].ToString("X2"));
                    hidTotal++;
                    if (per == 14 && b[0] == 4) OnReport(DateTime.Now, b, sb.ToString());
                }
            }
            else if (h.dwType == 1)
            {
                bool tp;
                if (!isTouch.TryGetValue(h.hDevice, out tp)) { tp = DevName(h.hDevice).IndexOf("ASUE140D") >= 0; isTouch[h.hDevice] = tp; }
                if (!tp) return;
                RAWKEYBOARD kb = (RAWKEYBOARD)Marshal.PtrToStructure(body, typeof(RAWKEYBOARD));
                keyFromTp++;
                ex.Enqueue(Stamp() + " KEY from touchpad make=" + kb.MakeCode.ToString("X2") + " vk=" + kb.VKey + (((kb.Flags & 1) != 0) ? " up" : " DOWN"));
                Trim(ex, 300);
            }
        }
        finally { Marshal.FreeHGlobal(buf); }
    }

    static string Stamp() { return DateTime.Now.ToString("HH:mm:ss.fff"); }
    static void Trim(Queue<string> q, int n) { while (q.Count > n) q.Dequeue(); }

    // ---------------- cursor ----------------
    void OnCursor(DateTime t, int dx, int dy)
    {
        Mv m = new Mv(); m.T = t; m.Dx = dx; m.Dy = dy;
        mv.Enqueue(m); while (mv.Count > 1500) mv.Dequeue();
        mvh.Enqueue(m); while (mvh.Count > 1200) mvh.Dequeue();
        while (mvh.Count > 0 && (t - mvh.Peek().T).TotalMilliseconds > 4000) mvh.Dequeue();
        while (mv.Count > 0 && (t - mv.Peek().T).TotalMilliseconds > FlightMs) mv.Dequeue();
        int n = 0, path = 0;
        foreach (Mv x in mv) { n++; path += Math.Max(Math.Abs(x.Dx), Math.Abs(x.Dy)); }
        if (n < FlightMinEvents || path < FlightPx) return;
        if (!hidRegistered) { Anomaly("cursor flight: " + path + " px in " + FlightMs + " ms, no touchpad data"); return; }
        int units = 0, frames = 0; DateTime from = t.AddMilliseconds(-550);
        Fr prev = null;
        foreach (Fr f in fr)
        {
            if (f.T < from) { prev = f; continue; }
            if (prev != null && ((prev.F1 & 2) != 0) && ((f.F1 & 2) != 0) && (((f.F1 >> 4) & 0xF) == ((prev.F1 >> 4) & 0xF))) units += Math.Max(Math.Abs(f.X - prev.X), Math.Abs(f.Y - prev.Y));
            prev = f; frames++;
        }
        if ((long)units * 55 / 100 + 80 < path)
            Anomaly("cursor flight: " + path + " px in " + FlightMs + " ms while touchpad reports explain at most " + units + " units (" + frames + " frames)");
    }

    // ---------------- touchpad reports ----------------
    void ResetSlots()
    {
        slots.Clear(); fr.Clear(); mv.Clear(); mvh.Clear(); candOtherDisp = 0; candOtherLifted = false;
    }

    bool AnyContactOn()
    {
        DateTime now = DateTime.Now;
        foreach (Slot s in slots.Values) if (s.On && (now - s.TLast).TotalMilliseconds < 150) return true;
        return false;
    }

    void OnReport(DateTime t, byte[] b, string raw)
    {
        int f1 = b[1]; int x = b[2] | (b[3] << 8); int y = b[4] | (b[5] << 8); int sc = b[6] | (b[7] << 8); int f8 = b[8]; int f9 = b[9]; int a = b[10];
        int id = (f1 >> 4) & 0xF; bool tip = (f1 & 2) != 0;
        if ((f9 & 0x40) != 0) f9Bit6++;
        if (a == 0x30) a30++;
        Fr f = new Fr(); f.T = t; f.Raw = raw; f.F1 = f1; f.X = x; f.Y = y; f.Sc = sc; f.F8 = f8; f.F9 = f9; f.A = a;
        fr.Enqueue(f); while (fr.Count > 1500) fr.Dequeue();
        if (state == State.Guard) guardReports++;
        if (tip) lastTouch = t;

        Slot s;
        if (!slots.TryGetValue(id, out s)) { s = new Slot(); slots[id] = s; }
        foreach (KeyValuePair<int, Slot> kv in slots)
            if (kv.Key != id && kv.Value.On && (t - kv.Value.TLast).TotalMilliseconds > 120)
            {
                kv.Value.On = false;                      // stopped reporting without a lift frame
                if (kv.Value.Cand) EndCandidate(kv.Value, t, true); else candOtherLifted = true;
            }
        Slot other = null;
        foreach (KeyValuePair<int, Slot> kv in slots) if (kv.Key != id && kv.Value.On) other = kv.Value;

        if (tip)
        {
            // a slot that has been silent for a while started a new contact: the controller does not always
            // report a lift frame (a resting finger just stops producing reports), so a position change after
            // a pause is not a teleport
            if (s.On && (t - s.TLast).TotalMilliseconds > 150) s.On = false;
            if (!s.On)
            {
                s.On = true; s.T0 = t; s.X0 = x; s.Y0 = y; s.X = x; s.Y = y; s.Frames = 0; s.MaxDisp = 0; s.Cand = false;
                if (other != null && (t - other.T0).TotalMilliseconds >= PhantomMinAgeMs && Dist(x, y, other.X, other.Y) >= PhantomDist)
                {
                    s.Cand = true; s.OtherX = other.X; s.OtherY = other.Y; candOtherDisp = 0; candOtherLifted = false;
                    f.Tag = "PHANTOM?";
                }
            }
            else
            {
                int d = Math.Max(Math.Abs(x - s.X), Math.Abs(y - s.Y));
                s.Frames++;
                if (d > TeleportUnits)
                {
                    f.Tag = "TELEPORT";
                    Anomaly("teleport: contact " + id + " jumped " + d + " units in one frame (" + s.X + "," + s.Y + ")->(" + x + "," + y + ")");
                }
                int disp = Math.Max(Math.Abs(x - s.X0), Math.Abs(y - s.Y0)); if (disp > s.MaxDisp) s.MaxDisp = disp;
                s.X = x; s.Y = y;
            }
            s.TLast = t;
            if (other != null && other.Cand)
            {
                int od = Math.Max(Math.Abs(x - other.OtherX), Math.Abs(y - other.OtherY)); if (od > candOtherDisp) candOtherDisp = od;
            }
        }
        else if (s.On)
        {
            s.On = false; s.X = x; s.Y = y; f.Tag = "lift";
            if (other != null && other.Cand) candOtherLifted = true;
            EndCandidate(s, t, false);
        }
    }

    static int Dist(int x1, int y1, int x2, int y2) { return Math.Max(Math.Abs(x1 - x2), Math.Abs(y1 - y2)); }

    void EndCandidate(Slot s, DateTime t, bool silent)
    {
        if (!s.Cand) return;
        s.Cand = false;
        double ms = (t - s.T0).TotalMilliseconds;
        if (ms <= PhantomMaxMs && s.MaxDisp <= PhantomMaxDisp && (candOtherDisp >= 150 || candOtherLifted))
            Anomaly("phantom second contact at (" + s.X0 + "," + s.Y0 + ") for " + s.Frames + " frames while the finger was already down; the finger moved " + candOtherDisp + " units meanwhile");
        else Log("candidate phantom contact at (" + s.X0 + "," + s.Y0 + ") rejected: " + (int)ms + " ms, moved " + s.MaxDisp + ", finger moved " + candOtherDisp);
    }

    // ---------------- decisions ----------------
    void Anomaly(string reason)
    {
        anomalies++;
        ex.Enqueue(Stamp() + " ANOMALY " + reason); Trim(ex, 300);
        if (state == State.Guard)
        {
            Log("ANOMALY again " + (DateTime.Now - removalAt).TotalSeconds.ToString("0") + " s after re-init: " + reason);
            Dump("recurred after level " + reqLevel + ": " + reason);
            if (reqLevel >= 2) Fail("still faulty after the deep reset: " + reason);
            else RequestReinit(2, true, "recurred after level 1: " + reason);
            return;
        }
        if (state != State.Idle) { Log("ANOMALY ignored while " + state + ": " + reason); return; }
        Log("ANOMALY: " + reason);
        Dump(reason);
        RequestReinit(1, false, reason);
    }

    void RequestReinit(int level, bool forced, string reason)
    {
        DateTime now = DateTime.Now;
        if (state != State.Idle && state != State.Guard && state != State.Lost) { Log("re-init request ignored while " + state + ": " + reason); return; }
        if (!forced)
        {
            if (now < giveUpUntil) { Log("auto re-init suspended after a failure until " + giveUpUntil.ToString("HH:mm:ss") + ": " + reason); return; }
            if ((now - lastAuto).TotalSeconds < CooldownSec) { Log("cooldown, ignored: " + reason); return; }
            lastAuto = now;
        }
        reqLevel = level; reqForced = forced; reqReason = reason; waitStart = now;
        state = State.WaitLift;
    }

    void Launch()
    {
        state = State.Reinit; reinitStart = DateTime.Now; lastLaunch = reinitStart; removalSeen = false; launchRetries = 0; reinitCount++;
        try { File.WriteAllText(RequestFile, "level=" + reqLevel + "\nforce=" + (reqForced ? 1 : 0) + "\nsource=watch\n"); }
        catch (Exception exx) { Fail("cannot write the request file: " + exx.Message); return; }
        Log("RE-INIT requested: level " + reqLevel + ", forced=" + reqForced + " (" + reqReason + ")");
        if (Observe) { Log("OBSERVE: the task is not started"); state = State.Idle; return; }
        ToastShow(reqLevel >= 2 ? "Тачпад: глубокий сброс…" : "Тачпад: перезапуск…", 4000);
        RunTask();
    }

    void RunTask()
    {
        try
        {
            ProcessStartInfo psi = new ProcessStartInfo("schtasks.exe", "/run /tn \"" + TaskName + "\"");
            psi.UseShellExecute = false; psi.CreateNoWindow = true;
            schtask = Process.Start(psi);
        }
        catch (Exception exx) { Log("could not start the task: " + exx.Message); }
    }

    void Fail(string why)
    {
        Log("RE-INIT FAILED: " + why);
        giveUpUntil = DateTime.Now.AddMinutes(10);
        state = State.Idle;
        if (!Observe) { Beep(330, 350); ToastShow("Тачпад не исправился — нужна перезагрузка", 8000); }
        if (SelfTestSec > 0) SelfTestDone("FAIL: " + why);
    }

    void SelfTestDone(string result)
    {
        Log("SELF-TEST RESULT: " + result);
        WriteState();
        timer.Stop();
        this.Close();
    }

    void OnHotkey()
    {
        Beep(1400, 60);
        DateTime now = DateTime.Now;
        int level = ((now - lastLaunch).TotalSeconds < 120) ? Math.Min(2, reqLevel + 1) : 1;
        Log("HOTKEY Ctrl+Alt+T -> level " + level + (level >= 2 ? " (second press: deep reset)" : ""));
        Dump("hotkey");
        if (Observe) { Log("OBSERVE: the task is not started"); return; }
        if (state == State.WaitLift || state == State.Reinit) { Log("hotkey during a running re-init: ignored"); ToastShow("Тачпад уже перезапускается", 2000); return; }
        RequestReinit(level, true, "hotkey");
    }

    void Dump(string reason)
    {
        string dump = Path.Combine(DetectDir, "watch-detect-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") + ".log");
        try
        {
            using (StreamWriter w = new StreamWriter(dump, false, Encoding.UTF8))
            {
                w.WriteLine("# detection " + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + ": " + reason);
                w.WriteLine("# state=" + state + " lastLevel=" + reqLevel + " reinits=" + reinitCount + " anomalies=" + anomalies);
                w.WriteLine("# " + Markers());
                w.WriteLine("# f9bit6 reports=" + f9Bit6 + " a30 reports=" + a30 + " keysFromTouchpad=" + keyFromTp);
                w.WriteLine("# events (device changes, keys from the touchpad, anomalies):");
                foreach (string s in ex) w.WriteLine(s);
                w.WriteLine("# cursor moves from the touchpad, last 4 s (oldest first):");
                foreach (Mv m in mvh) w.WriteLine(m.T.ToString("HH:mm:ss.fff") + " dx=" + m.Dx + " dy=" + m.Dy);
                w.WriteLine("# touchpad reports decoded (oldest first):");
                List<Fr> all = new List<Fr>(fr);
                Fr prev = null;
                for (int i = Math.Max(0, all.Count - 400); i < all.Count; i++)
                {
                    Fr f = all[i];
                    string d = "";
                    if (i > Math.Max(0, all.Count - 400) && ((prev.F1 & 2) != 0) && ((f.F1 & 2) != 0) && (((f.F1 >> 4) & 0xF) == ((prev.F1 >> 4) & 0xF)))
                        d = " delta=" + Math.Max(Math.Abs(f.X - prev.X), Math.Abs(f.Y - prev.Y));
                    w.WriteLine("# " + f.T.ToString("HH:mm:ss.fff") + " f1=" + f.F1.ToString("X2") + " x=" + f.X + " y=" + f.Y + " scan=" + f.Sc.ToString("X4") + " f8=" + f.F8.ToString("X2") + " f9=" + f.F9.ToString("X2") + " a=" + f.A.ToString("X2") + d + (f.Tag != null ? " <<" + f.Tag : ""));
                    prev = f;
                }
                w.WriteLine("# last raw touchpad HID reports, oldest first:");
                for (int i = Math.Max(0, all.Count - 700); i < all.Count; i++) w.WriteLine(all[i].Raw);
            }
            try
            {
                string[] old = Directory.GetFiles(DetectDir, "watch-detect-*.log");
                if (old.Length > 60) { Array.Sort(old); for (int i = 0; i < old.Length - 60; i++) File.Delete(old[i]); }
            }
            catch { }
        }
        catch (Exception exx) { Log("dump failed: " + exx.Message); }
        Log("dump -> " + Path.GetFileName(dump));
    }
}
'@

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$w = New-Object TouchpadWatch
$w.LogFile = Join-Path $dir 'watch.log'
$w.StopFile = Join-Path $dir 'watch.stop'
$w.StateFile = Join-Path $dir 'watch-state.txt'
$w.RequestFile = Join-Path $dir 'reinit-request.txt'
$w.DetectDir = $dir
$w.TaskName = 'TouchpadReinit'
$w.CooldownSec = $CooldownSec
$w.GuardSec = $GuardSec
$w.SelfTestSec = $SelfTestSec
$w.SelfTestLevel = $SelfTestLevel
$w.Observe = [bool]$Observe
$w.NoHotkey = [bool]$NoHotkey
if ($w.Init()) { [System.Windows.Forms.Application]::Run($w) }
if ($SelfTestSec -gt 0) { Get-Content -LiteralPath $w.LogFile -Encoding UTF8 -Tail 14 | ForEach-Object { Write-Output $_ } }
