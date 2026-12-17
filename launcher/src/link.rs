//! reasync:// links ("Open project" on Discord and the dashboard). Windows starts ReaSync.exe with the
//! link as its argument. If a launcher window is already open, the new one hands the link over (a file
//! next to the logs) and quits, and the open window takes it from there.

use std::fs::File;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

/// The link this ReaSync.exe was started with, if any.
pub fn from_args(args: impl Iterator<Item = String>) -> Option<String> {
    args.skip(1).find(|a| a.to_ascii_lowercase().starts_with("reasync:")).map(|a| a.chars().take(2000).collect())
}

/// %APPDATA%\REAPER\ReaSync (where the helper keeps launcher.json and the logs).
pub fn base_dir() -> PathBuf {
    let appdata = std::env::var_os("APPDATA").map(PathBuf::from).unwrap_or_else(|| PathBuf::from("."));
    appdata.join("REAPER").join("ReaSync")
}

/// The ReaSync version in a folder (its reasync_bridge.py's VERSION line), e.g. [1, 4, 7].
pub fn folder_version(dir: &Path) -> Vec<u32> {
    let text = std::fs::read_to_string(dir.join("reasync_bridge.py")).unwrap_or_default();
    text.lines()
        .find(|l| l.starts_with("VERSION = "))
        .and_then(|l| l.split('"').nth(1))
        .map(|v| v.split('.').map(|x| x.parse().unwrap_or(0)).collect())
        .unwrap_or_default()
}

/// Started from a copy that isn't the installed one (an old download, an old shortcut)? If the copy in
/// Program Files is at least as new, start that one instead (same arguments) and say so: there's only
/// ever one ReaSync in use, the one the Start menu opens.
pub fn hand_to_installed() -> bool {
    if std::env::var_os("REASYNC_NO_LINKS").is_some() || std::env::var_os("REASYNC_PORTABLE").is_some() {
        return false;
    }
    let Some(pf) = std::env::var_os("ProgramFiles").map(|p| PathBuf::from(p).join("ReaSync")) else { return false };
    let Some(here) = std::env::current_exe().ok().and_then(|e| e.parent().map(Path::to_path_buf)) else { return false };
    let exe = pf.join("ReaSync.exe");
    if !exe.is_file() {
        return false;
    }
    let same = match (std::fs::canonicalize(&here), std::fs::canonicalize(&pf)) {
        (Ok(a), Ok(b)) => a == b,
        _ => true,
    };
    if same || folder_version(&pf) < folder_version(&here) {
        return false;
    }
    std::process::Command::new(&exe).args(std::env::args().skip(1)).current_dir(&pf).spawn().is_ok()
}

fn inbox(base: &Path) -> PathBuf {
    base.join("open_link.txt")
}

pub enum Lock {
    /// this is the only window (keep it for as long as the window is open)
    Mine(File),
    /// another launcher window has it
    Taken,
    /// couldn't tell (e.g. the folder can't be written): carry on as if alone
    Unknown,
}

/// Held for as long as this window is open: a second ReaSync.exe can't take it.
pub fn take_lock(base: &Path) -> Lock {
    let _ = std::fs::create_dir_all(base);
    let mut o = std::fs::OpenOptions::new();
    o.write(true).create(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        o.share_mode(0); // (nobody else may open it while we hold it)
    }
    match o.open(base.join("launcher.lock")) {
        Ok(f) => Lock::Mine(f),
        Err(e) if e.raw_os_error() == Some(32) => Lock::Taken, // ERROR_SHARING_VIOLATION
        Err(_) => Lock::Unknown,
    }
}

/// Tries for a few seconds (an update starts the new window just before the old one closes).
pub fn wait_for_lock(base: &Path, secs: u64) -> Lock {
    let end = Instant::now() + Duration::from_secs(secs);
    loop {
        match take_lock(base) {
            Lock::Taken if Instant::now() < end => std::thread::sleep(Duration::from_millis(150)),
            other => return other,
        }
    }
}

/// For the window that's already open: a link, or "" for "just come to the front".
pub fn hand_over(base: &Path, link: &str) -> bool {
    let tmp = base.join("open_link.tmp");
    std::fs::write(&tmp, link.as_bytes()).is_ok() && std::fs::rename(&tmp, inbox(base)).is_ok()
}

/// What another ReaSync.exe handed over since the last look: Some(link or "").
pub fn take_handed(base: &Path) -> Option<String> {
    let p = inbox(base);
    let s = std::fs::read_to_string(&p).ok()?;
    let _ = std::fs::remove_file(&p);
    Some(s.trim().chars().take(2000).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_folder_versions() {
        let d = std::env::temp_dir().join(format!("rs-ver-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("reasync_bridge.py"), "x = 1\nVERSION = \"1.4.10\"   # bump\n").unwrap();
        assert_eq!(folder_version(&d), vec![1, 4, 10]);
        assert!(folder_version(&d) > vec![1, 4, 9]);
        assert!(folder_version(&d.join("nope")) < vec![1, 3, 6]);
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn link_from_args() {
        let a = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>().into_iter();
        assert_eq!(from_args(a(&["exe", "reasync://open/?p=X"])).as_deref(), Some("reasync://open/?p=X"));
        assert_eq!(from_args(a(&["exe", "--python", "py", "REASYNC://open/?p=Y"])).as_deref(), Some("REASYNC://open/?p=Y"));
        assert_eq!(from_args(a(&["exe", "--tab", "log"])), None);
    }

    #[test]
    fn hand_over_and_take() {
        let d = std::env::temp_dir().join(format!("reasync-link-test-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&d);
        assert!(take_handed(&d).is_none());
        assert!(hand_over(&d, "reasync://open/?p=Z"));
        assert_eq!(take_handed(&d).as_deref(), Some("reasync://open/?p=Z"));
        assert!(take_handed(&d).is_none());
        let first = take_lock(&d);
        assert!(matches!(first, Lock::Mine(_)));
        #[cfg(windows)]
        assert!(matches!(take_lock(&d), Lock::Taken), "a second window can't take the lock");
        drop(first);
        assert!(matches!(take_lock(&d), Lock::Mine(_)));
        let _ = std::fs::remove_dir_all(&d);
    }
}
