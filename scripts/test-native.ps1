[CmdletBinding(DefaultParameterSetName='AllTargets')]
param(
  [switch]$NoRun,[string]$Filter='',[switch]$Release,[switch]$Ignored,
  [string]$Package='', # Package（只编译并测试所选工作区包）；缺省保留完整工作区。
  [Parameter(ParameterSetName='Library')][switch]$Lib,
  [Parameter(ParameterSetName='Example')][string]$Example=''
)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'desktop-pipeline.ps1')
. (Join-Path $PSScriptRoot 'download-sources.ps1')
$NativeTestRoot=Get-ProjectRoot
$SavedNativeTestEnv=@{}
foreach ($Name in @('CARGO_HOME','RUSTUP_HOME','CARGO_TARGET_DIR','RUSTFLAGS','CARGO_ENCODED_RUSTFLAGS')) {
  $SavedNativeTestEnv[$Name]=[Environment]::GetEnvironmentVariable($Name,'Process')
}
Enter-DesktopPipeline
try {
  $env:CARGO_HOME=Join-Path $NativeTestRoot '.local/tools/rust/cargo'
  $env:RUSTUP_HOME=Join-Path $NativeTestRoot '.local/tools/rust/rustup'
  $env:CARGO_TARGET_DIR=Join-Path $NativeTestRoot '.local/build/desktop/product'
  $env:RUSTFLAGS=Get-DesktopRustFlags $SavedNativeTestEnv['RUSTFLAGS']
  $env:CARGO_ENCODED_RUSTFLAGS=$null
  Push-Location $NativeTestRoot
  try {
    $TestArgs=@('test','--locked','--manifest-path','apps/desktop/Cargo.toml')
    if ($Package) {$TestArgs+=@('--package',$Package)} else {$TestArgs+='--workspace'}
    # 单包仍启用正式音频与 SSH（安全远程连接）组合；依赖特性由 Cargo 统一解析。
    $FeatureOwner=if ($Package -and $Package -ne 'voice-terminal-desktop') {'voice-desktop-common'} else {'voice-terminal-desktop'}
    $TestArgs+=@('--features',($FeatureOwner+'/native-audio,'+$FeatureOwner+'/ssh-device'))
    if ($Lib) {$TestArgs+='--lib'}
    if ($Example) {$TestArgs+=@('--example',$Example)}
    if ($NoRun) {$TestArgs+='--no-run'}
    if ($Release) {$TestArgs+='--release'}
    if ($Filter) {$TestArgs+=$Filter}
    if ($Ignored) {$TestArgs+=@('--','--ignored')}
    Invoke-SourceCargo -Executable (Join-Path $NativeTestRoot '.local/tools/rust/cargo/bin/cargo.exe') -Arguments $TestArgs
  } finally {Pop-Location}
} finally {
  foreach ($Name in $SavedNativeTestEnv.Keys) {[Environment]::SetEnvironmentVariable($Name,$SavedNativeTestEnv[$Name],'Process')}
  Exit-DesktopPipeline
}
