//! The hidden Python helper (`reasync_launcher.py --serve`): everything that talks to the server,
//! updates or installs lives there, shared with the bridge. One JSON request per line on its stdin,
//! one answer per line on its stdout (plus progress events while a long job runs).

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, Sender};

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub enum Msg {
    Reply { id: u64, ok: bool, result: Value, error: String },
    Progress { id: u64, text: String },
    Dead,
}

pub struct Helper {
    child: Child,
    stdin: ChildStdin,
    next_id: u64,
    pub rx: Receiver<Msg>,
}

/// How to run Python: the program, plus arguments that come before the script (`py -3`).
#[derive(Clone, Debug)]
pub struct Python {
    pub program: PathBuf,
    pub pre_args: Vec<String>,
}

pub fn no_window(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let _ = cmd;
}

/// Python, in this order: `--python` from the command line (the old launcher passes its own), the one
/// the installer recorded in install.json, then whatever is on PATH.
pub fn find_python(arg: Option<String>, here: &Path) -> Vec<Python> {
    let mut out = Vec::new();
    if let Some(p) = arg {
        out.push(Python { program: PathBuf::from(p), pre_args: vec![] });
    }
    if let Ok(text) = std::fs::read_to_string(here.join("install.json")) {
        if let Ok(v) = serde_json::from_str::<Value>(text.trim_start_matches('\u{feff}')) {
            for key in ["python", "pythonw"] {
                if let Some(p) = v.get(key).and_then(Value::as_str) {
                    let mut p = PathBuf::from(p);
                    if key == "pythonw" {
                        // the helper talks through pipes: python.exe (with no window) is the dependable one
                        let alt = p.with_file_name("python.exe");
                        if alt.exists() {
                            p = alt;
                        }
                    }
                    if p.exists() {
                        out.push(Python { program: p, pre_args: vec![] });
                    }
                }
            }
        }
    }
    out.push(Python { program: PathBuf::from("python"), pre_args: vec![] });
    out.push(Python { program: PathBuf::from("py"), pre_args: vec!["-3".into()] });
    out
}

impl Helper {
    pub fn start(pythons: &[Python], here: &Path, wake: impl Fn() + Send + 'static) -> Result<(Helper, Python), String> {
        let script = here.join("reasync_launcher.py");
        if !script.exists() {
            return Err(format!("{} is missing - reinstall ReaSync", script.display()));
        }
        let mut last_err = String::from("no Python found");
        for py in pythons {
            let mut cmd = Command::new(&py.program);
            cmd.args(&py.pre_args)
                .arg(&script)
                .arg("--serve")
                .current_dir(here)
                .env("PYTHONIOENCODING", "utf-8")
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null());
            no_window(&mut cmd);
            match cmd.spawn() {
                Ok(mut child) => {
                    let stdin = child.stdin.take().expect("piped stdin");
                    let stdout = child.stdout.take().expect("piped stdout");
                    let (tx, rx) = channel();
                    spawn_reader(stdout, tx, wake);
                    return Ok((Helper { child, stdin, next_id: 0, rx }, py.clone()));
                }
                Err(e) => last_err = format!("{}: {e}", py.program.display()),
            }
        }
        Err(last_err)
    }

    /// Send a request; the answer arrives later on `rx` with the returned id.
    pub fn call(&mut self, cmd: &str, args: Value) -> u64 {
        self.next_id += 1;
        let line = json!({"id": self.next_id, "cmd": cmd, "args": args}).to_string() + "\n";
        let _ = self.stdin.write_all(line.as_bytes()).and_then(|_| self.stdin.flush());
        self.next_id
    }
}

impl Drop for Helper {
    fn drop(&mut self) {
        let _ = self.child.kill();
    }
}

fn spawn_reader(stdout: std::process::ChildStdout, tx: Sender<Msg>, wake: impl Fn() + Send + 'static) {
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines() {
            let Ok(line) = line else { break };
            let Ok(v) = serde_json::from_str::<Value>(&line) else { continue };
            let id = v.get("id").and_then(Value::as_u64).unwrap_or(0);
            let msg = if v.get("event").is_some() {
                Msg::Progress { id, text: v.get("text").and_then(Value::as_str).unwrap_or("").to_string() }
            } else {
                Msg::Reply {
                    id,
                    ok: v.get("ok").and_then(Value::as_bool).unwrap_or(false),
                    result: v.get("result").cloned().unwrap_or(Value::Null),
                    error: v.get("error").and_then(Value::as_str).unwrap_or("").to_string(),
                }
            };
            if tx.send(msg).is_err() {
                return;
            }
            wake();
        }
        let _ = tx.send(Msg::Dead);
        wake();
    });
}
