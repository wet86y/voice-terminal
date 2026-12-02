#Requires -Version 5.1
<#
  设备桌面辅助进程（Windows PowerShell 5.1）。

  派生自 pureexe/dsh-windows-remote-ssh 固定提交
  b640f268c1e1ee1134e6fa5b51f15736b2bab26b。
  保留许可证和版权声明：dsh-windows-remote-ssh-MIT.txt。
  改造为受管父进程使用的常驻二进制管道；不创建计划任务。

  受管父进程通过标准输入和输出传递四字节大端长度及 UTF-8 JSON（结构化数据）。
  同一进程串行处理桌面操作；此协议不直接暴露给网络或模型。

  Nothing here is pre-installed beyond stock Windows: only .NET Framework
  types already on the box (UIAutomationClient/Types, System.Drawing) and
  user32/kernel32 P/Invoke. No third-party modules, no Python, no helper EXE.

  This file is NOT a security boundary by itself - the harness-side
  freshness check, approval gate, and process-identity check are (see
  src/actions.ts). This script only refuses to invent global input: actions
  address one window by handle, and it never moves the physical mouse cursor
  or steals keyboard focus unless the caller explicitly set focusFallback.

  Operations: windows, apps, shot, tree, snapshot, click, type, scroll, key,
  move, windowControl, invokePattern, readText, readTable, launch,
  powershell, clipboard, process, displays, notify.
#>
param()

$ErrorActionPreference = 'Stop'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$DeviceInput = [Console]::OpenStandardInput() # DeviceInput（受管父进程输入管道）。
$DeviceOutput = [Console]::OpenStandardOutput() # DeviceOutput（受管父进程输出管道）。
$DeviceMaxMessage = 8 * 1024 * 1024 # DeviceMaxMessage（单条管道消息最大字节数）。

# ---------------------------------------------------------------------------
# Win32 interop (one Add-Type block; PS 5.1-safe C#).
# ---------------------------------------------------------------------------
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class DshRemoteWin32 {
  public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

  [DllImport("user32.dll")]
  public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

  [DllImport("user32.dll", CharSet = CharSet.Unicode)]
  public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int count);

  [DllImport("user32.dll", CharSet = CharSet.Unicode)]
  public static extern int GetClassName(IntPtr hWnd, StringBuilder text, int count);

  [DllImport("user32.dll")]
  public static extern bool IsWindowVisible(IntPtr hWnd);

  [DllImport("user32.dll")]
  public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);

  [DllImport("user32.dll")]
  public static extern bool GetClientRect(IntPtr hWnd, out RECT rect);

  [DllImport("user32.dll")]
  public static extern bool ScreenToClient(IntPtr hWnd, ref POINT point);

  [DllImport("user32.dll")]
  private static extern bool ClientToScreen(IntPtr hWnd, ref POINT point);

  [DllImport("user32.dll")]
  private static extern IntPtr ChildWindowFromPointEx(IntPtr parent, POINT point, uint flags);

  [DllImport("user32.dll")]
  private static extern bool IsChild(IntPtr parent, IntPtr child);

  // A posted mouse message on a dialog is not forwarded to its child controls.
  public static IntPtr DialogClickTarget(IntPtr dialog, ref POINT point) {
    IntPtr target = dialog;
    uint owner;
    if (GetWindowThreadProcessId(dialog, out owner) == 0)
      throw new InvalidOperationException("目标对话框已失效。");
    for (;;) {
      // Skip invisible, disabled and transparent child windows within this dialog.
      IntPtr child = ChildWindowFromPointEx(target, point, 1 | 2 | 4);
      if (child == IntPtr.Zero || child == target) return target;
      uint pid;
      if (!IsChild(dialog, child) || GetWindowThreadProcessId(child, out pid) == 0 || pid != owner)
        throw new InvalidOperationException("点击位置的控件不属于原对话框进程。");
      RECT rect;
      if (!ClientToScreen(target, ref point) || !ScreenToClient(child, ref point) ||
          !GetClientRect(child, out rect) || point.X < 0 || point.Y < 0 ||
          point.X >= rect.Right || point.Y >= rect.Bottom)
        throw new InvalidOperationException("点击位置超出对话框控件的客户区。");
      target = child;
    }
  }

  [DllImport("user32.dll")]
  public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);

  [DllImport("user32.dll")]
  public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

  [DllImport("user32.dll")]
  public static extern IntPtr GetForegroundWindow();

  [DllImport("user32.dll")]
  public static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);

  [DllImport("user32.dll")]
  public static extern bool SetForegroundWindow(IntPtr hWnd);

  [DllImport("user32.dll")]
  public static extern int GetSystemMetrics(int index);

  [DllImport("user32.dll")]
  public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

  [DllImport("user32.dll")]
  public static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);

  [DllImport("user32.dll")]
  public static extern bool IsIconic(IntPtr hWnd);

  [DllImport("user32.dll")]
  public static extern bool IsZoomed(IntPtr hWnd);

  [DllImport("kernel32.dll", SetLastError = true)]
  public static extern IntPtr OpenProcess(uint access, bool inherit, uint processId);

  [DllImport("kernel32.dll")]
  public static extern bool CloseHandle(IntPtr handle);

  [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
  public static extern bool QueryFullProcessImageName(IntPtr handle, uint flags, StringBuilder buffer, ref uint size);

  [StructLayout(LayoutKind.Sequential)]
  public struct RECT {
    public int Left; public int Top; public int Right; public int Bottom;
  }

  [StructLayout(LayoutKind.Sequential)]
  public struct POINT { public int X; public int Y; }

  // ---------------------------------------------------------------------
  // Real hardware input (SendInput) - the opt-in "hardware: true" delivery
  // mode (config allowHardwareInput). Unlike every other action in this
  // file, these actually move the OS cursor and inject real keyboard/mouse
  // events indistinguishable from a physical device - the only way to reach
  // apps that ignore the posted-message queue entirely (games, DirectX/UWP
  // surfaces, anything polling raw input / GetAsyncKeyState). The standard
  // Win32 INPUT union layout (LayoutKind.Explicit, mouse/keyboard/hardware
  // structs overlaid at offset 0) is used here rather than two competing
  // P/Invoke signatures for the same native struct.
  [StructLayout(LayoutKind.Sequential)]
  public struct MOUSEINPUT {
    public int dx; public int dy;
    public uint mouseData; public uint dwFlags; public uint time;
    public IntPtr dwExtraInfo;
  }

  [StructLayout(LayoutKind.Sequential)]
  public struct KEYBDINPUT {
    public ushort wVk; public ushort wScan;
    public uint dwFlags; public uint time;
    public IntPtr dwExtraInfo;
  }

  [StructLayout(LayoutKind.Explicit)]
  public struct INPUTUNION {
    [FieldOffset(0)] public MOUSEINPUT mi;
    [FieldOffset(0)] public KEYBDINPUT ki;
  }

  [StructLayout(LayoutKind.Sequential)]
  public struct HWINPUT {
    public uint type;
    public INPUTUNION u;
  }

  [DllImport("user32.dll", SetLastError = true)]
  public static extern uint SendInput(uint nInputs, HWINPUT[] pInputs, int cbSize);

  public const uint HW_INPUT_MOUSE = 0;
  public const uint HW_INPUT_KEYBOARD = 1;
  public const uint HW_MOUSEEVENTF_MOVE = 0x0001;
  public const uint HW_MOUSEEVENTF_ABSOLUTE = 0x8000;
  public const uint HW_MOUSEEVENTF_VIRTUALDESK = 0x4000;
  public const uint HW_MOUSEEVENTF_LEFTDOWN = 0x0002;
  public const uint HW_MOUSEEVENTF_LEFTUP = 0x0004;
  public const uint HW_MOUSEEVENTF_RIGHTDOWN = 0x0008;
  public const uint HW_MOUSEEVENTF_RIGHTUP = 0x0010;
  public const uint HW_MOUSEEVENTF_WHEEL = 0x0800;
  public const uint HW_KEYEVENTF_KEYUP = 0x0002;
  public const uint HW_KEYEVENTF_UNICODE = 0x0004;
  public const int SM_XVIRTUALSCREEN = 76;
  public const int SM_YVIRTUALSCREEN = 77;
  public const int SM_CXVIRTUALSCREEN = 78;
  public const int SM_CYVIRTUALSCREEN = 79;

  /**
   * Move the real OS cursor to one absolute SCREEN coordinate (the same
   * space as every window rect this plugin already reports). Normalized
   * against the full virtual desktop's bounds - not a hardcoded resolution -
   * so this works correctly on any display size/DPI and on multi-monitor
   * setups where a monitor to the left of/above the primary has negative
   * coordinates.
   */
  public static void HardwareMoveTo(int screenX, int screenY) {
    int vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
    int vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
    int vw = Math.Max(1, GetSystemMetrics(SM_CXVIRTUALSCREEN) - 1);
    int vh = Math.Max(1, GetSystemMetrics(SM_CYVIRTUALSCREEN) - 1);
    var input = new HWINPUT();
    input.type = HW_INPUT_MOUSE;
    input.u.mi.dx = (int)(((long)(screenX - vx) * 65536) / vw);
    input.u.mi.dy = (int)(((long)(screenY - vy) * 65536) / vh);
    input.u.mi.dwFlags = HW_MOUSEEVENTF_MOVE | HW_MOUSEEVENTF_ABSOLUTE | HW_MOUSEEVENTF_VIRTUALDESK;
    SendInput(1, new HWINPUT[] { input }, Marshal.SizeOf(typeof(HWINPUT)));
  }

  public static void HardwareMouseButton(uint flag) {
    var input = new HWINPUT();
    input.type = HW_INPUT_MOUSE;
    input.u.mi.dwFlags = flag;
    SendInput(1, new HWINPUT[] { input }, Marshal.SizeOf(typeof(HWINPUT)));
  }

  public static void HardwareWheel(int delta) {
    var input = new HWINPUT();
    input.type = HW_INPUT_MOUSE;
    input.u.mi.mouseData = unchecked((uint)delta);
    input.u.mi.dwFlags = HW_MOUSEEVENTF_WHEEL;
    SendInput(1, new HWINPUT[] { input }, Marshal.SizeOf(typeof(HWINPUT)));
  }

  public static void HardwareKeyEvent(ushort vk, bool keyUp) {
    var input = new HWINPUT();
    input.type = HW_INPUT_KEYBOARD;
    input.u.ki.wVk = vk;
    input.u.ki.dwFlags = keyUp ? HW_KEYEVENTF_KEYUP : 0;
    SendInput(1, new HWINPUT[] { input }, Marshal.SizeOf(typeof(HWINPUT)));
  }

  public static void HardwareTypeChar(char c) {
    var down = new HWINPUT();
    down.type = HW_INPUT_KEYBOARD;
    down.u.ki.wScan = c;
    down.u.ki.dwFlags = HW_KEYEVENTF_UNICODE;
    var up = new HWINPUT();
    up.type = HW_INPUT_KEYBOARD;
    up.u.ki.wScan = c;
    up.u.ki.dwFlags = HW_KEYEVENTF_UNICODE | HW_KEYEVENTF_KEYUP;
    SendInput(2, new HWINPUT[] { down, up }, Marshal.SizeOf(typeof(HWINPUT)));
  }

  public static IntPtr[] EnumVisibleWindows() {
    var list = new List<IntPtr>();
    EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
      if (IsWindowVisible(hWnd)) list.Add(hWnd);
      return true;
    }, IntPtr.Zero);
    return list.ToArray();
  }

  public static string WindowTitle(IntPtr hWnd) {
    var sb = new StringBuilder(1024);
    GetWindowText(hWnd, sb, sb.Capacity);
    return sb.ToString();
  }

  public static string WindowClass(IntPtr hWnd) {
    var sb = new StringBuilder(512);
    GetClassName(hWnd, sb, sb.Capacity);
    return sb.ToString();
  }
}
'@ | Out-Null

# DPI（像素缩放）坐标与原生窗口观察保持一致，避免坐标被系统虚拟化。
if ([DshRemoteWin32]::SetThreadDpiAwarenessContext([IntPtr](-4)) -eq [IntPtr]::Zero) {
  throw '无法固定设备辅助线程的物理屏幕坐标上下文。'
}

