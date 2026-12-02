param([Parameter(Mandatory=$true)][string]$Helper)
# Client coordinates（客户区坐标验证）：只创建本测试拥有的隐藏窗口，不采集或操作用户窗口。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$tokens = $null; $errors = $null
$syntax = [System.Management.Automation.Language.Parser]::ParseFile($Helper, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw '辅助脚本语法失败。' }
$native = $syntax.Find({param($node)
  $node -is [System.Management.Automation.Language.StringConstantExpressionAst] -and
    $node.Value.Contains('public static class DshRemoteWin32 {')
}, $true)
Add-Type -TypeDefinition $native.Value
[void][DshRemoteWin32]::SetThreadDpiAwarenessContext([IntPtr](-4))
foreach ($name in @('Get-WindowRectInfo', 'Assert-ScreenPointInWindow', 'Get-ClientPoint', 'Get-LParam', 'Post-Click', 'Invoke-OpClick')) {
  $definition = $syntax.Find({param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
  }, $true)
  if ($null -eq $definition) { throw "缺少待测函数：$name" }
  Invoke-Expression $definition.Extent.Text
}
function Resolve-Window { return $script:testWindow.Handle }
function Get-UiaElement { throw '坐标点击不允许依赖控件树。' }
function Get-ActionOutcome { param($window,$action,$delivered,$restored,$detail) return @{delivered=$delivered} }
foreach ($border in @('Sizable', 'None')) {
  $script:testWindow = New-Object System.Windows.Forms.Form
  try {
    $testWindow.ShowInTaskbar = $false
    $testWindow.StartPosition = 'Manual'
    $testWindow.FormBorderStyle = $border
    $testWindow.Location = New-Object System.Drawing.Point -600,-200
    $testWindow.Size = New-Object System.Drawing.Size 500,350
    $windowHandle = $testWindow.Handle
    if ($testWindow.Visible) { throw '夹具不得显示窗口或改变真实前台。' }
    $script:receivedPoint = $null
    $testWindow.Add_MouseDown({param($sender,$event) $script:receivedPoint = @($event.X,$event.Y)})
    $screen = $testWindow.PointToScreen([System.Drawing.Point]::new(73, 91))
    $rect = Get-WindowRectInfo $windowHandle
    $point = Get-ClientPoint $windowHandle $rect $screen.X $screen.Y
    if ($point.x -ne 73 -or $point.y -ne 91) { throw '客户区转换落点偏移。' }
    $outcome = Invoke-OpClick @{request=@{windowId=1;x=$screen.X;y=$screen.Y;button='left';hardware=$false};focusFallback=$false}
    [System.Windows.Forms.Application]::DoEvents()
    if ($outcome.delivered -ne 'posted' -or $null -eq $script:receivedPoint -or $receivedPoint[0] -ne 73 -or $receivedPoint[1] -ne 91) {
      throw '测试窗口实际收到的鼠标坐标不正确。'
    }
    $rejected = $false
    try { Get-ClientPoint $windowHandle $rect ($rect.x - 1) $rect.y | Out-Null } catch { $rejected = $true }
    if (-not $rejected) { throw '越界坐标未拒绝。' }
    if ($border -ne 'None') {
      $rejected = $false
      try { Get-ClientPoint $windowHandle $rect ($rect.x + 10) ($rect.y + 2) | Out-Null } catch { $rejected = $true }
      if (-not $rejected) { throw '非客户区被误当成客户区点击。' }
    }
  } finally { $testWindow.Dispose() }
}
# 隐藏的系统对话框拥有两层真实子窗口，确认消息发给按钮且坐标相对按钮。
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class DialogClickFixture {
  [DllImport("user32.dll", CharSet=CharSet.Unicode)]
  private static extern IntPtr CreateWindowEx(int ex, string cls, string title, uint style,
    int x, int y, int w, int h, IntPtr parent, IntPtr menu, IntPtr instance, IntPtr data);
  [DllImport("user32.dll")] public static extern bool DestroyWindow(IntPtr hwnd);
  [DllImport("user32.dll")] private static extern bool PeekMessage(out MSG msg, IntPtr hwnd, uint first, uint last, uint remove);
  [StructLayout(LayoutKind.Sequential)] private struct MSG {
    public IntPtr hwnd; public uint msg; public UIntPtr wp; public IntPtr lp;
    public uint time; public int x, y; public uint extra;
  }
  public static IntPtr Create(string cls, IntPtr parent, int x, int y, int w, int h) {
    uint style = parent == IntPtr.Zero ? 0x80000000u : 0x50000000u;
    var window = CreateWindowEx(0, cls, "", style, x, y, w, h, parent, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
    if (window == IntPtr.Zero) throw new InvalidOperationException("Cannot create fixture window");
    return window;
  }
  public static int MouseDownPoint(IntPtr hwnd) {
    MSG msg;
    return PeekMessage(out msg, hwnd, 0x201, 0x201, 1) ? msg.lp.ToInt32() : -1;
  }
}
'@
$dialog = [DialogClickFixture]::Create('#32770', [IntPtr]::Zero, -600, -200, 260, 220)
try {
  $page = [DialogClickFixture]::Create('Static', $dialog, 20, 30, 200, 140)
  $button = [DialogClickFixture]::Create('Button', $page, 10, 15, 85, 40)
  Post-Click $dialog 47 54 'left'
  if ([DialogClickFixture]::MouseDownPoint($button) -ne ((9 -shl 16) -bor 17)) {
    throw '对话框点击未落在嵌套按钮的预期客户区坐标。'
  }
} finally { [void][DialogClickFixture]::DestroyWindow($dialog) }
Write-Output '独立窗口与对话框子控件的坐标转换和实际投递验证通过。'
