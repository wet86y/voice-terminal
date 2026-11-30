//! 独立桌面四角验证，不由正式程序调用。
#[cfg(windows)]
mod desktop;
#[cfg(windows)]
mod verify;
#[cfg(windows)]
use voice_desktop_common;

#[cfg(windows)]
fn main() {
    let result = match std::env::args().nth(1).as_deref() {
        Some("--verify") => verify::run(),
        None | Some("--demo") => desktop::demo(),
        _ => Err("使用 --demo（交互演示）或 --verify（验证真实 Windows 采集）".into()),
    };
    if let Err(error) = result {
        eprintln!("{error}");
        std::process::exit(1);
    }
}

#[cfg(not(windows))]
fn main() {
    eprintln!("此验证程序需要 Windows 交互桌面。");
    std::process::exit(1);
}