try {
  Add-Type -AssemblyName UIAutomationClient | Out-Null
  Add-Type -AssemblyName UIAutomationTypes | Out-Null
  Add-Type -AssemblyName System.Drawing | Out-Null
  Add-Type -AssemblyName System.Windows.Forms | Out-Null
} catch {
  [Console]::Error.WriteLine('无法加载桌面自动化组件。')
  exit 1
}

# ---------------------------------------------------------------------------
# Small helpers.
# ---------------------------------------------------------------------------
function Get-WindowRectInfo($hwnd) {
  $rect = New-Object DshRemoteWin32+RECT
  [void][DshRemoteWin32]::GetWindowRect($hwnd, [ref]$rect)
  return @{
    x = [int]$rect.Left; y = [int]$rect.Top
    width = [int]($rect.Right - $rect.Left); height = [int]($rect.Bottom - $rect.Top)
  }
}

function Get-ProcessFacts($hwnd) {
  $pidValue = 0
  [void][DshRemoteWin32]::GetWindowThreadProcessId($hwnd, [ref]$pidValue)
  $pidInt = [int]$pidValue
  $path = $null
  if ($pidInt -gt 0) {
    $handle = [DshRemoteWin32]::OpenProcess(0x1000, $false, [uint32]$pidInt)  # PROCESS_QUERY_LIMITED_INFORMATION
    if ($handle -ne [IntPtr]::Zero) {
      try {
        $size = [uint32]1024
        $buffer = New-Object System.Text.StringBuilder 1024
        if ([DshRemoteWin32]::QueryFullProcessImageName($handle, 0, $buffer, [ref]$size)) {
          $path = $buffer.ToString()
        }
      } finally {
        [void][DshRemoteWin32]::CloseHandle($handle)
      }
    }
  }
  return @{ pid = $pidInt; executablePath = $path }
}

function Get-StringHash($text) {
  $sha = [System.Security.Cryptography.SHA256]::Create()
  try {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($text)
    $hashBytes = $sha.ComputeHash($bytes)
    return ([System.BitConverter]::ToString($hashBytes)).Replace('-', '').ToLowerInvariant()
  } finally {
    $sha.Dispose()
  }
}

function Get-BitmapHash($bitmap) {
  $rect = New-Object System.Drawing.Rectangle(0, 0, $bitmap.Width, $bitmap.Height)
  $data = $bitmap.LockBits($rect, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
  try {
    $byteCount = [Math]::Abs($data.Stride) * $bitmap.Height
    $bytes = New-Object byte[] $byteCount
    [System.Runtime.InteropServices.Marshal]::Copy($data.Scan0, $bytes, 0, $byteCount)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
      $hashBytes = $sha.ComputeHash($bytes)
      return ([System.BitConverter]::ToString($hashBytes)).Replace('-', '').ToLowerInvariant()
    } finally {
      $sha.Dispose()
    }
  } finally {
    $bitmap.UnlockBits($data)
  }
}

function Get-UiaElement($hwnd) {
  return [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwnd)
}

function ConvertTo-Hwnd($value) {
  if ($null -eq $value) { return [IntPtr]::Zero }
  if ($value -is [int]) { return [IntPtr][int64]$value }
  if ($value -is [int64]) { return [IntPtr]$value }
  if ($value -is [double]) { return [IntPtr][int64]$value }
  return [IntPtr]::Zero
}

function Resolve-Window($target) {
  if ($null -eq $target) { $target = @{} }
  $hwnd = ConvertTo-Hwnd $target.windowId
  if ($hwnd -ne [IntPtr]::Zero) {
    $rect = Get-WindowRectInfo $hwnd
    if ($rect.width -le 0 -and $rect.height -le 0) {
      throw "window $($target.windowId) not found"
    }
    return $hwnd
  }
  $title = $target.windowTitle
  if ($null -ne $title -and $title -is [string] -and $title.Length -gt 0) {
    foreach ($candidate in [DshRemoteWin32]::EnumVisibleWindows()) {
      if ([DshRemoteWin32]::WindowTitle($candidate) -like "*$title*") { return $candidate }
    }
    throw "no visible window matches title '$title'"
  }
  $processId = $target.processId
  if ($null -ne $processId -and $processId -is [int] -and $processId -gt 0) {
    foreach ($candidate in [DshRemoteWin32]::EnumVisibleWindows()) {
      $pidValue = 0
      [void][DshRemoteWin32]::GetWindowThreadProcessId($candidate, [ref]$pidValue)
      if ([int]$pidValue -eq [int]$processId) { return $candidate }
    }
    throw "no visible window owned by process $processId"
  }
  $foreground = [DshRemoteWin32]::GetForegroundWindow()
  if ($foreground -eq [IntPtr]::Zero) { throw 'no foreground window and no target given' }
  return $foreground
}

# ---------------------------------------------------------------------------
# Accessibility walk (canonical: the same walk builds treeHash everywhere).
# ---------------------------------------------------------------------------
$script:TreeNodes = @()

function Get-RuntimeIdString($element) {
  try {
    $ids = $element.GetRuntimeId()
    $parts = @()
    foreach ($id in $ids) { $parts += [string][int]$id }
    return ($parts -join '.')
  } catch {
    return ''
  }
}

function Get-ElementPatterns($element) {
  $patterns = @()
  $probe = $null
  if ($element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$probe)) { $patterns += 'value' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$probe)) { $patterns += 'invoke' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern, [ref]$probe)) { $patterns += 'scroll' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$probe)) { $patterns += 'toggle' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$probe)) { $patterns += 'selection-item' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$probe)) { $patterns += 'expand-collapse' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$probe)) { $patterns += 'text' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.GridPattern]::Pattern, [ref]$probe)) { $patterns += 'grid' }
  if ($element.TryGetCurrentPattern([System.Windows.Automation.TablePattern]::Pattern, [ref]$probe)) { $patterns += 'table' }
  return $patterns
}

function Get-ElementRecord($element) {
  $name = ''
  $controlType = ''
  $automationId = ''
  $enabled = $false
  $rect = @{ x = 0; y = 0; width = 0; height = 0 }
  try {
    $name = [string]$element.Current.Name
    $controlType = [string]$element.Current.ControlType.ProgrammaticName
    if ($controlType -like 'ControlType.*') { $controlType = $controlType.Substring(12) }
    $automationId = [string]$element.Current.AutomationId
    $enabled = [bool]$element.Current.IsEnabled
    $bounds = $element.Current.BoundingRectangle
    if (-not $bounds.IsEmpty) {
      $rect = @{ x = [int]$bounds.X; y = [int]$bounds.Y; width = [int]$bounds.Width; height = [int]$bounds.Height }
    }
  } catch { }
  return @{
    elementId = (Get-RuntimeIdString $element)
    controlType = $controlType
    name = $name
    automationId = $automationId
    rect = $rect
    enabled = $enabled
    patterns = @(Get-ElementPatterns $element)
  }
}

function Walk-UiaTree($element, $depth, $maxDepth, $maxElements) {
  if ($script:TreeNodes.Count -ge $maxElements -or $depth -gt $maxDepth -or $null -eq $element) { return }
  $record = Get-ElementRecord $element
  if ($record.elementId -ne '') {
    $script:TreeNodes += $record
  }
  if ($script:TreeNodes.Count -ge $maxElements) { return }
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  try {
    $child = $walker.GetFirstChild($element)
    while ($null -ne $child -and $script:TreeNodes.Count -lt $maxElements -and $depth -lt $maxDepth) {
      Walk-UiaTree $child ($depth + 1) $maxDepth $maxElements
      if ($script:TreeNodes.Count -ge $maxElements) { break }
      $child = $walker.GetNextSibling($child)
    }
  } catch { }
}

function Get-TreeHashText($nodes) {
  $material = @()
  foreach ($node in $nodes) {
    $r = $node.rect
    $material += "$($node.elementId)|$($node.controlType)|$($node.name)|$($r.x),$($r.y),$($r.width),$($r.height)"
  }
  return ($material -join ';')
}

# ---------------------------------------------------------------------------
# Screenshot.
# ---------------------------------------------------------------------------
function Get-WindowBitmap($hwnd) {
  $rectInfo = Get-WindowRectInfo $hwnd
  if ($rectInfo.width -le 0 -or $rectInfo.height -le 0) { throw "window $hwnd has no drawable rect" }
  if ([DshRemoteWin32]::IsIconic($hwnd)) { throw '目标窗口已最小化，请还原后观察。' }
  if ($rectInfo.width -gt 16384 -or $rectInfo.height -gt 16384 -or
      [int64]$rectInfo.width * $rectInfo.height -gt 64000000) { throw '目标窗口像素范围超过捕获上限。' }
  $bitmap = New-Object System.Drawing.Bitmap($rectInfo.width, $rectInfo.height)
  $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
  try {
    $graphics.CopyFromScreen($rectInfo.x, $rectInfo.y, 0, 0, (New-Object System.Drawing.Size($rectInfo.width, $rectInfo.height)))
  } finally {
    $graphics.Dispose()
  }
  return $bitmap
}

function Get-PrimaryBitmap() {
  $width = [DshRemoteWin32]::GetSystemMetrics(0)   # SM_CXSCREEN
  $height = [DshRemoteWin32]::GetSystemMetrics(1)  # SM_CYSCREEN
  $bitmap = New-Object System.Drawing.Bitmap($width, $height)
  $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
  try {
    $graphics.CopyFromScreen(0, 0, 0, 0, (New-Object System.Drawing.Size($width, $height)))
  } finally {
    $graphics.Dispose()
  }
  return $bitmap
}

function Resize-BitmapIfNeeded($bitmap, $maxSide) {
  $longest = [Math]::Max($bitmap.Width, $bitmap.Height)
  if ($longest -le $maxSide) { return $bitmap }
  $scale = $maxSide / $longest
  $newWidth = [int][Math]::Max(1, [Math]::Round($bitmap.Width * $scale))
  $newHeight = [int][Math]::Max(1, [Math]::Round($bitmap.Height * $scale))
  $resized = New-Object System.Drawing.Bitmap($newWidth, $newHeight)
  $graphics = [System.Drawing.Graphics]::FromImage($resized)
  try {
    $graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $graphics.DrawImage($bitmap, 0, 0, $newWidth, $newHeight)
  } finally {
    $graphics.Dispose()
  }
  $bitmap.Dispose()
  return $resized
}

function Get-BitmapBase64($bitmap) {
  $stream = New-Object System.IO.MemoryStream
  try {
    $bitmap.Save($stream, [System.Drawing.Imaging.ImageFormat]::Png)
    return [Convert]::ToBase64String($stream.ToArray())
  } finally {
    $stream.Dispose()
  }
}

function Get-PixelColorText($bitmap, $x, $y) {
  if ($x -lt 0 -or $y -lt 0 -or $x -ge $bitmap.Width -or $y -ge $bitmap.Height) { return $null }
  $color = $bitmap.GetPixel($x, $y)
  return "rgb($($color.R), $($color.G), $($color.B))"
}

# ---------------------------------------------------------------------------
# Element lookup + input synthesis.
# ---------------------------------------------------------------------------
function Find-ElementByRuntimeId($windowElement, $runtimeIdText) {
  $parts = @()
  foreach ($part in ($runtimeIdText -split '\.')) { $parts += [int]$part }
  if ($parts.Count -eq 0) { return $null }
  # PropertyCondition insists on a value that IS-A Int32[]; PowerShell's `+=`
  # produces a plain Object[] even when every element is boxed as [int], so
  # an explicit [int[]] cast is required here or the constructor throws.
  $ids = [int[]]$parts
  $condition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::RuntimeIdProperty, $ids)
  try {
    return $windowElement.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
  } catch {
    return $null
  }
}

function Get-ElementCenter($element) {
  $bounds = $element.Current.BoundingRectangle
  if ($bounds.IsEmpty) { throw 'element has no bounding rectangle' }
  return @{ x = [int]($bounds.X + $bounds.Width / 2); y = [int]($bounds.Y + $bounds.Height / 2) }
}

