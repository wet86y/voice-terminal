param([Parameter(Mandatory=$true)][string]$Helper)
# Helper bounds（辅助读取边界）：仅加载指定函数，使用虚构控件及剪贴板，不访问真实用户桌面。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
$parseTokens = $null
$parseErrors = $null
$syntax = [System.Management.Automation.Language.Parser]::ParseFile($Helper, [ref]$parseTokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw '辅助脚本语法无效。' }
foreach ($functionName in @('Invoke-OpReadText', 'Invoke-OpReadTable', 'Invoke-OpClipboard', 'Get-DeviceMetadataPage')) {
  $definition = $syntax.Find({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $functionName
  }, $true)
  if ($null -eq $definition) { throw "缺少测试目标函数：$functionName" }
  Invoke-Expression $definition.Extent.Text
}
function Resolve-Window { return [IntPtr]1 }
function Get-UiaElement { return $null }
function Find-ElementByRuntimeId { return $script:mockElement }
function Get-Clipboard { param([switch]$Raw, $ErrorAction) return ('文' * 20001) }
function Set-Clipboard { throw '测试不允许写入真实剪贴板。' }

$script:range = [PSCustomObject]@{}
$script:range | Add-Member ScriptMethod GetText {
  param($maximum)
  if ($maximum -lt 0) { throw '不允许先读取无限正文再截断。' }
  return ('ABCDEFGHIJK').Substring(0, [Math]::Min(11, $maximum))
}
$script:pattern = [PSCustomObject]@{ DocumentRange = $script:range }
$script:pattern | Add-Member ScriptMethod GetSelection { return ,@($script:range, $script:range) }
$script:mockElement = [PSCustomObject]@{}
$script:mockElement | Add-Member ScriptMethod TryGetCurrentPattern { param($id, $output) $output.Value = $script:pattern; return $true }
$textResult = Invoke-OpReadText @{windowId=1; elementId='1.2'; maxLength=7}
if ($textResult.text -ne 'ABCDEFG' -or -not $textResult.truncated -or
    $textResult.selectionText -ne 'ABCDEFG' -or -not $textResult.selectionTruncated) { throw '正文或选区上限失效。' }

$script:cell = [PSCustomObject]@{ Current = [PSCustomObject]@{ Name = ('字' * 8000) } }
$script:cell | Add-Member ScriptMethod TryGetCurrentPattern { param($id, $output) return $false }
$script:grid = [PSCustomObject]@{ Current = [PSCustomObject]@{ RowCount=2; ColumnCount=2 } }
$script:grid | Add-Member ScriptMethod GetItem { param($row, $column) return $script:cell }
$script:mockElement = [PSCustomObject]@{}
$script:mockElement | Add-Member ScriptMethod TryGetCurrentPattern {
  param($id, $output)
  if ($id -eq [System.Windows.Automation.GridPattern]::Pattern) { $output.Value=$script:grid; return $true }
  return $false
}
$tableResult = Invoke-OpReadTable @{windowId=1; elementId='1.2'; maxCells=4}
$totalLength = 0
foreach ($row in $tableResult.cells) { foreach ($value in $row) { $totalLength += $value.Length } }
if ($totalLength -ne 20000 -or -not $tableResult.cellTextTruncated -or $tableResult.truncated) { throw '表格总正文预算失效。' }
$limitedTable = Invoke-OpReadTable @{windowId=1; elementId='1.2'; maxCells=1}
if (-not $limitedTable.truncated -or $limitedTable.cells.Count -ne 1 -or $limitedTable.cells[0].Count -ne 1) { throw '单元格数量上限或单行数组结构失效。' }

$clipboardResult = Invoke-OpClipboard @{action='get'}
if ($clipboardResult.text.Length -ne 20000 -or -not $clipboardResult.truncated) { throw '剪贴板读取上限失效。' }
$rejected = $false
try { Invoke-OpClipboard @{action='set';text=('x' * 20001)} } catch { $rejected = $_.Exception.Message -match '20000' }
if (-not $rejected) { throw '过长剪贴板写入没有在调用系统前拒绝。' }
$items = @()
for ($index=0; $index -lt 300; $index++) {
  $items += @{pid=$index; name=('字' * 800); executablePath=('路' * 800); mainWindowTitle=('文' * 800)}
}
$page = Get-DeviceMetadataPage $items @{offset=0;limit=200} 'processes'
if (-not $page.truncated -or -not $page.metadataTruncated -or $page.nextOffset -le 0 -or $page.nextOffset -ge 200) { throw '元数据容量分页没有生效。' }
if (($page | ConvertTo-Json -Depth 24 -Compress).Length * 6 -gt 250000) { throw '元数据页超出任务回执预算。' }
$nextPage = Get-DeviceMetadataPage $items @{offset=$page.nextOffset;limit=1} 'processes'
if ($nextPage.processes[0].pid -ne $page.nextOffset) { throw '元数据下一页偏移错误。' }
Write-Output 'Bounded text, selection, table and clipboard fixtures passed.'
