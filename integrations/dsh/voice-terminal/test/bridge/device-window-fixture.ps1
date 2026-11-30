param([Parameter(Mandatory=$true)][string]$Helper)
# Window fixtures（窗口夹具）：使用内存图像和虚构句柄，不采集真实屏幕、不注入真实输入。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type @'
using System;
public static class DshRemoteWin32 {
  public static int Calls = 0;
  public static IntPtr GetForegroundWindow() { return new IntPtr(1); }
  public static bool IsIconic(IntPtr hwnd) { return false; }
  public static bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags) { Calls++; return false; }
  public static string WindowTitle(IntPtr hwnd) { return "Fixture"; }
  public static string WindowClass(IntPtr hwnd) { return "Fixture"; }
}
'@
$tokens = $null
$errors = $null
$syntax = [System.Management.Automation.Language.Parser]::ParseFile($Helper, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw '辅助脚本语法失败。' }
foreach ($name in @('Get-SnapshotRecord', 'Get-StringHash', 'Get-BitmapHash', 'Get-TreeHashText',
    'Invoke-OpClick', 'Invoke-OpMove', 'Assert-ScreenPointInWindow')) {
  $definition = $syntax.Find({param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
  }, $true)
  Invoke-Expression $definition.Extent.Text
}
function Get-WindowRectInfo { return @{x=0;y=0;width=800;height=600} }
function Get-ProcessFacts { return @{pid=20;executablePath='fixture.exe'} }
function Get-WindowBitmap {
  $bitmap = New-Object System.Drawing.Bitmap 800,600
  $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
  try { $graphics.Clear([System.Drawing.Color]::Blue) } finally { $graphics.Dispose() }
  return $bitmap
}
$script:uiaCalls = 0
function Get-UiaElement { $script:uiaCalls++; throw '虚构程序没有无障碍信息' }
$snapshot = Get-SnapshotRecord ([IntPtr]1) 100 16
if ($script:TreeStatus -ne 'unavailable' -or $snapshot.elementCount -ne 0 -or -not $snapshot.shotHash) { throw '结构失败时窗口观察未保留。' }
$script:uiaCalls = 0
$visual = Get-SnapshotRecord ([IntPtr]1) 100 16 $true
if ($script:uiaCalls -ne 0 -or $visual.processId -ne 20 -or -not $visual.shotHash) { throw '纯视觉复核仍依赖无障碍提供方。' }
function Resolve-Window { return [IntPtr]1 }
function Get-ClientPoint { param($hwnd,$rect,$x,$y) return @{x=$x;y=$y} }
function Get-ActionOutcome { param($hwnd,$action,$delivered,$restored,$detail) return @{action=$action;delivered=$delivered} }
$script:mouseCalls = 0
function Post-Click { $script:mouseCalls++ }
function Post-MouseMove { $script:mouseCalls++ }
$clicked = Invoke-OpClick @{request=@{windowId=1;x=10;y=20;button='left';hardware=$false};focusFallback=$false}
$moved = Invoke-OpMove @{request=@{windowId=1;x=10;y=20;hardware=$false};focusFallback=$false}
if ($script:uiaCalls -ne 0 -or $script:mouseCalls -ne 2 -or $clicked.delivered -ne 'posted' -or $moved.delivered -ne 'posted') { throw '坐标鼠标路径仍然依赖无障碍结构。' }
Write-Output 'Window image, visual fallback and coordinate fixtures passed.'