function Get-ClientPoint($hwnd, $windowRect, $screenX, $screenY) {
  Assert-ScreenPointInWindow $windowRect $screenX $screenY
  # 客户区原点与窗口外框不同；让系统处理标题栏、边框及当前 DPI（显示缩放）。
  $point = New-Object DshRemoteWin32+POINT
  $point.X = [int]$screenX; $point.Y = [int]$screenY
  $clientRect = New-Object DshRemoteWin32+RECT
  if (-not [DshRemoteWin32]::ScreenToClient($hwnd, [ref]$point) -or -not [DshRemoteWin32]::GetClientRect($hwnd, [ref]$clientRect)) {
    throw '无法转换目标窗口客户区坐标。'
  }
  if ($point.X -lt $clientRect.Left -or $point.Y -lt $clientRect.Top -or $point.X -ge $clientRect.Right -or $point.Y -ge $clientRect.Bottom) {
    throw '目标点位于标题栏或系统边框，不支持作为客户区鼠标消息执行；请使用明确的窗口管理动作。'
  }
  return @{ x = $point.X; y = $point.Y }
}

function Get-LParam($cx, $cy) {
  return [IntPtr](($cy -shl 16) -bor ($cx -band 0xFFFF))
}

function Post-Click($hwnd, $cx, $cy, $button) {
  if ([DshRemoteWin32]::WindowClass($hwnd) -eq '#32770') {
    $point = New-Object DshRemoteWin32+POINT
    $point.X = $cx
    $point.Y = $cy
    $hwnd = [DshRemoteWin32]::DialogClickTarget($hwnd, [ref]$point)
    $cx = $point.X
    $cy = $point.Y
  }
  $down = if ($button -eq 'right') { 0x204 } else { 0x201 }
  $up = if ($button -eq 'right') { 0x205 } else { 0x202 }
  $lparam = Get-LParam $cx $cy
  $buttonFlag = if ($button -eq 'right') { 2 } else { 1 }
  if (-not [DshRemoteWin32]::PostMessage($hwnd, $down, [IntPtr]$buttonFlag, $lparam)) { throw '系统拒绝投递鼠标按下消息。' }
  if (-not [DshRemoteWin32]::PostMessage($hwnd, $up, [IntPtr]0, $lparam)) { throw '鼠标按下已投递，释放消息失败，请先观察窗口。' }
}

# ---------------------------------------------------------------------------
# Real hardware input (SendInput) delivery - "hardware: true" (config
# allowHardwareInput). Every function here takes/produces real SCREEN
# coordinates (never client-relative - HardwareMoveTo normalizes against the
# real virtual-desktop bounds, not a hardcoded resolution) and always brings
# the target window to the foreground first: SendInput is global, not scoped
# to a window, so a mouse click lands on whatever is actually topmost at that
# screen point and keyboard events go to whatever currently has focus.
# ---------------------------------------------------------------------------
function Assert-ScreenPointInWindow($windowRect, $x, $y) {
  if ($x -lt $windowRect.x -or $y -lt $windowRect.y -or $x -ge ($windowRect.x + $windowRect.width) -or $y -ge ($windowRect.y + $windowRect.height)) {
    throw "point ($x, $y) lies outside the target window"
  }
}

function Send-HardwareButtonDown($button) {
  $flag = [DshRemoteWin32]::HW_MOUSEEVENTF_LEFTDOWN
  if ($button -eq 'right') { $flag = [DshRemoteWin32]::HW_MOUSEEVENTF_RIGHTDOWN }
  [DshRemoteWin32]::HardwareMouseButton($flag)
}

function Send-HardwareButtonUp($button) {
  $flag = [DshRemoteWin32]::HW_MOUSEEVENTF_LEFTUP
  if ($button -eq 'right') { $flag = [DshRemoteWin32]::HW_MOUSEEVENTF_RIGHTUP }
  [DshRemoteWin32]::HardwareMouseButton($flag)
}

function Send-HardwareClick($screenX, $screenY, $button) {
  [DshRemoteWin32]::HardwareMoveTo($screenX, $screenY)
  Start-Sleep -Milliseconds 20
  Send-HardwareButtonDown $button
  Start-Sleep -Milliseconds 30
  Send-HardwareButtonUp $button
}

function Send-HardwareDrag($sourceX, $sourceY, $destX, $destY, $button, $steps = 20) {
  [DshRemoteWin32]::HardwareMoveTo($sourceX, $sourceY)
  Start-Sleep -Milliseconds 20
  Send-HardwareButtonDown $button
  for ($s = 1; $s -le $steps; $s++) {
    $x = [int]($sourceX + ($destX - $sourceX) * $s / $steps)
    $y = [int]($sourceY + ($destY - $sourceY) * $s / $steps)
    [DshRemoteWin32]::HardwareMoveTo($x, $y)
    Start-Sleep -Milliseconds 15
  }
  Send-HardwareButtonUp $button
}

function Send-HardwareWheel($screenX, $screenY, $delta) {
  [DshRemoteWin32]::HardwareMoveTo($screenX, $screenY)
  Start-Sleep -Milliseconds 20
  [DshRemoteWin32]::HardwareWheel($delta)
}

function Send-HardwareType($text) {
  foreach ($c in $text.ToCharArray()) {
    [DshRemoteWin32]::HardwareTypeChar($c) | Out-Null
    Start-Sleep -Milliseconds 15
  }
}

function Send-HardwareKeyCombo($keysText, $keyMap) {
  $tokens = @()
  foreach ($token in ($keysText -split '\+')) {
    $trimmed = $token.Trim()
    if ($trimmed.Length -eq 0) { continue }
    $tokens += $trimmed.ToUpperInvariant()
  }
  if ($tokens.Count -eq 0) { throw 'empty key combination' }
  $modifiers = @()
  $mainKeys = @()
  foreach ($token in $tokens) {
    if ($script:ModifierNames -contains $token) {
      $modifiers += $token
    } elseif ($keyMap.ContainsKey($token)) {
      $mainKeys += $token
    } elseif ($token.Length -eq 1) {
      $mainKeys += $token
    } else {
      throw "unknown key '$token'"
    }
  }
  foreach ($modifier in $modifiers) {
    [DshRemoteWin32]::HardwareKeyEvent([uint16]$keyMap[$modifier], $false)
    Start-Sleep -Milliseconds 20
  }
  foreach ($key in $mainKeys) {
    $vk = if ($keyMap.ContainsKey($key)) { [uint16]$keyMap[$key] } else { [uint16][char]::ToUpper($key[0]) }
    [DshRemoteWin32]::HardwareKeyEvent($vk, $false)
    Start-Sleep -Milliseconds 30
    [DshRemoteWin32]::HardwareKeyEvent($vk, $true)
  }
  for ($i = $modifiers.Count - 1; $i -ge 0; $i--) {
    [DshRemoteWin32]::HardwareKeyEvent([uint16]$keyMap[$modifiers[$i]], $true)
  }
}

function Get-KeyMap() {
  $map = @{}
  $map['ENTER'] = 0x0D; $map['RETURN'] = 0x0D
  $map['TAB'] = 0x09; $map['ESC'] = 0x1B; $map['ESCAPE'] = 0x1B
  $map['BACKSPACE'] = 0x08; $map['DELETE'] = 0x2E; $map['DEL'] = 0x2E
  $map['SPACE'] = 0x20; $map['INSERT'] = 0x2D
  $map['HOME'] = 0x24; $map['END'] = 0x23
  $map['PAGEUP'] = 0x21; $map['PGUP'] = 0x21; $map['PAGEDOWN'] = 0x22; $map['PGDN'] = 0x22
  $map['UP'] = 0x26; $map['DOWN'] = 0x28; $map['LEFT'] = 0x25; $map['RIGHT'] = 0x27
  $map['CTRL'] = 0x11; $map['CONTROL'] = 0x11
  $map['SHIFT'] = 0x10
  $map['ALT'] = 0x12; $map['MENU'] = 0x12
  $map['WIN'] = 0x5B; $map['WINDOWS'] = 0x5B
  foreach ($n in 1..12) { $map["F$n"] = 0x6F + $n }
  foreach ($c in 0..9) { $map["$c"] = 0x30 + $c }
  # NOT `foreach ($c in 'A'..'Z')`: PowerShell's `..` range operator only
  # accepts operands it can convert to [int] - a multi-char-looking string
  # literal like 'A' fails that conversion ("Cannot convert value 'A' to
  # type System.Int32"), even though it reads like a char range. Loop over
  # the actual VK/ASCII codes (0x41-0x5A) instead and build the string key
  # from each one.
  for ($code = 0x41; $code -le 0x5A; $code++) { $map[[string][char]$code] = $code }
  return $map
}

$script:ModifierNames = @('CTRL', 'CONTROL', 'SHIFT', 'ALT', 'MENU', 'WIN', 'WINDOWS')

function Post-KeyCombo($hwnd, $keysText) {
  $map = Get-KeyMap
  $tokens = @()
  foreach ($token in ($keysText -split '\+')) {
    $trimmed = $token.Trim()
    if ($trimmed.Length -eq 0) { continue }
    $tokens += $trimmed.ToUpperInvariant()
  }
  if ($tokens.Count -eq 0) { throw 'empty key combination' }
  $modifiers = @()
  $mainKeys = @()
  foreach ($token in $tokens) {
    if ($script:ModifierNames -contains $token) {
      $modifiers += $token
    } elseif ($map.ContainsKey($token)) {
      $mainKeys += $token
    } elseif ($token.Length -eq 1) {
      $mainKeys += $token
    } else {
      throw "unknown key '$token'"
    }
  }
  foreach ($modifier in $modifiers) {
    [void][DshRemoteWin32]::PostMessage($hwnd, 0x100, [IntPtr]$map[$modifier], [IntPtr]0)
  }
  foreach ($key in $mainKeys) {
    if ($map.ContainsKey($key)) {
      $code = $map[$key]
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x100, [IntPtr]$code, [IntPtr]0)
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x101, [IntPtr]$code, [IntPtr]0)
    } else {
      $charCode = [int][char]$key
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x100, [IntPtr]$charCode, [IntPtr]0)
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x102, [IntPtr]$charCode, [IntPtr]0)
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x101, [IntPtr]$charCode, [IntPtr]0)
    }
  }
  for ($i = $modifiers.Count - 1; $i -ge 0; $i--) {
    [void][DshRemoteWin32]::PostMessage($hwnd, 0x101, [IntPtr]$map[$modifiers[$i]], [IntPtr]0)
  }
}

# ---------------------------------------------------------------------------
# Operations.
# ---------------------------------------------------------------------------
function Invoke-OpWindows {
  $foreground = [DshRemoteWin32]::GetForegroundWindow()
  $windows = @()
  foreach ($hwnd in [DshRemoteWin32]::EnumVisibleWindows()) {
    $pidValue = 0
    [void][DshRemoteWin32]::GetWindowThreadProcessId($hwnd, [ref]$pidValue)
    $windows += @{
      windowId = [int64]$hwnd
      processId = if ([int]$pidValue -gt 0) { [int]$pidValue } else { $null }
      title = [DshRemoteWin32]::WindowTitle($hwnd)
      className = [DshRemoteWin32]::WindowClass($hwnd)
      rect = (Get-WindowRectInfo $hwnd)
      executablePath = $null
      visible = $true
      foreground = ($hwnd -eq $foreground)
      minimized = [bool][DshRemoteWin32]::IsIconic($hwnd)
      maximized = [bool][DshRemoteWin32]::IsZoomed($hwnd)
    }
  }
  $pidCache = @{}
  foreach ($window in $windows) {
    if ($null -eq $window.processId) { continue }
    if (-not $pidCache.ContainsKey($window.processId)) {
      $facts = Get-ProcessFacts ([IntPtr][int64]$window.windowId)
      $pidCache[$window.processId] = $facts.executablePath
    }
    $window.executablePath = $pidCache[$window.processId]
  }
  # The unary comma forces this to stay an array on the pipeline even with
  # exactly one (or zero) visible windows - PowerShell otherwise enumerates
  # a returned array onto the pipeline element-by-element, so a bare
  # `return $windows` with exactly one window would hand the *caller*
  # (`$result = Invoke-OpWindows`) a single hashtable instead of a 1-element
  # array, and ConvertTo-Json would then serialize it as a JSON object
  # instead of a JSON array - exactly the bug hit by Invoke-OpDisplays below
  # on a single-monitor host.
  return ,$windows
}

