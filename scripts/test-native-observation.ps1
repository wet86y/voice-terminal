param(
  [string]$Ffmpeg, # Ffmpeg（显式选择旧采集验收，并指定已准备的程序绝对路径）。
  [switch]$LegacyCapture, # LegacyCapture（显式选择旧采集验收，缺省寻找本机 ffmpeg）。
  [switch]$Reference, # Reference（与旧 JavaScript 实现对照）。
  [switch]$Stress, # Stress（四万八千帧及已选择的旧采集管线压力验收）。
  [switch]$RealCapture # RealCapture（执行短暂真实桌面采集；不保存屏幕图像）。
)
$ErrorActionPreference='Stop'
$TaskRoot=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$TaskLocal=Join-Path $TaskRoot '.local'
$ReportRoot=Join-Path $TaskLocal ('cache/native-observation-'+(Get-Date -Format 'yyyyMMdd-HHmmss'))
[IO.Directory]::CreateDirectory($ReportRoot) | Out-Null
if ($LegacyCapture -or $Ffmpeg) {
  if (-not $Ffmpeg) {$Ffmpeg=(Get-Command ffmpeg.exe -ErrorAction Stop).Source}
  $Ffmpeg=(Resolve-Path -LiteralPath $Ffmpeg -ErrorAction Stop).Path
}
if ($Reference) {$ReferenceNode=(Get-Command node.exe -ErrorAction Stop).Source}
$Scope=[ordered]@{'常规契约'=$true;'参考对照'=[bool]$Reference;'压力验收'=[bool]$Stress;'旧采集'=[bool]$Ffmpeg;'实屏采集'=[bool]$RealCapture}
$SelectedScope=@($Scope.Keys | Where-Object {$Scope[$_]})
$SkippedScope=@($Scope.Keys | Where-Object {-not $Scope[$_]})
$Scope | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $ReportRoot 'scope.json') -Encoding UTF8
Write-Host ('已选择：'+($SelectedScope -join '、')+'；未执行专项：'+($SkippedScope -join '、'))
$SavedEnvironment=@{}
foreach ($TaskVariable in @('CARGO_HOME','RUSTUP_HOME','CARGO_TARGET_DIR','CARGO_MANIFEST_DIR','CARGO_ENCODED_RUSTFLAGS','RUSTFLAGS','TEMP','TMP')) {
  $SavedEnvironment[$TaskVariable]=[Environment]::GetEnvironmentVariable($TaskVariable,'Process')
}
$env:CARGO_HOME=Join-Path $TaskLocal 'tools/rust/cargo'
$env:RUSTUP_HOME=Join-Path $TaskLocal 'tools/rust/rustup'
$env:CARGO_TARGET_DIR=Join-Path $TaskLocal 'build/desktop/product'
$env:CARGO_MANIFEST_DIR=Join-Path $TaskRoot 'apps/desktop/common'
$env:CARGO_ENCODED_RUSTFLAGS=$null
$env:RUSTFLAGS='-C target-feature=+crt-static'
$env:TEMP=Join-Path $TaskLocal 'tmp';$env:TMP=$env:TEMP
$Cargo=Join-Path $env:CARGO_HOME 'bin/cargo.exe'
Push-Location $TaskRoot
try {
  $BuildMessages=Join-Path $ReportRoot 'build-messages.jsonl'
  $BuildErrors=Join-Path $ReportRoot 'build.log'
  $BuildInfo=[Diagnostics.ProcessStartInfo]::new()
  $BuildInfo.FileName=$Cargo;$BuildInfo.WorkingDirectory=$TaskRoot
  # 与正式原生入口复用同一软件源配置及 target（编译缓存），不另建源或环境。
  $BuildInfo.Arguments='--config "'+(Join-Path $TaskLocal 'cache/cargo/source.toml')+'" test --release --manifest-path apps/desktop/Cargo.toml -p voice-desktop-common --features ssh-device,native-audio --offline --locked --lib --no-run --message-format=json'
  $BuildInfo.UseShellExecute=$false;$BuildInfo.CreateNoWindow=$true;$BuildInfo.RedirectStandardOutput=$true;$BuildInfo.RedirectStandardError=$true
  $BuildProcess=[Diagnostics.Process]::new();$BuildProcess.StartInfo=$BuildInfo
  if (-not $BuildProcess.Start()) {throw '没有启动验收编译'}
  $BuildOut=$BuildProcess.StandardOutput.ReadToEndAsync();$BuildErr=$BuildProcess.StandardError.ReadToEndAsync()
  $BuildTimer=[Diagnostics.Stopwatch]::StartNew();$BuildNotice=0.
  while (-not $BuildProcess.WaitForExit(1000)) {
    if ($BuildTimer.Elapsed.TotalSeconds-$BuildNotice -ge 20) {Write-Host ('验收编译仍在运行，已用时 '+[Math]::Round($BuildTimer.Elapsed.TotalSeconds)+' 秒');$BuildNotice=$BuildTimer.Elapsed.TotalSeconds}
  }
  [IO.File]::WriteAllText($BuildMessages,$BuildOut.GetAwaiter().GetResult())
  [IO.File]::WriteAllText($BuildErrors,$BuildErr.GetAwaiter().GetResult())
  $BuildExit=$BuildProcess.ExitCode;$BuildProcess.Dispose()
  if ($BuildExit) {Get-Content -LiteralPath $BuildErrors -Tail 35;throw '原生观察验收编译失败；软件源配置由 scripts/test-native.ps1 维护，缺少时请通过正式原生入口准备。'}
  $Executable=Get-Content -LiteralPath $BuildMessages -Encoding UTF8 | ForEach-Object {
    try {$Message=$_ | ConvertFrom-Json;if ($Message.reason -eq 'compiler-artifact' -and $Message.target.name -eq 'voice_desktop_common' -and $Message.executable) {$Message.executable}} catch {}
  } | Select-Object -Last 1
  if (-not $Executable) {throw '编译没有提供测试程序路径'}
  $Results=[Collections.Generic.List[object]]::new()
  function Invoke-ObservationCase([string]$Name,[string[]]$Arguments,[hashtable]$Environment=@{}) {
    $OutPath=Join-Path $ReportRoot ($Name+'.log')
    $ErrPath=Join-Path $ReportRoot ($Name+'.stderr.log')
    $Start=[Diagnostics.ProcessStartInfo]::new()
    $Start.FileName=$Executable;$Start.Arguments=$Arguments -join ' ';$Start.WorkingDirectory=$TaskRoot
    $Start.UseShellExecute=$false;$Start.CreateNoWindow=$true;$Start.RedirectStandardOutput=$true;$Start.RedirectStandardError=$true
    foreach ($Key in $Environment.Keys) {$Start.EnvironmentVariables[$Key]=$Environment[$Key]}
    $Process=[Diagnostics.Process]::new();$Process.StartInfo=$Start
    if (-not $Process.Start()) {throw '测试程序没有启动'}
    $OutTask=$Process.StandardOutput.ReadToEndAsync();$ErrTask=$Process.StandardError.ReadToEndAsync()
    $Timer=[Diagnostics.Stopwatch]::StartNew();$LastNotice=0.;$PeakWorking=0L;$PeakPrivate=0L
    while (-not $Process.HasExited) {
      try {$Process.Refresh();$PeakWorking=[Math]::Max($PeakWorking,$Process.PeakWorkingSet64);$PeakPrivate=[Math]::Max($PeakPrivate,$Process.PrivateMemorySize64)} catch {}
      if ($Timer.Elapsed.TotalSeconds-$LastNotice -ge 20) {Write-Host ($Name+' 仍在验证，已用时 '+[Math]::Round($Timer.Elapsed.TotalSeconds)+' 秒');$LastNotice=$Timer.Elapsed.TotalSeconds}
      if ($Timer.Elapsed.TotalSeconds -gt 900) {$Process.Kill();throw ('测试超时：'+$Name)}
      Start-Sleep -Milliseconds 100
    }
    $Process.WaitForExit()
    $Output=$OutTask.GetAwaiter().GetResult();$Errors=$ErrTask.GetAwaiter().GetResult()
    [IO.File]::WriteAllText($OutPath,$Output);[IO.File]::WriteAllText($ErrPath,$Errors)
    $Row=[ordered]@{'用例'=$Name;'退出码'=$Process.ExitCode;'实际秒数'=$Timer.Elapsed.TotalSeconds;'处理器秒数'=$Process.TotalProcessorTime.TotalSeconds;'进程工作集峰值字节'=$PeakWorking;'采样私有内存峰值字节'=$PeakPrivate;'输出日志'=$OutPath;'错误日志'=$ErrPath}
    $MemoryLimit=if ($Name.StartsWith('stress-')) {512L*1024*1024} else {$null}
    $Row['私有内存验收上限字节']=$MemoryLimit
    $Results.Add($Row);$Results | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $ReportRoot 'results.json') -Encoding UTF8
    Write-Host $Output
    if ($Process.ExitCode -ne 0) {Write-Host $Errors;throw ('验收失败：'+$Name)}
    if ($MemoryLimit -and $PeakPrivate -gt $MemoryLimit) {throw ('压力测试进程超过独立内存上限：'+$Name)}
    $Process.Dispose()
  }
  # 常规观察测试刻意移除 Node.js（脚本运行时）搜索路径，验证产品运行不依赖它。
  Invoke-ObservationCase 'native-contract' @('observation','--test-threads=1') @{'PATH'=(Join-Path $env:SystemRoot 'System32')}
  Invoke-ObservationCase 'runtime-contract' @('ffmpeg','--test-threads=1')
  if ($Reference) {Invoke-ObservationCase 'reference-parity' @('reference_javascript','--ignored','--nocapture') @{'VOXLOCK_OBSERVATION_REFERENCE_NODE'=$ReferenceNode}}
  if ($RealCapture) {Invoke-ObservationCase 'native-desktop' @('real_native_desktop_capture','--ignored','--nocapture')}
  if ($Stress) {Invoke-ObservationCase 'stress-four-cycles' @('stress_four_native','--ignored','--nocapture')}
  if ($Ffmpeg) {
    Invoke-ObservationCase 'capture-synthetic' @('synthetic_ffmpeg_stream','--ignored','--nocapture') @{'VOXLOCK_TEST_FFMPEG'=$Ffmpeg}
    Invoke-ObservationCase 'capture-hard-exit' @('hard_exit_reaps_ffmpeg','--ignored','--nocapture') @{'VOXLOCK_TEST_FFMPEG'=$Ffmpeg}
    if ($RealCapture) {Invoke-ObservationCase 'capture-desktop' @('real_desktop_capture','--ignored','--nocapture') @{'VOXLOCK_TEST_FFMPEG'=$Ffmpeg}}
    if ($Stress) {Invoke-ObservationCase 'stress-capture-pipeline' @('stress_ffmpeg_native_pipeline','--ignored','--nocapture') @{'VOXLOCK_TEST_FFMPEG'=$Ffmpeg}}
  }
  Write-Host ('原生观察所选范围验收通过（'+($SelectedScope -join '、')+'）；报告：'+$ReportRoot)
} finally {
  Pop-Location
  foreach ($TaskVariable in $SavedEnvironment.Keys) {[Environment]::SetEnvironmentVariable($TaskVariable,$SavedEnvironment[$TaskVariable],'Process')}
}
