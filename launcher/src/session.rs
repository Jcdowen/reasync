//! What the bridge is doing right now, from the status.json it rewrites every second or so.

use serde_json::Value;
use std::path::Path;

#[derive(Clone, Debug, PartialEq)]
pub enum Session {
    /// No bridge running (or it stopped writing a while ago).
    None,
    /// Started, not connected yet (or reconnecting).
    Connecting { project: String, error: Option<String> },
    Live { project: String, code: String, latency_ms: Option<f64> },
    /// ReaSync was stopped in REAPER (project closed, script ended): out of the session until it starts again.
    Left { project: String },
}

impl Session {
    pub fn code(&self) -> Option<&str> {
        match self {
            Session::Live { code, .. } => Some(code),
            _ => None,
        }
    }
}

pub const FRESH_SECS: f64 = 4.0;

pub fn parse(v: &Value, now: f64) -> Session {
    let t = v.get("t").and_then(Value::as_f64).unwrap_or(0.0);
    if now - t > FRESH_SECS {
        return Session::None;
    }
    let s = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("").to_string();
    let project = {
        let n = s("project_name");
        if n.is_empty() { s("project_code") } else { n }
    };
    if v.get("left").and_then(Value::as_bool).unwrap_or(false) {
        return Session::Left { project };
    }
    if v.get("connected").and_then(Value::as_bool).unwrap_or(false) {
        return Session::Live { project, code: s("project_code"), latency_ms: v.get("latency_ms").and_then(Value::as_f64) };
    }
    let error = Some(s("error")).filter(|e| !e.is_empty());
    Session::Connecting { project, error }
}

pub fn read(base: &Path, now: f64) -> Session {
    match std::fs::read_to_string(base.join("status.json")) {
        Ok(text) => serde_json::from_str::<Value>(&text).map(|v| parse(&v, now)).unwrap_or(Session::None),
        Err(_) => Session::None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn states() {
        let now = 1000.0;
        assert_eq!(parse(&json!({"t": 990.0, "connected": true}), now), Session::None);
        assert_eq!(
            parse(&json!({"t": 999.0, "connected": true, "project_name": "Song", "project_code": "AAAA-BBBB-CCCCC",
                          "latency_ms": 12.5}), now),
            Session::Live { project: "Song".into(), code: "AAAA-BBBB-CCCCC".into(), latency_ms: Some(12.5) }
        );
        assert_eq!(parse(&json!({"t": 999.0, "connected": false, "left": true, "project_name": "Song"}), now),
                   Session::Left { project: "Song".into() });
        assert_eq!(parse(&json!({"t": 999.0, "connected": false, "project_name": "Song", "error": "nope"}), now),
                   Session::Connecting { project: "Song".into(), error: Some("nope".into()) });
    }
}