function Get-DeviceMetadataPage($items, $opArgs, [string]$collection) {
  # Metadata page（元数据分页）：预留外层任务回执容量，按最坏字符转义长度计费。
  $offset = [int]$opArgs.offset
  $limit = [int]$opArgs.limit
  if ($offset -lt 0 -or $limit -lt 1 -or $limit -gt 200) { throw '元数据分页范围无效。' }
  $page = @()
  $budget = 220000
  $position = $offset
  $metadataTruncated = $false
  while ($position -lt $items.Count -and $page.Count -lt $limit) {
    $entry = @{}
    foreach ($key in $items[$position].Keys) {
      $value = $items[$position][$key]
      if ($value -is [string] -and $value.Length -gt 240) {
        $value = $value.Substring(0, 240)
        $metadataTruncated = $true
      }
      if ($key -eq 'windows') {
        $windows = @()
        foreach ($window in @($value | Select-Object -First 16)) {
          $copy = @{}
          foreach ($windowKey in $window.Keys) {
            $windowValue = $window[$windowKey]
            if ($windowValue -is [string] -and $windowValue.Length -gt 240) {
              $windowValue = $windowValue.Substring(0, 240)
              $metadataTruncated = $true
            }
            $copy[$windowKey] = $windowValue
          }
          $windows += $copy
        }
        if ($value.Count -gt 16) { $entry.windowsTruncated = $true; $metadataTruncated = $true }
        $value = $windows
      }
      $entry[$key] = $value
    }
    $cost = ($entry | ConvertTo-Json -Depth 24 -Compress).Length * 6
    if ($cost -gt $budget) { break }
    $budget -= $cost
    $page += $entry
    $position++
  }
  $truncated = $position -lt $items.Count
  $result = @{ totalCount=$items.Count; truncated=$truncated; metadataTruncated=$metadataTruncated }
  $result[$collection] = $page
  if ($truncated) { $result.nextOffset = $position }
  return $result
}

function Invoke-OpApps($opArgs) {
  $foreground = [DshRemoteWin32]::GetForegroundWindow()
  $byPid = @{}
  foreach ($hwnd in [DshRemoteWin32]::EnumVisibleWindows()) {
    $pidValue = 0
    [void][DshRemoteWin32]::GetWindowThreadProcessId($hwnd, [ref]$pidValue)
    $pidInt = [int]$pidValue
    if ($pidInt -le 0) { continue }
    if (-not $byPid.ContainsKey($pidInt)) { $byPid[$pidInt] = @() }
    $byPid[$pidInt] += @{
      windowId = [int64]$hwnd
      processId = $pidInt
      title = [DshRemoteWin32]::WindowTitle($hwnd)
      className = [DshRemoteWin32]::WindowClass($hwnd)
      rect = (Get-WindowRectInfo $hwnd)
      executablePath = $null
      visible = $true
      foreground = ($hwnd -eq $foreground)
      minimized = [bool][DshRemoteWin32]::IsIconic($hwnd)
      maximized = [bool][DshRemoteWin32]::IsZoomed($hwnd)
    }
  }
  $apps = @()
  foreach ($pidInt in ($byPid.Keys | Sort-Object)) {
    $windows = $byPid[$pidInt]
    $facts = Get-ProcessFacts ([IntPtr][int64]$windows[0].windowId)
    $name = ''
    try {
      $process = Get-Process -Id $pidInt -ErrorAction Stop
      $name = [string]$process.ProcessName
    } catch { }
    foreach ($window in $windows) { $window.executablePath = $facts.executablePath }
    $apps += @{
      processId = $pidInt
      name = $name
      executablePath = $facts.executablePath
      windows = $windows
    }
  }
  # See the matching comment in Invoke-OpWindows: without the unary comma, a
  # single running application with windows would collapse to a bare
  # hashtable instead of a 1-element array once it crosses the pipeline back
  # to the caller.
  if ($null -ne $opArgs.limit) { return (Get-DeviceMetadataPage $apps $opArgs 'apps') }
  return ,$apps
}

function Get-SnapshotRecord($hwnd, $maxElements, $maxDepth, $visualOnly = $false, $capturedBitmap = $null) {
  $facts = Get-ProcessFacts $hwnd
  $rect = Get-WindowRectInfo $hwnd
  $foreground = ([DshRemoteWin32]::GetForegroundWindow() -eq $hwnd)
  $script:TreeNodes = @()
  $script:TreeStatus = 'skipped' # TreeStatus（结构读取状态）。
  $script:TreeError = '' # TreeError（结构读取失败原因）。
  if (-not $visualOnly) {
    try {
      $element = Get-UiaElement $hwnd
      Walk-UiaTree $element 0 $maxDepth $maxElements
      $script:TreeStatus = if ($script:TreeNodes.Count -gt 0) { 'available' } else { 'empty' }
    } catch {
      $script:TreeNodes = @()
      $script:TreeStatus = 'unavailable'
      $script:TreeError = [string]$_.Exception.Message
    }
  }
  $treeHash = Get-StringHash (Get-TreeHashText $script:TreeNodes)
  $bitmap = $capturedBitmap
  $shotHash = ''
  try {
    if ($null -eq $bitmap) { $bitmap = Get-WindowBitmap $hwnd }
    $shotHash = Get-BitmapHash $bitmap
  } catch {
    # 捕获失败仍可返回有效结构；坐标动作在观察复核层拒绝缺少图像摘要的记录。
    $shotHash = ''
  } finally {
    if ($null -eq $capturedBitmap -and $null -ne $bitmap) { $bitmap.Dispose() }
  }
  return @{
    windowId = [int64]$hwnd
    processId = $facts.pid
    executablePath = $facts.executablePath
    title = [DshRemoteWin32]::WindowTitle($hwnd)
    className = [DshRemoteWin32]::WindowClass($hwnd)
    rect = $rect
    foreground = $foreground
    treeHash = $treeHash
    shotHash = $shotHash
    elementCount = $script:TreeNodes.Count
  }
}

function Invoke-OpSnapshot($opArgs) {
  $hwnd = Resolve-Window @{ windowId = $opArgs.windowId }
  $maxElements = if ($null -ne $opArgs.maxElements) { [int]$opArgs.maxElements } else { 500 }
  $maxDepth = if ($null -ne $opArgs.maxDepth) { [int]$opArgs.maxDepth } else { 32 }
  return (Get-SnapshotRecord $hwnd $maxElements $maxDepth ([bool]$opArgs.visualOnly))
}

function Get-ScreenRegionBitmap($left, $top, $width, $height) {
  if ($width -le 0 -or $height -le 0) { throw 'region must have right > left and bottom > top' }
  $bitmap = New-Object System.Drawing.Bitmap($width, $height)
  $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
  try {
    $graphics.CopyFromScreen($left, $top, 0, 0, (New-Object System.Drawing.Size($width, $height)))
  } finally {
    $graphics.Dispose()
  }
  return $bitmap
}

function Invoke-OpShot($opArgs) {
  $target = if ($null -ne $opArgs.target) { $opArgs.target } else { @{} }
  $maxSide = if ($null -ne $opArgs.maxSide) { [int]$opArgs.maxSide } else { 1600 }
  $maxElements = if ($null -ne $opArgs.maxElements) { [int]$opArgs.maxElements } else { 500 }
  $maxDepth = if ($null -ne $opArgs.maxDepth) { [int]$opArgs.maxDepth } else { 32 }
  $wholeScreen = if ($null -ne $opArgs.wholeScreen) { [bool]$opArgs.wholeScreen } else { $false }
  $region = $opArgs.region
  $displayIndex = if ($null -ne $opArgs.display) { [int]$opArgs.display } else { $null }
  if ($null -ne $region) {
    # An explicit rectangle capture takes precedence over target/wholeScreen/
    # display: windowId 0 is the same "not one window" sentinel as a whole-
    # screen capture and is never a valid basedOn target for a later action.
    $left = [int]$region.left; $top = [int]$region.top
    $width = [int]$region.right - $left; $height = [int]$region.bottom - $top
    $bitmap = Get-ScreenRegionBitmap $left $top $width $height
    $snapshot = @{
      windowId = 0; processId = 0; executablePath = $null
      title = 'screen region'; className = 'Region'
      rect = @{ x = $left; y = $top; width = $width; height = $height }
      foreground = $true; treeHash = ''; shotHash = ''; elementCount = 0
    }
  } elseif ($wholeScreen) {
    if ($null -ne $displayIndex) {
      $screens = [System.Windows.Forms.Screen]::AllScreens
      if ($displayIndex -lt 0 -or $displayIndex -ge $screens.Count) {
        throw "display index $displayIndex out of range (0..$($screens.Count - 1))"
      }
      $bounds = $screens[$displayIndex].Bounds
      $bitmap = Get-ScreenRegionBitmap ([int]$bounds.X) ([int]$bounds.Y) ([int]$bounds.Width) ([int]$bounds.Height)
      $snapshot = @{
        windowId = 0; processId = 0; executablePath = $null
        title = "display $displayIndex"; className = 'Screen'
        rect = @{ x = [int]$bounds.X; y = [int]$bounds.Y; width = [int]$bounds.Width; height = [int]$bounds.Height }
        foreground = $true; treeHash = ''; shotHash = ''; elementCount = 0
      }
    } else {
      # Deliberate, explicit whole-screen capture: windowId 0 is a sentinel
      # meaning "not one window" and is never a valid basedOn target for a
      # later action.
      $bitmap = Get-PrimaryBitmap
      $snapshot = @{
        windowId = 0; processId = 0; executablePath = $null
        title = 'primary screen'; className = 'Screen'
        rect = @{ x = 0; y = 0; width = $bitmap.Width; height = $bitmap.Height }
        foreground = $true; treeHash = ''; shotHash = ''; elementCount = 0
      }
    }
  } else {
    # No target -> the current foreground window, exactly like Invoke-OpTree
    # (screen_read) with no target - the two observers must agree on this or
    # a later action's windowId (taken from either) can mismatch the
    # observation it cites.
    $hwnd = Resolve-Window $target
    $bitmap = Get-WindowBitmap $hwnd
    $snapshot = Get-SnapshotRecord $hwnd $maxElements $maxDepth ([bool]$opArgs.visualOnly) $bitmap
  }
  try {
    $bitmap = Resize-BitmapIfNeeded $bitmap $maxSide
    $base64 = Get-BitmapBase64 $bitmap
    return @{
      pngBase64 = $base64
      width = $bitmap.Width
      height = $bitmap.Height
      snapshot = $snapshot
    }
  } finally {
    $bitmap.Dispose()
  }
}

function Invoke-OpTree($opArgs) {
  $target = if ($null -ne $opArgs.target) { $opArgs.target } else { @{} }
  $maxElements = if ($null -ne $opArgs.maxElements) { [int]$opArgs.maxElements } else { 500 }
  $maxDepth = if ($null -ne $opArgs.maxDepth) { [int]$opArgs.maxDepth } else { 32 }
  $includePixels = if ($null -ne $opArgs.includePixels) { [bool]$opArgs.includePixels } else { $true }
  $hwnd = Resolve-Window $target
  $snapshot = Get-SnapshotRecord $hwnd $maxElements $maxDepth
  $pixels = @()
  if ($includePixels) {
    $bitmap = Get-WindowBitmap $hwnd
    try {
      $rectInfo = Get-WindowRectInfo $hwnd
      $count = 0
      foreach ($node in $script:TreeNodes) {
        if ($count -ge 200) { break }
        $r = $node.rect
        if ($r.width -le 0 -or $r.height -le 0) { continue }
        $cx = $r.x + [int]($r.width / 2) - $rectInfo.x
        $cy = $r.y + [int]($r.height / 2) - $rectInfo.y
        $color = Get-PixelColorText $bitmap $cx $cy
        if ($null -ne $color) {
          $label = if ($node.name -ne '') { $node.name } else { "$($node.controlType)[$($node.elementId)]" }
          $pixels += @{ label = $label; x = $r.x + [int]($r.width / 2); y = $r.y + [int]($r.height / 2); color = $color }
          $count += 1
        }
      }
    } finally {
      $bitmap.Dispose()
    }
  }
  return @{
    snapshot = $snapshot
    elements = @($script:TreeNodes)
    pixels = $pixels
    structure_status = $script:TreeStatus
    structure_error = $script:TreeError.Substring(0, [Math]::Min(240, $script:TreeError.Length))
  }
}

