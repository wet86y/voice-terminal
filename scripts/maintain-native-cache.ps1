param(
  [switch]$Apply,
  [ValidateSet('debug','release')][string[]]$ResetProfiles=@(),
  [switch]$IncludeLegacy
)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'desktop-pipeline.ps1')
$NativeCacheRoot=Get-ProjectRoot
Enter-DesktopPipeline
try {
  # 持有正式流水线互斥后，再核对绕过入口的原生编译及缓存内运行程序。
  $CacheRoots=@('.local/build/desktop/product','.local/build/desktop/audit-test','apps/desktop/target') | ForEach-Object {[IO.Path]::GetFullPath((Join-Path $NativeCacheRoot $_))+'\'}
  $Active=@(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
    if ($_.Name -match '^(cargo|rustc|rustdoc|link|lib|cmake|ninja)\.exe$') {return $true}
    if ($_.ExecutablePath) {foreach ($CacheRoot in $CacheRoots) {if ($_.ExecutablePath.StartsWith($CacheRoot,[StringComparison]::OrdinalIgnoreCase)) {return $true}}}
    return $false
  })
  if ($Active.Count) {throw ('原生编译或缓存程序仍在运行，未回收：'+(($Active | ForEach-Object {$_.Name+' PID='+$_.ProcessId}) -join '；'))}
  $Pending=@(Get-ChildItem -LiteralPath (Join-Path $NativeCacheRoot '.local/tmp') -File -ErrorAction Stop | Where-Object {$_.Name -match 'transaction.*\.json$'})
  if ($Pending.Count) {throw ('存在未完成工作区事务，未回收：'+(($Pending.Name) -join '、'))}
  $NativeCacheArgs=@('-I','-B','-X','utf8',(Join-Path $PSScriptRoot 'native_cache.py'))
  if ($Apply) {$NativeCacheArgs+='--apply'}
  if ($IncludeLegacy) {$NativeCacheArgs+='--include-legacy'}
  foreach ($Profile in $ResetProfiles) {$NativeCacheArgs+=@('--reset-profile',$Profile)}
  & (Join-Path $NativeCacheRoot '.local/runtimes/python/python.exe') @NativeCacheArgs
  if ($LASTEXITCODE) {throw '原生缓存维护未完成；已保留错误范围以外的文件。'}
} finally {Exit-DesktopPipeline}
