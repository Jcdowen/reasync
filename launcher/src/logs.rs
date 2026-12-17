//! The Log tab: follows today's log file (the bridge's, the launcher's or ReaSync's in REAPER),
//! reading only what was added since last time.

use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Source {
    Bridge,
    Reaper,
    Launcher,
}

impl Source {
    pub const ALL: [Source; 3] = [Source::Bridge, Source::Reaper, Source::Launcher];
    pub fn label(self) -> &'static str {
        match self {
            Source::Bridge => "Connection (bridge)",
            Source::Reaper => "ReaSync in REAPER",
            Source::Launcher => "Launcher",
        }
    }
    fn prefix(self) -> &'static str {
        match self {
            Source::Bridge => "bridge",
            Source::Reaper => "reasync",
            Source::Launcher => "launcher",
        }
    }
}

pub const MAX_LINES: usize = 3000;

pub struct Tail {
    pub source: Source,
    path: PathBuf,
    offset: u64,
    partial: String,
    pub lines: Vec<String>,
}

impl Tail {
    pub fn new(source: Source) -> Tail {
        Tail { source, path: PathBuf::new(), offset: 0, partial: String::new(), lines: Vec::new() }
    }

    pub fn file_for(dir: &Path, source: Source, day: &str) -> PathBuf {
        dir.join(format!("{}-{}.log", source.prefix(), day))
    }

    /// Read what's new. Returns true if lines were added. A new day's file (or a shorter file) starts over.
    pub fn poll(&mut self, dir: &Path, day: &str) -> bool {
        let path = Self::file_for(dir, self.source, day);
        if path != self.path {
            self.path = path;
            self.offset = 0;
            self.partial.clear();
            self.lines.clear();
        }
        let Ok(mut f) = File::open(&self.path) else { return false };
        let len = f.metadata().map(|m| m.len()).unwrap_or(0);
        if len < self.offset {
            self.offset = 0;
            self.partial.clear();
            self.lines.clear();
        }
        if len == self.offset {
            return false;
        }
        // first look at a big file: only its end matters
        if self.offset == 0 && len > 512 * 1024 {
            self.offset = len - 512 * 1024;
        }
        if f.seek(SeekFrom::Start(self.offset)).is_err() {
            return false;
        }
        let mut buf = Vec::new();
        if f.read_to_end(&mut buf).is_err() {
            return false;
        }
        self.offset += buf.len() as u64;
        self.partial.push_str(&String::from_utf8_lossy(&buf));
        let mut added = false;
        while let Some(i) = self.partial.find('\n') {
            let line: String = self.partial.drain(..=i).collect();
            self.lines.push(line.trim_end_matches(['\r', '\n']).to_string());
            added = true;
        }
        if self.lines.len() > MAX_LINES {
            let cut = self.lines.len() - MAX_LINES;
            self.lines.drain(..cut);
        }
        added
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn follows_appends_and_restarts() {
        let dir = std::env::temp_dir().join(format!("reasync-tail-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let p = Tail::file_for(&dir, Source::Bridge, "2026-12-17");
        std::fs::write(&p, "one\ntwo\nthr").unwrap();
        let mut t = Tail::new(Source::Bridge);
        assert!(t.poll(&dir, "2026-12-17"));
        assert_eq!(t.lines, vec!["one", "two"]);
        std::fs::OpenOptions::new().append(true).open(&p).unwrap().write_all(b"ee\r\nfour\n").unwrap();
        assert!(t.poll(&dir, "2026-12-17"));
        assert_eq!(t.lines, vec!["one", "two", "three", "four"]);
        assert!(!t.poll(&dir, "2026-12-17"));
        std::fs::write(&p, "new\n").unwrap(); // rotated / truncated
        assert!(t.poll(&dir, "2026-12-17"));
        assert_eq!(t.lines, vec!["new"]);
        assert!(!t.poll(&dir, "2026-12-18")); // a new day, no file yet
        assert!(t.lines.is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