function Get-ActionOutcome($hwnd, $action, $delivered, $restored, $detail) {
  $before = Get-ProcessFacts $hwnd
  $after = Get-ProcessFacts $hwnd
  $outcome = @{
    windowId = [int64]$hwnd
    action = $action
    delivered = $delivered
    processBefore = $before
    processAfter = $after
  }
  if ($null -ne $restored) { $outcome.restored = [bool]$restored }
  if ($null -ne $detail) { $outcome.detail = [string]$detail }
  return $outcome
}

function Invoke-SelectionItemAction($element, $selectionMode) {
  $selectionItem = $null
  if (-not $element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$selectionItem)) {
    return $false
  }
  switch ([string]$selectionMode) {
    'select' { $selectionItem.Select() }
    'add' { $selectionItem.AddToSelection() }
    'remove' { $selectionItem.RemoveFromSelection() }
    'toggle' {
      if ([bool]$selectionItem.Current.IsSelected) { $selectionItem.RemoveFromSelection() } else { $selectionItem.AddToSelection() }
    }
    default { throw "unknown selectionMode '$selectionMode'" }
  }
  return $true
}

function Invoke-OpClick($opArgs) {
  $request = $opArgs.request
  $focusFallback = if ($null -ne $opArgs.focusFallback) { [bool]$opArgs.focusFallback } else { $false }
  $hardware = if ($null -ne $request.hardware) { [bool]$request.hardware } else { $false }
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  if ($focusFallback -or $hardware) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
  $windowRect = Get-WindowRectInfo $hwnd
  $delivered = 'posted'
  $selectionMode = $request.selectionMode
  $hasSelectionMode = ($null -ne $selectionMode -and $selectionMode -is [string] -and $selectionMode.Length -gt 0)
  if ($null -ne $request.elementId -and $request.elementId -is [string] -and $request.elementId.Length -gt 0) {
    $windowElement = Get-UiaElement $hwnd
    $element = Find-ElementByRuntimeId $windowElement ([string]$request.elementId)
    if ($null -eq $element) { throw "element '$($request.elementId)' not found in window $hwnd (re-run screen_read)" }
    if ($hasSelectionMode -and (Invoke-SelectionItemAction $element $selectionMode)) {
      $delivered = 'uia'
    } elseif ($hardware) {
      $center = Get-ElementCenter $element
      Send-HardwareClick $center.x $center.y ([string]$request.button)
      $delivered = 'hardware'
    } else {
      $invoke = $null
      if ($request.button -ne 'right' -and $element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$invoke)) {
        $invoke.Invoke()
        $delivered = 'uia'
      } else {
        $center = Get-ElementCenter $element
        $client = Get-ClientPoint $hwnd $windowRect $center.x $center.y
        Post-Click $hwnd $client.x $client.y ([string]$request.button)
        $delivered = 'posted'
      }
    }
  } else {
    if ($null -eq $request.x -or $null -eq $request.y) { throw 'click requires elementId or (x, y)' }
    if ($hardware) {
      Assert-ScreenPointInWindow $windowRect ([int]$request.x) ([int]$request.y)
      Send-HardwareClick ([int]$request.x) ([int]$request.y) ([string]$request.button)
      $delivered = 'hardware'
    } else {
      $client = Get-ClientPoint $hwnd $windowRect ([int]$request.x) ([int]$request.y)
      Post-Click $hwnd $client.x $client.y ([string]$request.button)
      $delivered = 'posted'
    }
  }
  return (Get-ActionOutcome $hwnd 'click' $delivered $null $null)
}

function Invoke-OpType($opArgs) {
  $request = $opArgs.request
  $focusFallback = if ($null -ne $opArgs.focusFallback) { [bool]$opArgs.focusFallback } else { $false }
  $hardware = if ($null -ne $request.hardware) { [bool]$request.hardware } else { $false }
  $rollback = if ($null -ne $request.rollback) { [bool]$request.rollback } else { $true }
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  if ($focusFallback -or $hardware) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
  $windowElement = Get-UiaElement $hwnd
  $element = Find-ElementByRuntimeId $windowElement ([string]$request.elementId)
  if ($null -eq $element) { throw "element '$($request.elementId)' not found in window $hwnd (re-run screen_read)" }
  if ($hardware) {
    # Real SendInput Unicode key events go to whatever currently has keyboard
    # focus - not scoped to this element by anything but that focus - so
    # click it first (a real hardware click at its center) to actually focus
    # it before typing, regardless of what patterns it supports.
    $center = Get-ElementCenter $element
    Send-HardwareClick $center.x $center.y 'left'
    Start-Sleep -Milliseconds 50
    Send-HardwareType ([string]$request.text)
    return (Get-ActionOutcome $hwnd 'type' 'hardware' $false $null)
  }
  $value = $null
  if ($element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$value)) {
    $original = [string]$value.Current.Value
    try {
      $value.SetValue([string]$request.text)
      $outcome = Get-ActionOutcome $hwnd 'type' 'uia' $false $null
      try { $outcome.textMatches = [string]::Equals([string]$value.Current.Value, [string]$request.text, [StringComparison]::Ordinal) } catch { }
      return $outcome
    } catch {
      $restored = $false
      if ($rollback) {
        try {
          $value.SetValue($original)
          $restored = $true
        } catch { }
      }
      throw "type failed and rollback $(if ($restored) { 'restored the original text' } else { 'could NOT restore the original text' }): $($_.Exception.Message)"
    }
  }
  if ($focusFallback) {
    foreach ($ch in [char[]][string]$request.text) {
      $charCode = [int]$ch
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x102, [IntPtr]$charCode, [IntPtr]0)
    }
    return (Get-ActionOutcome $hwnd 'type' 'posted' $null 'typed via posted WM_CHAR (no value pattern on the element)')
  }
  throw "element '$($request.elementId)' exposes no value pattern and focusFallback is disabled - refusing to type into it"
}

function Invoke-OpScroll($opArgs) {
  $request = $opArgs.request
  $focusFallback = if ($null -ne $opArgs.focusFallback) { [bool]$opArgs.focusFallback } else { $false }
  $hardware = if ($null -ne $request.hardware) { [bool]$request.hardware } else { $false }
  $amount = if ($null -ne $request.amount) { [int]$request.amount } else { 3 }
  if ($amount -lt 1) { throw 'scroll amount must be positive' }
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  $windowElement = Get-UiaElement $hwnd
  $scroll = $null
  if ($null -ne $request.elementId -and $request.elementId -is [string] -and $request.elementId.Length -gt 0) {
    $element = Find-ElementByRuntimeId $windowElement ([string]$request.elementId)
    if ($null -eq $element) { throw "element '$($request.elementId)' not found in window $hwnd (re-run screen_read)" }
    if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern, [ref]$scroll)) {
      $scroll = $null
    }
  }
  if ($null -ne $scroll) {
    if ($focusFallback) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
    $vertical = [System.Windows.Automation.ScrollAmount]::NoAmount
    switch ([string]$request.direction) {
      'up' { $vertical = [System.Windows.Automation.ScrollAmount]::SmallIncrement }
      'down' { $vertical = [System.Windows.Automation.ScrollAmount]::SmallDecrement }
      'page-up' { $vertical = [System.Windows.Automation.ScrollAmount]::LargeIncrement }
      'page-down' { $vertical = [System.Windows.Automation.ScrollAmount]::LargeDecrement }
      default { throw "unknown scroll direction '$($request.direction)'" }
    }
    for ($i = 0; $i -lt $amount; $i++) {
      $scroll.Scroll([System.Windows.Automation.ScrollAmount]::NoAmount, $vertical)
    }
    return (Get-ActionOutcome $hwnd 'scroll' 'uia' $null $null)
  }
  $direction = [string]$request.direction
  $page = ($direction -eq 'page-up' -or $direction -eq 'page-down')
  $sign = if ($direction -eq 'up' -or $direction -eq 'page-up') { 1 } else { -1 }
  $notches = if ($page) { 3 } else { 1 }
  $delta = [int]($sign * $notches * $amount * 120)
  $rect = Get-WindowRectInfo $hwnd
  $centerX = [int]($rect.x + $rect.width / 2)
  $centerY = [int]($rect.y + $rect.height / 2)
  if ($hardware) {
    [void][DshRemoteWin32]::SetForegroundWindow($hwnd)
    Send-HardwareWheel $centerX $centerY $delta
    return (Get-ActionOutcome $hwnd 'scroll' 'hardware' $null 'real SendInput wheel event at the window center')
  }
  if ($focusFallback) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
  $wparam = [IntPtr][int64]($delta * 65536)
  # WM_MOUSEWHEEL（滚轮消息）使用屏幕坐标，与点击和移动的客户区坐标不同。
  [void][DshRemoteWin32]::PostMessage($hwnd, 0x20A, $wparam, (Get-LParam $centerX $centerY))
  return (Get-ActionOutcome $hwnd 'scroll' 'posted' $null 'posted wheel message to the window')
}

function Invoke-OpKey($opArgs) {
  $request = $opArgs.request
  $focusFallback = if ($null -ne $opArgs.focusFallback) { [bool]$opArgs.focusFallback } else { $false }
  $hardware = if ($null -ne $request.hardware) { [bool]$request.hardware } else { $false }
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  if ($focusFallback -or $hardware) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
  if ($hardware) {
    Send-HardwareKeyCombo ([string]$request.keys) (Get-KeyMap)
    return (Get-ActionOutcome $hwnd 'key' 'hardware' $null $null)
  }
  Post-KeyCombo $hwnd ([string]$request.keys)
  return (Get-ActionOutcome $hwnd 'key' 'posted' $null $null)
}

function Post-MouseMove($hwnd, $cx, $cy, $buttonDown) {
  # MK_LBUTTON = 0x0001 in wParam when the left button is held during the move.
  $wparam = if ($buttonDown) { [IntPtr]1 } else { [IntPtr]0 }
  [void][DshRemoteWin32]::PostMessage($hwnd, 0x200, $wparam, (Get-LParam $cx $cy))
}

