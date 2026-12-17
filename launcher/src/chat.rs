//! The Chat tab's data: ReaSync in REAPER writes what its windows show into ui_state.json (every 0.4 s
//! when it changes) and reads commands dropped into ui_cmd/*.json - the same two files its own
//! Chat & progress window used, so the launcher can stand in for it.

use serde::Deserialize;
use serde_json::{json, Value};
use std::path::Path;
use std::time::SystemTime;

#[derive(Deserialize, Clone, Default, Debug)]
#[serde(default)]
pub struct Progress {
    pub text: String,
    pub col: Vec<f32>,
    pub frac: Option<f32>,
}

#[derive(Deserialize, Clone, Default, Debug)]
#[serde(default)]
pub struct Person {
    pub name: String,
    pub color: String,
    pub rec: bool,
    pub line: String,
    pub reh: Option<String>,
    pub sync: Option<String>,
    pub sync_col: Vec<f32>,
    pub last: Option<String>,
}

#[derive(Deserialize, Clone, Default, Debug)]
#[serde(default)]
pub struct Message {
    pub who: String,
    pub text: String,
    pub t: f64,
    pub color: String,
}

#[derive(Deserialize, Clone, Default, Debug)]
#[serde(default)]
pub struct UiState {
    pub live: bool,
    pub project: Option<String>,
    pub others: u64,
    pub unread: u64,
    pub paused: bool,
    /// tracks waiting in REAPER's "pick which version to keep" pop-up (nothing syncs until it's answered)
    pub compare: u64,
    /// ReaSync's latest message in REAPER (e.g. "Requested the server's project")
    pub msg: Option<String>,
    /// Full-res audio on for this project, and how many takes play proxies (1.4.0+)
    pub full_res: bool,
    pub proxies: u64,
    #[serde(deserialize_with = "list")]
    pub progress: Vec<Progress>,
    #[serde(deserialize_with = "list")]
    pub recording: Vec<String>,
    #[serde(deserialize_with = "list")]
    pub people: Vec<Person>,
    #[serde(deserialize_with = "list")]
    pub feed: Vec<String>,
    #[serde(deserialize_with = "list")]
    pub chat: Vec<Message>,
}

/// Lua's JSON writes an empty table as {} - take that (or anything odd) as an empty list.
fn list<'de, D, T>(d: D) -> Result<Vec<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: serde::de::DeserializeOwned,
{
    let v = Value::deserialize(d)?;
    Ok(match v {
        Value::Array(a) => a.into_iter().filter_map(|x| serde_json::from_value(x).ok()).collect(),
        _ => Vec::new(),
    })
}

pub fn parse(text: &str) -> Option<UiState> {
    serde_json::from_str(text).ok()
}

/// ReaSync is running in REAPER: its heartbeat (reasync_alive.json) is fresh, and it didn't stop.
pub fn reasync_running(base: &Path, now: f64) -> bool {
    std::fs::read_to_string(base.join("reasync_alive.json"))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.get("t").and_then(Value::as_f64))
        .map(|t| t > 0.0 && now - t < 6.0)
        .unwrap_or(false)
}

/// Reads ui_state.json again only when it changed.
#[derive(Default)]
pub struct Watch {
    stamp: Option<(SystemTime, u64)>,
    pub state: Option<UiState>,
}

impl Watch {
    pub fn poll(&mut self, base: &Path) -> bool {
        let path = base.join("ui_state.json");
        let Ok(meta) = std::fs::metadata(&path) else { return false };
        let stamp = (meta.modified().unwrap_or(SystemTime::UNIX_EPOCH), meta.len());
        if self.stamp == Some(stamp) {
            return false;
        }
        match std::fs::read_to_string(&path).ok().as_deref().and_then(parse) {
            Some(s) => {
                self.stamp = Some(stamp);
                self.state = Some(s);
                true
            }
            None => false, // (caught mid-write: try again next time)
        }
    }
}

/// Hand ReaSync in REAPER a command, the way its own windows do (it picks up ui_cmd/*.json each tick).
pub fn send(base: &Path, cmd: Value) -> std::io::Result<()> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static N: AtomicU64 = AtomicU64::new(0);
    let dir = base.join("ui_cmd");
    std::fs::create_dir_all(&dir)?;
    let ms = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0);
    let name = format!("launcher-{ms:012}-{:04}.json", N.fetch_add(1, Ordering::Relaxed) % 10000);
    let tmp = dir.join(format!("{name}.part")); // (not *.json until it's whole)
    std::fs::write(&tmp, cmd.to_string())?;
    std::fs::rename(&tmp, dir.join(name))
}

pub fn chat(base: &Path, text: &str) -> std::io::Result<()> {
    let t: String = text.trim().chars().take(500).collect();
    send(base, json!({"cmd": "chat", "text": t}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_what_reasync_writes() {
        // as ReaSync.lua's JSON writes it: empty lists can come out as {}
        let s = parse(r##"{"live":true,"project":"Kokomo","others":1,"unread":2,"zoom":1,
            "progress":[{"text":"✓ Everything in sync","col":[0.45,0.9,0.55]},{"text":"up: a.wav 50%","col":[0.75,0.85,1],"frac":0.5}],
            "recording":{},"feed":["Bob: Move items  - 5s"],
            "people":[{"name":"Bob","color":"#e65046","rec":false,"line":"Bob   stopped at 1.1.00","sync":"✓ in sync","sync_col":[0.45,0.9,0.55]}],
            "chat":[{"who":"Bob","text":"hi","t":1800000000,"color":"#e65046"}],"tracks":{}}"##)
        .unwrap();
        assert!(s.live);
        assert_eq!(s.progress.len(), 2);
        assert_eq!(s.progress[1].frac, Some(0.5));
        assert!(s.recording.is_empty());
        assert_eq!(s.people[0].name, "Bob");
        assert_eq!(s.chat[0].text, "hi");
        assert_eq!(s.unread, 2);
    }

    #[test]
    fn commands_land_whole() {
        let dir = std::env::temp_dir().join(format!("reasync-cmd-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        chat(&dir, &"x".repeat(900)).unwrap();
        send(&dir, json!({"cmd": "chat_read"})).unwrap();
        let mut names: Vec<_> = std::fs::read_dir(dir.join("ui_cmd")).unwrap().map(|e| e.unwrap().file_name().into_string().unwrap()).collect();
        names.sort();
        assert_eq!(names.len(), 2);
        assert!(names.iter().all(|n| n.starts_with("launcher-") && n.ends_with(".json")));
        let first: Value = serde_json::from_str(&std::fs::read_to_string(dir.join("ui_cmd").join(&names[0])).unwrap()).unwrap();
        assert_eq!(first["cmd"], "chat");
        assert_eq!(first["text"].as_str().unwrap().len(), 500);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
