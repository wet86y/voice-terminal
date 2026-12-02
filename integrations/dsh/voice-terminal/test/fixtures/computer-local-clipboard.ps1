param([string]$FixtureDesktop)
# 私有窗口站拥有独立的系统剪贴板。先验证站和桌面身份，再运行打包的正式辅助程序。
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public static class FixtureDesktop {
    [DllImport("user32", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateWindowStation(string name, uint flags, uint access, IntPtr attributes);
    [DllImport("user32", SetLastError=true)]
    static extern bool SetProcessWindowStation(IntPtr station);
    [DllImport("user32", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateDesktop(string name, IntPtr device, IntPtr mode, uint flags, uint access, IntPtr attributes);
    [DllImport("user32", SetLastError=true)]
    static extern bool SetThreadDesktop(IntPtr desktop);
    [DllImport("user32")] static extern IntPtr GetProcessWindowStation();
    [DllImport("user32", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool GetUserObjectInformation(IntPtr handle, int index, System.Text.StringBuilder value, uint size, out uint needed);

    [DllImport("user32", SetLastError=true)] static extern bool OpenClipboard(IntPtr window);
    [DllImport("user32")] static extern bool CloseClipboard();
    [DllImport("user32")] static extern int CountClipboardFormats();
    [DllImport("user32")] static extern IntPtr GetClipboardData(uint format);
    [DllImport("user32")] static extern bool EmptyClipboard();
    [DllImport("kernel32")] static extern IntPtr GlobalLock(IntPtr data);
    [DllImport("kernel32")] static extern bool GlobalUnlock(IntPtr data);

    static void OpenTestClipboard(string stage) {
        for (int attempt = 0; ; attempt++) {
            if (OpenClipboard(IntPtr.Zero)) return;
            int code = Marshal.GetLastWin32Error();
            if (attempt == 4) throw new Win32Exception(code, stage + " OpenClipboard（打开剪贴板）失败，系统错误码 " + code);
            System.Threading.Thread.Sleep(40);
        }
    }

    // 仅在非交互窗口站且剪贴板为空时运行，结束时持锁清理本轮的唯一合成标记。
    public static void ClearOwned(string[] markers) {
        OpenTestClipboard("清理测试标记时");
        try {
            IntPtr data = GetClipboardData(13);
            IntPtr text = data == IntPtr.Zero ? IntPtr.Zero : GlobalLock(data);
            bool ours = false;
            if (text != IntPtr.Zero) {
                try { ours = Array.IndexOf(markers, Marshal.PtrToStringUni(text)) >= 0; } finally { GlobalUnlock(data); }
            }
            if (ours && !EmptyClipboard()) throw new Win32Exception();
        } finally { CloseClipboard(); }
    }

    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    struct Startup {
        public int size; public string reserved, desktop, title;
        public int x,y,width,height,cols,rows,fill,flags; public short show,extraSize;
        public IntPtr extra, input, output, error;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct ProcessInfo { public IntPtr process, thread; public int pid, tid; }
    [DllImport("kernel32", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcess(string exe, System.Text.StringBuilder command, IntPtr procAttributes,
        IntPtr threadAttributes, bool inherit, uint flags, IntPtr environment, string directory,
        ref Startup startup, out ProcessInfo info);
    [DllImport("kernel32")] static extern uint WaitForSingleObject(IntPtr handle, uint timeout);
    [DllImport("kernel32")] static extern bool GetExitCodeProcess(IntPtr handle, out int code);
    [DllImport("kernel32")] static extern IntPtr GetStdHandle(int number);
    [DllImport("kernel32")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32")] static extern bool SetHandleInformation(IntPtr handle, int mask, int flags);
    [DllImport("kernel32")] static extern uint GetCurrentThreadId();
    [DllImport("user32")] static extern IntPtr GetThreadDesktop(uint id);

    static string Name(IntPtr handle, string objectName) {
        var value = new System.Text.StringBuilder(256);
        uint needed;
        if (!GetUserObjectInformation(handle, 2, value, 512, out needed)) {
            int code = Marshal.GetLastWin32Error();
            throw new Win32Exception(code, "读取" + objectName + "名称失败，系统错误码 " + code);
        }
        return value.ToString();
    }
    public static int Run(string exe, string script) {
        IntPtr station = CreateWindowStation(null, 0, 0xF037F, IntPtr.Zero);
        if (station == IntPtr.Zero || !SetProcessWindowStation(station)) throw new Win32Exception();
        string name = "VoxLockFixture-" + Guid.NewGuid().ToString("N");
        IntPtr desktop = CreateDesktop(name, IntPtr.Zero, IntPtr.Zero, 0, 0xF01FF, IntPtr.Zero);
        if (desktop == IntPtr.Zero) throw new Win32Exception();
        var start = new Startup { size = Marshal.SizeOf(typeof(Startup)), desktop = Name(station, "父进程窗口站") + @"\" + name,
            flags = 0x100, input = GetStdHandle(-10), output = GetStdHandle(-11), error = GetStdHandle(-12) };
        foreach (IntPtr pipe in new[] {start.input, start.output, start.error})
            if (!SetHandleInformation(pipe, 1, 1)) throw new Win32Exception();
        var cmd = new System.Text.StringBuilder("\"" + exe + "\" -NoProfile -STA -NonInteractive -ExecutionPolicy Bypass -File \"" + script + "\" -FixtureDesktop " + name);
        ProcessInfo info;
        if (!CreateProcess(exe, cmd, IntPtr.Zero, IntPtr.Zero, true, 0x08000000, IntPtr.Zero, null, ref start, out info))
            throw new Win32Exception();
        try {
            WaitForSingleObject(info.process, 0xffffffff);
            int code;
            if (!GetExitCodeProcess(info.process, out code)) throw new Win32Exception();
            return code;
        } finally { CloseHandle(info.process); CloseHandle(info.thread); }
    }
    public static void Verify(string desktop) {
        if (!Name(GetProcessWindowStation(), "测试窗口站").StartsWith("Service-0x", StringComparison.OrdinalIgnoreCase)
            || Name(GetThreadDesktop(GetCurrentThreadId()), "测试桌面") != desktop)
            throw new InvalidOperationException("Unexpected test desktop");
        OpenTestClipboard("初始化测试窗口站时");
        try {
            if (CountClipboardFormats() != 0) throw new InvalidOperationException("Test station clipboard is occupied");
        } finally { CloseClipboard(); }
    }

    // 只在已核对的测试窗口站中模拟其他程序短暂持有剪贴板。
    public static void StartContentionTest(string directory) {
        string request = System.IO.Path.Combine(directory, "hold-clipboard");
        string ready = System.IO.Path.Combine(directory, "clipboard-held");
        var holder = new System.Threading.Thread(delegate () {
            while (!System.IO.File.Exists(request)) System.Threading.Thread.Sleep(10);
            if (!OpenClipboard(IntPtr.Zero)) return;
            try {
                System.IO.File.WriteAllText(ready, "held");
                var elapsed = System.Diagnostics.Stopwatch.StartNew();
                while (System.IO.File.Exists(request) && elapsed.Elapsed.TotalSeconds < 30)
                    System.Threading.Thread.Sleep(10);
            } finally {
                CloseClipboard();
                System.IO.File.Delete(ready);
            }
        });
        holder.IsBackground = true;
        holder.Start();
    }
}
"@
try {
    if (!$FixtureDesktop) {
        exit [FixtureDesktop]::Run([Diagnostics.Process]::GetCurrentProcess().MainModule.FileName, $PSCommandPath)
    }
    [FixtureDesktop]::Verify($FixtureDesktop)
    if ($env:VOXLOCK_FIXTURE_CONTENTION_DIR) {
        [FixtureDesktop]::StartContentionTest($env:VOXLOCK_FIXTURE_CONTENTION_DIR)
    }
    try { & $env:VOXLOCK_FIXTURE_DEVICE_HELPER }
    finally {
        $markers = @($env:VOXLOCK_FIXTURE_CLIPBOARD)
        if ($env:VOXLOCK_FIXTURE_CLIPBOARD_VARIANTS) {
            $markers += @(ConvertFrom-Json $env:VOXLOCK_FIXTURE_CLIPBOARD_VARIANTS)
        }
        [FixtureDesktop]::ClearOwned([string[]]$markers)
    }
} catch {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    [Console]::Error.WriteLine($_.Exception.GetBaseException().Message)
    exit 1
}