function Invoke-OpMove($opArgs) {
  $request = $opArgs.request
  $focusFallback = if ($null -ne $opArgs.focusFallback) { [bool]$opArgs.focusFallback } else { $false }
  $hardware = if ($null -ne $request.hardware) { [bool]$request.hardware } else { $false }
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  if ($focusFallback -or $hardware) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
  $windowRect = Get-WindowRectInfo $hwnd
  $windowElement = $null

  function Resolve-ScreenPoint($elementId, $x, $y) {
    if ($null -ne $elementId -and $elementId -is [string] -and $elementId.Length -gt 0) {
      $windowElement = Get-UiaElement $hwnd
      $element = Find-ElementByRuntimeId $windowElement ([string]$elementId)
      if ($null -eq $element) { throw "element '$elementId' not found in window $hwnd (re-run screen_read)" }
      return Get-ElementCenter $element
    }
    Assert-ScreenPointInWindow $windowRect ([int]$x) ([int]$y)
    return @{ x = [int]$x; y = [int]$y }
  }

  $sourceScreen = Resolve-ScreenPoint $request.elementId $request.x $request.y
  $drag = $request.drag
  if ($null -ne $drag) {
    $destScreen = Resolve-ScreenPoint $drag.toElementId $drag.toX $drag.toY
    if ($hardware) {
      # Real SendInput drag: the OS cursor actually moves and real button
      # events fire, so this reaches genuine OLE/shell drag-and-drop (e.g.
      # between two Explorer windows) as well as controls that only react to
      # simple mouse events - unlike the posted-message path below.
      Send-HardwareDrag $sourceScreen.x $sourceScreen.y $destScreen.x $destScreen.y 'left'
      return (Get-ActionOutcome $hwnd 'move' 'hardware' $null 'dragged via real SendInput mouse events (reaches real OLE/shell drag-and-drop)')
    }
    $source = Get-ClientPoint $hwnd $windowRect $sourceScreen.x $sourceScreen.y
    $destination = Get-ClientPoint $hwnd $windowRect $destScreen.x $destScreen.y
    # Posted-message drag only: WM_MOUSEMOVE to the source, WM_LBUTTONDOWN,
    # several interpolated WM_MOUSEMOVE steps with the button held, then
    # WM_LBUTTONUP at the destination. This works for controls that react to
    # simple mouse-move/button events (sliders, canvases, custom-drawn
    # controls) - it is NOT real OLE/shell drag-and-drop (e.g. dragging a
    # file between two Explorer windows), which requires actual
    # SendInput-driven drag detection that posted messages cannot trigger
    # (use hardware: true for that instead).
    Post-MouseMove $hwnd $source.x $source.y $false
    [void][DshRemoteWin32]::PostMessage($hwnd, 0x201, [IntPtr]1, (Get-LParam $source.x $source.y))  # WM_LBUTTONDOWN
    $steps = 10
    for ($i = 1; $i -le $steps; $i++) {
      $t = $i / $steps
      $ix = [int]($source.x + ($destination.x - $source.x) * $t)
      $iy = [int]($source.y + ($destination.y - $source.y) * $t)
      Post-MouseMove $hwnd $ix $iy $true
    }
    [void][DshRemoteWin32]::PostMessage($hwnd, 0x202, [IntPtr]0, (Get-LParam $destination.x $destination.y))  # WM_LBUTTONUP
    return (Get-ActionOutcome $hwnd 'move' 'posted' $null 'dragged via posted mouse messages (works only for controls that react to simple mouse events - not real OLE/shell drag-and-drop)')
  }
  if ($hardware) {
    [DshRemoteWin32]::HardwareMoveTo($sourceScreen.x, $sourceScreen.y)
    return (Get-ActionOutcome $hwnd 'move' 'hardware' $null $null)
  }
  $source = Get-ClientPoint $hwnd $windowRect $sourceScreen.x $sourceScreen.y
  Post-MouseMove $hwnd $source.x $source.y $false
  return (Get-ActionOutcome $hwnd 'move' 'posted' $null $null)
}

function Invoke-OpWindowControl($opArgs) {
  $request = $opArgs.request
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  $action = [string]$request.action
  switch ($action) {
    'minimize' { [void][DshRemoteWin32]::ShowWindow($hwnd, 6) }   # SW_MINIMIZE
    'maximize' { [void][DshRemoteWin32]::ShowWindow($hwnd, 3) }   # SW_MAXIMIZE
    'restore' { [void][DshRemoteWin32]::ShowWindow($hwnd, 9) }    # SW_RESTORE
    'move' {
      $rect = Get-WindowRectInfo $hwnd
      $x = if ($null -ne $request.x) { [int]$request.x } else { $rect.x }
      $y = if ($null -ne $request.y) { [int]$request.y } else { $rect.y }
      [void][DshRemoteWin32]::MoveWindow($hwnd, $x, $y, $rect.width, $rect.height, $true)
    }
    'resize' {
      $rect = Get-WindowRectInfo $hwnd
      $width = if ($null -ne $request.width) { [int]$request.width } else { $rect.width }
      $height = if ($null -ne $request.height) { [int]$request.height } else { $rect.height }
      [void][DshRemoteWin32]::MoveWindow($hwnd, $rect.x, $rect.y, $width, $height, $true)
    }
    'close' {
      [void][DshRemoteWin32]::PostMessage($hwnd, 0x10, [IntPtr]0, [IntPtr]0)  # WM_CLOSE
    }
    default { throw "unknown window_control action '$action'" }
  }
  return (Get-ActionOutcome $hwnd "window_control:$action" 'posted' $null $null)
}

function Get-ControlTypeName($element) {
  try {
    $name = [string]$element.Current.ControlType.ProgrammaticName
    if ($name -like 'ControlType.*') { return $name.Substring(12) }
    return $name
  } catch {
    return 'unknown'
  }
}

function Invoke-OpInvokePattern($opArgs) {
  $request = $opArgs.request
  $focusFallback = if ($null -ne $opArgs.focusFallback) { [bool]$opArgs.focusFallback } else { $false }
  $hwnd = Resolve-Window @{ windowId = $request.windowId }
  if ($focusFallback) { [void][DshRemoteWin32]::SetForegroundWindow($hwnd) }
  $windowElement = Get-UiaElement $hwnd
  $element = Find-ElementByRuntimeId $windowElement ([string]$request.elementId)
  if ($null -eq $element) { throw "element '$($request.elementId)' not found in window $hwnd (re-run screen_read)" }
  $pattern = [string]$request.pattern
  $controlType = Get-ControlTypeName $element
  $p = $null
  switch ($pattern) {
    'invoke' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'invoke' pattern (control type $controlType)"
      }
      $p.Invoke()
    }
    'toggle' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'toggle' pattern (control type $controlType)"
      }
      $p.Toggle()
    }
    'expand' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'expand' pattern (control type $controlType)"
      }
      $p.Expand()
    }
    'collapse' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'collapse' pattern (control type $controlType)"
      }
      $p.Collapse()
    }
    'select' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'select' pattern (control type $controlType)"
      }
      $p.Select()
    }
    'addToSelection' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'addToSelection' pattern (control type $controlType)"
      }
      $p.AddToSelection()
    }
    'removeFromSelection' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'removeFromSelection' pattern (control type $controlType)"
      }
      $p.RemoveFromSelection()
    }
    'scrollIntoView' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'scrollIntoView' pattern (control type $controlType)"
      }
      $p.ScrollIntoView()
    }
    'setValue' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'setValue' pattern (control type $controlType)"
      }
      if ($null -eq $request.value) { throw "pattern 'setValue' requires a string value" }
      $p.SetValue([string]$request.value)
    }
    'setRangeValue' {
      if (-not $element.TryGetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern, [ref]$p)) {
        throw "element does not support the 'setRangeValue' pattern (control type $controlType)"
      }
      if ($null -eq $request.value) { throw "pattern 'setRangeValue' requires a numeric value" }
      $p.SetValue([double]$request.value)
    }
    default { throw "unknown pattern '$pattern'" }
  }
  return (Get-ActionOutcome $hwnd "invoke:$pattern" 'uia' $null $null)
}

function Invoke-OpReadText($opArgs) {
  $hwnd = Resolve-Window @{ windowId = $opArgs.windowId }
  $maxLength = if ($null -ne $opArgs.maxLength) { [int]$opArgs.maxLength } else { 20000 }
  if ($maxLength -lt 1 -or $maxLength -gt 20000) { throw 'maxLength（读取字符上限）必须为 1 至 20000。' }
  $windowElement = Get-UiaElement $hwnd
  $element = Find-ElementByRuntimeId $windowElement ([string]$opArgs.elementId)
  if ($null -eq $element) { throw "element '$($opArgs.elementId)' not found in window $hwnd (re-run screen_read)" }
  $textPattern = $null
  # TextPattern itself lives directly under System.Windows.Automation (like
  # every other pattern class in this file) - only its supporting range type
  # (TextPatternRange, returned by DocumentRange/GetSelection() below) lives
  # under the nested System.Windows.Automation.Text namespace.
  if (-not $element.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$textPattern)) {
    $controlType = Get-ControlTypeName $element
    throw "element does not support the Text pattern (control type $controlType) - use screen_read for its plain name/value instead"
  }
  $fullText = [string]$textPattern.DocumentRange.GetText($maxLength + 1)
  $truncated = $false
  if ($fullText.Length -gt $maxLength) {
    $fullText = $fullText.Substring(0, $maxLength)
    $truncated = $true
  }
  $selectionText = ''
  $selectionTruncated = $false # selectionTruncated（选中文本是否截断）。
  try {
    $selectionRanges = $textPattern.GetSelection()
    $parts = @()
    foreach ($range in $selectionRanges) {
      $remaining = $maxLength - $selectionText.Length
      $t = [string]$range.GetText($remaining + 1)
      if ($t.Length -gt $remaining) {
        $t = $t.Substring(0, $remaining)
        $selectionTruncated = $true
      }
      if ($t.Length -gt 0) { $parts += $t }
      $selectionText = ($parts -join '')
      if ($selectionTruncated) { break }
    }
    $selectionText = ($parts -join '')
  } catch {
    $selectionText = ''
  }
  $result = @{ text = $fullText; truncated = $truncated; selectionTruncated = $selectionTruncated }
  if ($selectionText.Length -gt 0) { $result.selectionText = $selectionText }
  return $result
}

function Invoke-OpReadTable($opArgs) {
  $hwnd = Resolve-Window @{ windowId = $opArgs.windowId }
  $maxCells = if ($null -ne $opArgs.maxCells) { [int]$opArgs.maxCells } else { 500 }
  if ($maxCells -lt 1 -or $maxCells -gt 2000) { throw 'maxCells（单元格上限）必须为 1 至 2000。' }
  $textBudget = 20000 # textBudget（表头及单元格正文总字符预算）。
  $cellTextTruncated = $false # cellTextTruncated（正文是否截断）。
  $windowElement = Get-UiaElement $hwnd
  $element = Find-ElementByRuntimeId $windowElement ([string]$opArgs.elementId)
  if ($null -eq $element) { throw "element '$($opArgs.elementId)' not found in window $hwnd (re-run screen_read)" }

  $gridPattern = $null
  $hasGrid = $element.TryGetCurrentPattern([System.Windows.Automation.GridPattern]::Pattern, [ref]$gridPattern)
  $tablePattern = $null
  $hasTable = $element.TryGetCurrentPattern([System.Windows.Automation.TablePattern]::Pattern, [ref]$tablePattern)
  if (-not $hasGrid -and -not $hasTable) {
    $controlType = Get-ControlTypeName $element
    throw "element supports neither the Grid nor the Table pattern (control type $controlType)"
  }

  $rowCount = 0
  $columnCount = 0
  if ($hasGrid) {
    $rowCount = [int]$gridPattern.Current.RowCount
    $columnCount = [int]$gridPattern.Current.ColumnCount
  } elseif ($hasTable) {
    $rowCount = [int]$tablePattern.Current.RowCount
    $columnCount = [int]$tablePattern.Current.ColumnCount
  }

  # Column headers are a TablePattern-only feature; a plain GridPattern
  # control (no TablePattern) simply has none to report - that's an omission,
  # not an error.
  $columnHeaders = $null
  if ($hasTable) {
    try {
      $headers = $tablePattern.GetColumnHeaders()
      if ($null -ne $headers -and $headers.Count -gt 0) {
        $names = @()
        foreach ($header in $headers) {
          if ($names.Count -ge $maxCells) { $cellTextTruncated = $true; break }
          $headerText = [string]$header.Current.Name
          if ($headerText.Length -gt $textBudget) { $headerText = $headerText.Substring(0, $textBudget); $cellTextTruncated = $true }
          $textBudget -= $headerText.Length
          $names += $headerText
        }
        $columnHeaders = $names
      }
    } catch {
      $columnHeaders = $null
    }
  }

  $cells = @()
  $truncated = $false
  if ($hasGrid) {
    $total = [int64]$rowCount * [int64]$columnCount
    $limit = [Math]::Min($total, $maxCells)
    $count = 0
    for ($r = 0; $r -lt $rowCount -and $count -lt $limit; $r++) {
      $rowValues = @()
      for ($c = 0; $c -lt $columnCount -and $count -lt $limit; $c++) {
        $cellElement = $null
        try { $cellElement = $gridPattern.GetItem($r, $c) } catch { $cellElement = $null }
        $text = ''
        if ($null -ne $cellElement) {
          try { $text = [string]$cellElement.Current.Name } catch { $text = '' }
          $valuePattern = $null
          if ($cellElement.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$valuePattern)) {
            $valueText = [string]$valuePattern.Current.Value
            if ($valueText.Length -gt 0) { $text = $valueText }
          }
        }
        if ($text.Length -gt $textBudget) { $text = $text.Substring(0, $textBudget); $cellTextTruncated = $true }
        $textBudget -= $text.Length
        $rowValues += $text
        $count += 1
      }
      # Unary comma: appends the row as ONE array element, not each cell
      # flattened onto $cells - the same array-inside-array pitfall the
      # unary-comma idiom fixes elsewhere in this file, just one level deeper
      # (a 1-cell row would otherwise collapse the same way a 1-element
      # top-level array does).
      $cells += ,$rowValues
    }
    if ($total -gt $maxCells) { $truncated = $true }
  }

  $result = @{ rowCount = $rowCount; columnCount = $columnCount; truncated = $truncated; cells = $cells; cellTextTruncated = $cellTextTruncated }
  if ($null -ne $columnHeaders) { $result.columnHeaders = $columnHeaders }
  return $result
}

