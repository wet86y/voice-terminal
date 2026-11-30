param([switch]$NoRun,[string]$Filter='',[switch]$Release,[switch]$Ignored) # NoRun（只编译测试）；Filter（测试名称筛选）。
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
    $TestArgs=@('test','--locked','--manifest-path','apps/desktop/Cargo.toml','--workspace','--features','voice-terminal-desktop/native-audio,voice-terminal-desktop/ssh-device')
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
