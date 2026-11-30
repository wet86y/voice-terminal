param([Parameter(Mandatory=$true)][string]$Helper)
# Client coordinates（客户区坐标验证）：只创建本测试拥有的隐藏窗口，不采集或操作用户窗口。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class DshRemoteWin32 {
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
  [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X, Y; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr window, out RECT rect);
  [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr window, out RECT rect);
  [DllImport("user32.dll")] public static extern bool ScreenToClient(IntPtr window, ref POINT point);
  [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr window, ref POINT point);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr window, uint message, IntPtr first, IntPtr second);
  [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
}
'@
[void][DshRemoteWin32]::SetThreadDpiAwarenessContext([IntPtr](-4))
$tokens = $null; $errors = $null
$syntax = [System.Management.Automation.Language.Parser]::ParseFile($Helper, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw '辅助脚本语法失败。' }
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
    $screen = New-Object DshRemoteWin32+POINT
    $screen.X = 73; $screen.Y = 91
    if (-not [DshRemoteWin32]::ClientToScreen($windowHandle, [ref]$screen)) { throw '夹具客户区转换失败。' }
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
Write-Output '独立隐藏窗口的坐标转换与实际鼠标消息落点验证通过。'