# Watch changes between the five-second snapshots only while this preference is effective.
function Initialize-MaterialClipboard {
  if ('VoiceMaterialClipboard' -as [type]) { return }
  $references = @('System.dll', 'System.Drawing.dll', 'System.Windows.Forms.dll')
  if ($PSVersionTable.PSEdition -eq 'Core') {
    $references = @((Get-ChildItem -LiteralPath (Join-Path $PSHOME 'ref') -Filter '*.dll').FullName) +
      @([System.Windows.Forms.NativeWindow].Assembly.Location, [System.Windows.Forms.Message].Assembly.Location)
  }
  Add-Type -ReferencedAssemblies ($references | Select-Object -Unique) -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Threading;
using System.Runtime.InteropServices;
using System.Windows.Forms;
public sealed class VoiceMaterialClipboard : NativeWindow {
  [DllImport("user32.dll")] static extern bool AddClipboardFormatListener(IntPtr h);
  [DllImport("user32.dll")] static extern bool RemoveClipboardFormatListener(IntPtr h);
  [DllImport("user32.dll")] static extern uint GetClipboardSequenceNumber();
  [DllImport("user32.dll")] static extern bool OpenClipboard(IntPtr h);
  [DllImport("user32.dll")] static extern bool CloseClipboard();
  [DllImport("user32.dll")] static extern bool IsClipboardFormatAvailable(uint format);
  [DllImport("user32.dll")] static extern IntPtr GetClipboardData(uint format);
  [DllImport("kernel32.dll")] static extern IntPtr GlobalLock(IntPtr h);
  [DllImport("kernel32.dll")] static extern bool GlobalUnlock(IntPtr h);
  [DllImport("kernel32.dll")] static extern UIntPtr GlobalSize(IntPtr h);
  [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
  public sealed class Entry {
    public string text {get;set;} public double captured_at {get;set;}
    public uint sequence {get;set;} public bool truncated {get;set;}
  }
  delegate void WinEvent(IntPtr hook, uint kind, IntPtr hwnd, int obj, int child, uint thread, uint time);
  [DllImport("user32.dll")] static extern IntPtr SetWinEventHook(uint first, uint last, IntPtr module, WinEvent cb, uint process, uint thread, uint flags);
  [DllImport("user32.dll")] static extern bool UnhookWinEvent(IntPtr hook);
  static int desktopRevision;
  static readonly WinEvent changed = delegate(IntPtr hook,uint kind,IntPtr hwnd,int obj,int child,uint thread,uint time) {
    if (hwnd!=IntPtr.Zero && obj==0 && child==0) System.Threading.Interlocked.Increment(ref desktopRevision);
  };
  public static int DesktopRevision { get { return System.Threading.Volatile.Read(ref desktopRevision); } }
  static readonly object gate = new object();
  // A Set-Clipboard call can open and flush the clipboard more than once.
  // Serialize our own listener with that write so it cannot take the handle during the flush.
  public static void Write(Action replace) { lock(gate) replace(); }
  static readonly List<Entry> entries = new List<Entry>(20);
  static string owner;
  static long expires;
  static VoiceMaterialClipboard window;
  readonly string scope;
  VoiceMaterialClipboard(string value) { scope = value; }
  static long Now { get { return System.Diagnostics.Stopwatch.GetTimestamp(); } }
  static Entry Current() {
    uint revision = GetClipboardSequenceNumber();
    if (!OpenClipboard(IntPtr.Zero)) throw new ExternalException("剪贴板正在使用，无法读取。");
    string value;
    try {
      if (!IsClipboardFormatAvailable(13)) return null;
      IntPtr handle=GetClipboardData(13), address=GlobalLock(handle);
      if (address==IntPtr.Zero) throw new ExternalException("无法读取剪贴板文本。");
      try {
        int count=(int)Math.Min(20001UL,GlobalSize(handle).ToUInt64()/2);
        value=Marshal.PtrToStringUni(address,count);
        int end=value.IndexOf((char)0);
        if(end>=0) value=value.Substring(0,end);
      } finally { GlobalUnlock(handle); }
    } finally { CloseClipboard(); }
    if (revision != GetClipboardSequenceNumber() || value.Length == 0) return null;
    return new Entry { text = value.Length > 20000 ? value.Substring(0,20000) : value,
      truncated = value.Length > 20000, sequence = revision,
      captured_at = (DateTime.UtcNow-new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc)).TotalSeconds };
  }
  void Collect() {
    lock(gate) {
      if (owner != scope || Now >= expires) return;
      try {
        Entry e = Current();
        if (e == null || (entries.Count > 0 && entries[entries.Count - 1].text == e.text)) return;
        if (entries.Count == 20) entries.RemoveAt(0);
        entries.Add(e);
      } catch (ExternalException) { /* Clipboard busy; the next notification or read retries. */ }
    }
  }
  protected override void WndProc(ref Message m) {
    if (m.Msg == 0x007E) System.Threading.Interlocked.Increment(ref desktopRevision);
    if (m.Msg == 0x031D) Collect();
    else if (m.Msg == 0x8001) Application.ExitThread();
    base.WndProc(ref m);
  }
  public static void Stop(string scope) {
    lock(gate) {
      if (owner != scope) return;
      owner = null; entries.Clear();
      if (window != null) PostMessage(window.Handle,0x8001,IntPtr.Zero,IntPtr.Zero);
      window = null;
    }
  }
  static void Run(string scope) {
    var w = new VoiceMaterialClipboard(scope);
    using(var timer = new System.Windows.Forms.Timer()) {
      w.CreateHandle(new CreateParams());
      IntPtr foreground=SetWinEventHook(3,3,IntPtr.Zero,changed,0,0,0);
      IntPtr structure=SetWinEventHook(0x8000,0x800C,IntPtr.Zero,changed,0,0,0);
      try {
        lock(gate) {
          if (owner != scope || !AddClipboardFormatListener(w.Handle)) return;
          window = w;
        }
        w.Collect();
        timer.Interval = 5000;
        timer.Tick += delegate { lock(gate) { if (owner != scope || Now >= expires) Application.ExitThread(); } };
        timer.Start();
        Application.Run();
      } finally {
        if(foreground!=IntPtr.Zero) UnhookWinEvent(foreground);
        if(structure!=IntPtr.Zero) UnhookWinEvent(structure);
        RemoveClipboardFormatListener(w.Handle);
        lock(gate) { if (window == w || (owner == scope && window == null)) { window=null; owner=null; entries.Clear(); } }
        w.DestroyHandle();
      }
    }
  }
  public static Entry[] Read(string scope, bool watch) {
    lock(gate) {
      if (!watch) {
        Stop(scope);
        Entry current=Current();
        return current==null ? new Entry[0] : new Entry[]{current};
      }
      expires = Now + 12 * System.Diagnostics.Stopwatch.Frequency;
      if (owner != scope) {
        if (owner != null) Stop(owner);
        owner=scope;
        var thread = new Thread(delegate() { Run(scope); });
        thread.IsBackground=true; thread.SetApartmentState(ApartmentState.STA); thread.Start();
      }
      var data=new List<Entry>(entries);
      Entry last=Current();
      if(last!=null && (data.Count==0 || data[data.Count-1].text!=last.text)) data.Add(last);
      entries.Clear();
      return data.ToArray();
    }
  }
}
'@
}

function Invoke-MaterialMetadata($opArgs) {
  $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
  if ($opArgs.watch -eq $true -and $script:retiredMaterialScopes -and $script:retiredMaterialScopes.Contains([string]$opArgs.scope)) {
    throw '本次被动采集已经关闭。'
  }
  switch ([string]$opArgs.section) {
    'stop' {
      if ($null -eq $script:retiredMaterialScopes) { $script:retiredMaterialScopes = [Collections.Generic.Queue[string]]::new() }
      $script:retiredMaterialScopes.Enqueue([string]$opArgs.scope)
      if ($script:retiredMaterialScopes.Count -gt 32) { $null = $script:retiredMaterialScopes.Dequeue() }
      if ('VoiceMaterialClipboard' -as [type]) { [VoiceMaterialClipboard]::Stop([string]$opArgs.scope) }
      return @{ captured_at = $now }
    }
    'clipboard' {
      if ($opArgs.watch -ne $true) {
        $current = Invoke-OpClipboard @{ action = 'get' }
        $items = @()
        if ($current.text.Length) {
          $items += @{ text = $current.text; captured_at = $now; truncated = $current.truncated }
        }
        return @{ captured_at = $now; items = $items }
      }
      Initialize-MaterialClipboard
      $items = [VoiceMaterialClipboard]::Read([string]$opArgs.scope, ($opArgs.watch -eq $true))
      return @{ captured_at = $now; items = @($items) }
    }
    'overview' {
      return @{ captured_at = $now; windows = (Invoke-OpWindows); displays = (Invoke-OpDisplays) }
    }
    'processes' {
      $result = Invoke-OpProcess @{ action = 'list' }
      $value = @{ captured_at = $now; items = $result.processes }
      if ($opArgs.passive -eq $true -and $opArgs.watch -eq $true) {
        $updates = @{}
        try {
          Initialize-MaterialClipboard
          $items = [VoiceMaterialClipboard]::Read([string]$opArgs.scope, $true)
          $updates.clipboard = @{ captured_at = $now; items = @($items) }
        } catch { } # A busy clipboard does not invalidate the process sample.
        $revision = if ('VoiceMaterialClipboard' -as [type]) { [VoiceMaterialClipboard]::DesktopRevision } else { -1 }
        if ($script:materialScope -ne $opArgs.scope -or $revision -lt 0 -or $script:desktopRevision -ne $revision) {
          try {
            $updates.overview = @{ captured_at = $now; windows = (Invoke-OpWindows); displays = (Invoke-OpDisplays) }
            $script:materialScope = $opArgs.scope
            $script:desktopRevision = $revision
          } catch { }
        }
        $value.updates = $updates
      }
      return $value
    }
    default { throw '设备资料分项无效。' }
  }
}

function Invoke-OpClipboard($opArgs) {
  $action = [string]$opArgs.action
  if ($action -eq 'get') {
    # 无文本时返回空串。系统访问失败沿用请求的错误回执，避免把仍有内容的剪贴板误报为空。
    $text = Get-Clipboard -Raw -ErrorAction Stop
    if ($null -eq $text) { $text = '' }
    $truncated = $text.Length -gt 20000
    if ($truncated) { $text = $text.Substring(0, 20000) }
    return @{ action = 'get'; text = $text; truncated = $truncated }
  } elseif ($action -eq 'set') {
    $text = [string]$opArgs.text
    if ($text.Length -gt 20000) { throw 'text（剪贴板正文）不能超过 20000 字符。' }
    if ('VoiceMaterialClipboard' -as [type]) {
      [VoiceMaterialClipboard]::Write({ Set-Clipboard -Value $text -ErrorAction Stop })
    } else {
      Set-Clipboard -Value $text -ErrorAction Stop
    }
    return @{ action = 'set'; text = $text }
  } else {
    throw "unknown clipboard action '$action'"
  }
}

function Invoke-OpProcess($opArgs) {
  $action = [string]$opArgs.action
  if ($action -eq 'list') {
    $result = @()
    foreach ($p in (Get-Process | Sort-Object Id)) {
      $path = $null
      try { $path = $p.Path } catch { $path = $null }
      $title = $null
      try {
        if ($p.MainWindowHandle -ne [IntPtr]::Zero) { $title = $p.MainWindowTitle }
      } catch { $title = $null }
      $result += @{ pid = [int]$p.Id; name = [string]$p.ProcessName; executablePath = $path; mainWindowTitle = $title }
    }
    if ($null -ne $opArgs.limit) {
      $page = Get-DeviceMetadataPage $result $opArgs 'processes'
      $page.action = 'list'
      return $page
    }
    return @{ action = 'list'; processes = $result }
  } elseif ($action -eq 'kill') {
    $force = if ($null -ne $opArgs.force) { [bool]$opArgs.force } else { $false }
    $targets = @()
    if ($null -ne $opArgs.pid -and [int]$opArgs.pid -gt 0) {
      $targets = @(Get-Process -Id ([int]$opArgs.pid) -ErrorAction SilentlyContinue)
    } elseif ($null -ne $opArgs.name -and [string]$opArgs.name -ne '') {
      $targets = @(Get-Process -Name ([string]$opArgs.name) -ErrorAction SilentlyContinue)
    } else {
      throw 'process kill requires pid or name'
    }
    $killed = @()
    foreach ($t in $targets) {
      if ($null -eq $t) { continue }
      try {
        Stop-Process -Id $t.Id -Force:$force -ErrorAction Stop
        $killed += [int]$t.Id
      } catch {
        # Best-effort: a process that already exited (or can't be killed by
        # this account) is simply not reported as killed.
      }
    }
    return @{ action = 'kill'; killedPids = $killed }
  } else {
    throw "unknown process action '$action'"
  }
}

function Invoke-OpDisplays {
  $screens = [System.Windows.Forms.Screen]::AllScreens
  $result = @()
  for ($i = 0; $i -lt $screens.Count; $i++) {
    $s = $screens[$i]
    $b = $s.Bounds
    $result += @{ index = $i; monitor_id = $s.DeviceName; rect = @{ x = [int]$b.X; y = [int]$b.Y; width = [int]$b.Width; height = [int]$b.Height }; primary = [bool]$s.Primary }
  }
  # Unary comma: keeps this an array on the pipeline even with exactly one
  # monitor (the common case on a single-display remote host) - see the
  # matching comment in Invoke-OpWindows for why a bare `return $result`
  # would otherwise collapse a 1-element array to a scalar hashtable, which
  # then serializes as a JSON object instead of a JSON array.
  return ,$result
}

function Invoke-OpCursorPosition {
  # Same virtual-screen coordinate space as Screen.Bounds (Invoke-OpDisplays)
  # and every window rect - no translation needed against either.
  $pos = [System.Windows.Forms.Cursor]::Position
  return @{ x = [int]$pos.X; y = [int]$pos.Y }
}

function Invoke-OpNotify($opArgs) {
  $title = [string]$opArgs.title
  $message = [string]$opArgs.message
  $appId = [string]$opArgs.appId
  # The standard reflection-load technique for the WinRT toast APIs from
  # Windows PowerShell 5.1 (no third-party module). Using the well-known
  # built-in PowerShell AUMID as $appId (the caller's default) works on stock
  # Windows 10/11 with no app registration.
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
  $template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
  $textNodes = $template.GetElementsByTagName('text')
  [void]$textNodes.Item(0).AppendChild($template.CreateTextNode($title))
  [void]$textNodes.Item(1).AppendChild($template.CreateTextNode($message))
  $toast = [Windows.UI.Notifications.ToastNotification]::new($template)
  $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
  $notifier.Show($toast)
  return @{ shown = $true }
}

function Invoke-OpLaunch($opArgs) {
  $appName = [string]$opArgs.name
  $launchArgs = @()
  if ($null -ne $opArgs.args) {
    foreach ($item in @($opArgs.args)) { $launchArgs += [string]$item }
  }
  $target = $appName
  if ($appName -notmatch '[\\/]' -and $appName -notmatch '\.exe$') {
    $command = Get-Command $appName -ErrorAction SilentlyContinue
    if ($null -ne $command) { $target = $command.Source } else { throw "cannot resolve application '$appName' on the search path" }
  }
  # -ArgumentList binds an empty array as $null, which Start-Process rejects
  # outright - only pass it when there is at least one real argument.
  $startParams = @{ FilePath = $target; PassThru = $true }
  if ($launchArgs.Count -gt 0) { $startParams['ArgumentList'] = $launchArgs }
  $process = Start-Process @startParams

  # Some modern packaged apps (Windows 11's own Notepad/Calculator among
  # them) resolve to a launcher stub: Start-Process's pid exits almost
  # immediately once it hands off to the real, differently-pid'd process that
  # actually owns the window. Prefer a same-image process that has a window,
  # once one shows up, so later app_list/screen_read/click calls address a
  # process id that is still alive and actually has something to look at.
  $resolvedId = [int]$process.Id
  $imageName = [System.IO.Path]::GetFileNameWithoutExtension($target)
  for ($i = 0; $i -lt 40; $i++) {
    $stillRunning = Get-Process -Id $resolvedId -ErrorAction SilentlyContinue
    $ownsWindow = ($null -ne $stillRunning) -and ($stillRunning.MainWindowHandle -ne [IntPtr]::Zero)
    if ($ownsWindow) { break }
    $candidate = Get-Process -Name $imageName -ErrorAction SilentlyContinue |
      Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero } |
      Select-Object -First 1
    if ($null -ne $candidate) { $resolvedId = [int]$candidate.Id; break }
    Start-Sleep -Milliseconds 150
  }

  $path = $null
  try {
    $path = (Get-Process -Id $resolvedId -ErrorAction Stop).Path
  } catch {
    $path = $null
  }
  return @{ processId = $resolvedId; executablePath = $path }
}

function Invoke-OpPowershell($opArgs) {
  $script = [string]$opArgs.script
  $timeoutMs = if ($null -ne $opArgs.timeoutMs) { [int]$opArgs.timeoutMs } else { 30000 }
  $maxOutputLength = if ($null -ne $opArgs.maxOutputLength) { [int]$opArgs.maxOutputLength } else { 20000 }

  # Written to its own temp file (not passed as a -Command argument) so
  # arbitrary script content - quotes, newlines, anything - never has to
  # survive a command-line-quoting round trip.
  $scriptPath = Join-Path $env:TEMP "dsh-ps-$([guid]::NewGuid().ToString('N')).ps1"
  [System.IO.File]::WriteAllText($scriptPath, $script, $Utf8NoBom)
  try {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $psi.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$scriptPath`""
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $process = [System.Diagnostics.Process]::Start($psi)
    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $completed = $process.WaitForExit($timeoutMs)
    if (-not $completed) {
      try { $process.Kill($true) } catch { }
      throw "powershell script did not finish within ${timeoutMs}ms and was killed"
    }
    $stdout = $stdoutTask.GetAwaiter().GetResult()
    $stderr = $stderrTask.GetAwaiter().GetResult()
    $truncated = $false
    if ($stdout.Length -gt $maxOutputLength) { $stdout = $stdout.Substring(0, $maxOutputLength); $truncated = $true }
    if ($stderr.Length -gt $maxOutputLength) { $stderr = $stderr.Substring(0, $maxOutputLength); $truncated = $true }
    return @{
      exitCode = [int]$process.ExitCode
      stdout = $stdout
      stderr = $stderr
      truncated = $truncated
    }
  } finally {
    Remove-Item -Path $scriptPath -Force -ErrorAction SilentlyContinue
  }
}

# ---------------------------------------------------------------------------
# Entry point.
# ---------------------------------------------------------------------------
function Read-DeviceBytes([int]$count) {
  $buffer = New-Object byte[] $count
  $offset = 0
  while ($offset -lt $count) {
    $read = $DeviceInput.Read($buffer, $offset, $count - $offset)
    if ($read -eq 0) {
      if ($offset -eq 0) { return $null }
      throw '设备管道消息中途结束。'
    }
    $offset += $read
  }
  return ,$buffer
}

function Write-DeviceResponse($payload) {
  $json = $payload | ConvertTo-Json -Depth 24 -Compress
  $bytes = $Utf8NoBom.GetBytes($json)
  if ($bytes.Length -eq 0 -or $bytes.Length -gt $DeviceMaxMessage) { throw '设备回执超过大小限制。' }
  $prefix = [byte[]]@((($bytes.Length -shr 24) -band 255), (($bytes.Length -shr 16) -band 255), (($bytes.Length -shr 8) -band 255), ($bytes.Length -band 255))
  $DeviceOutput.Write($prefix, 0, 4)
  $DeviceOutput.Write($bytes, 0, $bytes.Length)
  $DeviceOutput.Flush()
}

while ($true) {
  try {
    $prefix = Read-DeviceBytes 4
    if ($null -eq $prefix) { break }
    $length = ([int]$prefix[0] -shl 24) -bor ([int]$prefix[1] -shl 16) -bor ([int]$prefix[2] -shl 8) -bor [int]$prefix[3]
    if ($length -le 0 -or $length -gt 256 * 1024) { throw '设备请求长度无效。' }
    $bytes = Read-DeviceBytes $length
    if ($null -eq $bytes) { throw '设备请求缺少正文。' }
    $strictUtf8 = New-Object System.Text.UTF8Encoding($false, $true)
    $request = $strictUtf8.GetString($bytes) | ConvertFrom-Json
    if ($request.protocol_version -ne 1 -or $request.request_id -isnot [string] -or
        $request.request_id -notmatch '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' -or $request.op -isnot [string]) {
      throw '设备请求版本、编号或操作无效。'
    }
  } catch {
    # 无法建立可靠的消息边界时关闭管道，不能猜测下一个请求。
    [Console]::Error.WriteLine('设备请求管道无效。')
    exit 1
  }
  try {
    $opArgs = if ($null -ne $request.args) { $request.args } else { @{} }
    $result = $null
    switch ([string]$request.op) {
    'health' { $result = @{ session_id = [System.Diagnostics.Process]::GetCurrentProcess().SessionId } }
    'windows' { $result = Invoke-OpWindows }
    'material.metadata' { $result = Invoke-MaterialMetadata $opArgs }
    'apps' { $result = Invoke-OpApps $opArgs }
    'snapshot' { $result = Invoke-OpSnapshot $opArgs }
    'shot' { $result = Invoke-OpShot $opArgs }
    'tree' { $result = Invoke-OpTree $opArgs }
    'click' { $result = Invoke-OpClick $opArgs }
    'type' { $result = Invoke-OpType $opArgs }
    'scroll' { $result = Invoke-OpScroll $opArgs }
    'key' { $result = Invoke-OpKey $opArgs }
    'move' { $result = Invoke-OpMove $opArgs }
    'windowControl' { $result = Invoke-OpWindowControl $opArgs }
    'invokePattern' { $result = Invoke-OpInvokePattern $opArgs }
    'readText' { $result = Invoke-OpReadText $opArgs }
    'readTable' { $result = Invoke-OpReadTable $opArgs }
    'launch' { $result = Invoke-OpLaunch $opArgs }
    'clipboard' { $result = Invoke-OpClipboard $opArgs }
    'process' { $result = Invoke-OpProcess $opArgs }
    'displays' { $result = Invoke-OpDisplays }
    'cursorPosition' { $result = Invoke-OpCursorPosition }
    'notify' { $result = Invoke-OpNotify $opArgs }
    default { throw "unknown op '$($request.op)'" }
    }
    Write-DeviceResponse @{ protocol_version = 1; request_id = $request.request_id; ok = $true; result = $result }
  } catch {
    $message = $_.Exception.Message
    if ($null -eq $message -or $message.Length -eq 0) { $message = '设备操作失败。' }
    try {
      Write-DeviceResponse @{ protocol_version = 1; request_id = $request.request_id; ok = $false; error = @{ code = 'HELPER_ERROR'; message = $message } }
    } catch {
      [Console]::Error.WriteLine('设备回执写入失败。')
      exit 1
    }
  }
}
