//! ReaSync.exe: the launcher window. Projects, Log and Settings tabs. The work (server, updates,
//! install) is done by the Python helper (`reasync_launcher.py --serve`), shared with the bridge.
#![cfg_attr(not(test), windows_subsystem = "windows")]

mod chat;
mod helper;
mod link;
mod logs;
mod session;

use eframe::egui::{self, Color32, RichText};
use helper::{Helper, Msg, Python};
use serde::Deserialize;
use serde_json::{json, Value};
use session::Session;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const ACCENT: Color32 = Color32::from_rgb(242, 95, 92);
const LIVE: Color32 = Color32::from_rgb(90, 190, 110);
const MUTED: Color32 = Color32::from_rgb(150, 155, 165);
const WARN: Color32 = Color32::from_rgb(240, 170, 50);
const OK: Color32 = LIVE;
const ERR: Color32 = Color32::from_rgb(235, 90, 80);
const LOGO_PNG: &[u8] = include_bytes!("../../ReaSync/reasync_logo.png");

#[derive(Deserialize, Clone, Default)]
struct Project {
    name: String,
    code: String,
    #[serde(default)]
    last: f64,
    /// the server code of the server it's on
    #[serde(default)]
    server: String,
}

#[derive(Deserialize, Clone, Default, PartialEq)]
#[serde(default)]
struct Server {
    code: String,
    name: String,
    address: String,
    display: String,
}

#[derive(Deserialize, Clone, Default)]
#[serde(default)]
struct State {
    version: String,
    base: String,
    logs: String,
    here: String,
    username: String,
    projects: Vec<Project>,
    servers: Vec<Server>,
    reaper: String,
    server_set: bool,
    discord_presence: bool,
    discord_show_project: bool,
    discord_user: String,
    color: String,
    offer_install: bool,
    /// the Program Files copy's version, when it's older than this one ("" otherwise)
    stale_install: String,
    transfers_paused: bool,
    upload_limit_kbps: u64,
}

#[derive(Deserialize, Clone, Default)]
#[serde(default)]
struct ServerPresence {
    online: Option<u64>,
    error: String,
}

#[derive(Deserialize, Clone, Default)]
struct ProjPresence {
    online: u64,
    total: u64,
    #[serde(default)]
    names: Vec<String>,
    /// the audio the project uses, on the server
    #[serde(default)]
    bytes: Option<u64>,
    #[serde(default)]
    full_res: bool,
    /// (servers 1.4.1+) exact, file by file: what opening it downloads now, and for full-res
    #[serde(default)]
    todo: Option<u64>,
    #[serde(default)]
    full_todo: Option<u64>,
    #[serde(default)]
    proxied: bool,
    /// (servers 1.4.3+) you made it, so you may delete it from the server
    #[serde(default)]
    mine: bool,
}

/// One plugin a song uses
#[derive(Deserialize, Clone, Default)]
#[serde(default)]
struct SongPlugin {
    n: String,
    /// ReaSync keeps it the same for everyone
    synced: bool,
    /// otherwise: whose copy has it
    who: Vec<String>,
}

fn size_text(b: u64) -> String {
    let b = b as f64;
    if b >= 1e9 { format!("{:.1} GB", b / 1e9) } else if b >= 1e6 { format!("{:.0} MB", b / 1e6) } else { format!("{:.0} KB", (b / 1e3).max(1.0)) }
}

#[derive(Clone, Copy, PartialEq)]
enum Tab {
    Projects,
    Chat,
    Log,
    Settings,
}

/// What a request was for, so its answer can be handled.
enum Pending {
    State,
    Save,
    SetServer,
    AddServer,
    EditServer,
    Join,
    NewProject,
    Plan { title: String, rpp: String, server: String, discord: bool },
    Presence,
    CheckUpdate { manual: bool },
    Update,
    Open { name: String },
    Invite { name: String },
    Remove,
    Link,
    Install,
    SetColor,
    TestServer { code: String },
    RestorePoints { code: String },
    Restore { name: String },
    /// a backup before deleting: then the delete itself
    Backup { code: String, name: String, confirm: String },
    Delete { name: String },
    /// a reasync:// link was clicked
    OpenLink,
    /// joined from a link: then open it
    JoinOpen,
}

#[derive(Deserialize, Clone)]
struct RestorePoint {
    name: String,
    t: f64,
    #[serde(default)]
    tracks: u64,
    #[serde(default)]
    items: u64,
    #[serde(default)]
    names: Vec<String>,
}

fn ago(t: f64) -> String {
    let s = (now_secs() - t).max(0.0) as u64;
    if s < 90 { "just now".into() } else if s < 5400 { format!("{} minutes ago", s / 60) }
    else if s < 36 * 3600 { format!("{} hour{} ago", (s + 1800) / 3600, if (s + 1800) / 3600 == 1 { "" } else { "s" }) }
    else { format!("{} days ago", s / 86400) }
}

/// one line of a connection test: passed (Some(true)), failed (Some(false)) or a warning (None)
#[derive(Deserialize, Clone)]
struct TestStep {
    ok: Option<bool>,
    text: String,
    #[serde(default)]
    hint: String,
}

enum Dialog {
    Join { text: String },
    New { title: String, rpp: String, server: String, discord: bool },
    ConfirmImport { title: String, rpp: String, files: u64, bytes: u64, server: String, discord: bool },
    Link { code: String, server: String },
    RemoveServer { code: String, name: String, projects: usize },
    /// Push (true) or Pull (false) the whole project
    Sync { push: bool },
    Remove { code: String, name: String },
    /// delete a project you made from the server (typed title; a backup first if `backup`)
    Delete { code: String, name: String, confirm: String, backup: bool },
    /// a project's restore points: None while they load; `pick` is the one being confirmed
    Restore { code: String, name: String, points: Option<Vec<RestorePoint>>, error: String, pick: Option<usize> },
    Install,
    Update { version: String, missing: Vec<String> },
    Message { title: String, text: String },
    /// a reasync:// link to a project that isn't in the list yet: join it?
    JoinLink { name: String, text: String },
}

struct Note {
    text: String,
    error: bool,
    at: Instant,
}

struct Settings {
    reaper: String,
    /// per server code: (name, address) as being edited
    servers: HashMap<String, (String, String)>,
    add_code: String,
    /// per server code: the last connection test (None while it runs)
    tests: HashMap<String, Option<Vec<TestStep>>>,
}

struct App {
    here: PathBuf,
    args: Args,
    helper: Option<Helper>,
    python: Option<Python>,
    fatal: Option<String>,
    pending: HashMap<u64, Pending>,
    st: Option<State>,
    name: String,
    color: [u8; 3],
    color_dirty: Option<Instant>,
    form: Settings,
    server_entry: String,
    presence: Option<(u64, HashMap<String, ProjPresence>)>,
    /// project code -> the plugins it uses
    plugins: HashMap<String, Vec<SongPlugin>>,
    server_presence: HashMap<String, ServerPresence>,
    server_offline: bool,
    presence_busy: bool,
    next_presence: Instant,
    next_update_check: Instant,
    update: Option<(String, Vec<String>)>,
    session: Session,
    next_session: Instant,
    tab: Tab,
    tail: logs::Tail,
    next_tail: Instant,
    follow: bool,
    dialog: Option<Dialog>,
    busy: Option<(u64, String)>,
    note: Option<Note>,
    logo: Option<egui::TextureHandle>,
    install_offered: bool,
    chat: chat::Watch,
    chat_input: String,
    reasync_on: bool,
    /// whether ReaSync was running in REAPER at the last look (None: not looked yet)
    chat_seen: Option<bool>,
    next_chat: Instant,
    read_sent: Instant,
    last_unread: u64,
    /// held while this window is open (a second ReaSync.exe hands its link over instead)
    _lock: Option<std::fs::File>,
    /// a reasync:// link waiting to be opened
    link: Option<String>,
    next_link: Instant,
}

struct Args {
    python: Option<String>,
    install: bool,
    tab: Tab,
}

fn parse_args() -> Args {
    let mut a = Args { python: None, install: false, tab: Tab::Projects };
    let mut it = std::env::args().skip(1);
    while let Some(x) = it.next() {
        match x.as_str() {
            "--python" => a.python = it.next(),
            "--reaper" => {
                it.next();
            }
            "--install" => a.install = true,
            "--tab" => {
                a.tab = match it.next().as_deref() {
                    Some("log") => Tab::Log,
                    Some("chat") => Tab::Chat,
                    Some("settings") => Tab::Settings,
                    _ => Tab::Projects,
                }
            }
            _ => {}
        }
    }
    a
}

fn now_secs() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn hex_to_rgb(h: &str) -> [u8; 3] {
    let h = h.trim_start_matches('#');
    let p = |i: usize| u8::from_str_radix(h.get(i..i + 2).unwrap_or("80"), 16).unwrap_or(128);
    [p(0), p(2), p(4)]
}

fn when(t: f64) -> String {
    if t <= 0.0 {
        return "never opened".into();
    }
    use chrono::{Local, TimeZone};
    match Local.timestamp_opt(t as i64, 0) {
        chrono::LocalResult::Single(d) => d.format("%d %b %Y %H:%M").to_string(),
        _ => String::new(),
    }
}

/// "today 08:26", "yesterday 21:10", "13 Dec" (or "14 Dec 2025" in another year)
/// "Plugins used in song (5)": hover over it for the list
fn plugins_used(ui: &mut egui::Ui, l: &[SongPlugin]) {
    let text = RichText::new(format!("Plugins used in song ({})", l.len())).small().underline().color(Color32::from_gray(185));
    ui.add(egui::Label::new(text).sense(egui::Sense::hover())).on_hover_ui(|ui| {
        ui.set_max_width(380.0);
        const MOST: usize = 25;   // (each part: a tooltip can't scroll)
        for (synced, title, color) in [(true, "Synced for everyone", LIVE),
                                       (false, "Not synced (you need the plugin yourself to hear it)", WARN)] {
            let part: Vec<_> = l.iter().filter(|x| x.synced == synced).collect();
            if part.is_empty() {
                continue;
            }
            ui.label(RichText::new(title).small().strong().color(color));
            for x in part.iter().take(MOST) {
                ui.horizontal(|ui| {
                    ui.label(&x.n);
                    if !x.who.is_empty() {
                        ui.label(RichText::new(x.who.join(", ")).small().color(MUTED));
                    }
                });
            }
            if part.len() > MOST {
                ui.label(RichText::new(format!("and {} more", part.len() - MOST)).small().color(MUTED));
            }
        }
    });
}

fn short_when(t: f64) -> String {
    if t <= 0.0 {
        return "never opened".into();
    }
    use chrono::{Datelike, Local, TimeZone};
    let (Some(d), now) = (Local.timestamp_opt(t as i64, 0).single(), Local::now()) else { return String::new() };
    let days = now.date_naive().signed_duration_since(d.date_naive()).num_days();
    match days {
        0 => format!("today {}", d.format("%H:%M")),
        1 => format!("yesterday {}", d.format("%H:%M")),
        _ if d.year() == now.year() => d.format("%-d %b").to_string(),
        _ => d.format("%-d %b %Y").to_string(),
    }
}

/// A coloured dot (the built-in font has no \u{25cf}).
fn dot(ui: &mut egui::Ui, color: Color32) {
    let (r, _) = ui.allocate_exact_size(egui::vec2(10.0, 10.0), egui::Sense::hover());
    ui.painter().circle_filled(r.center(), 4.5, color);
}

fn time_of(t: f64) -> String {
    use chrono::{Local, TimeZone};
    match Local.timestamp_opt(t as i64, 0) {
        chrono::LocalResult::Single(d) => d.format("%H:%M").to_string(),
        _ => String::new(),
    }
}

fn open_path(p: &str) {
    let mut cmd = std::process::Command::new("explorer");
    cmd.arg(p);
    let _ = cmd.spawn();
}

impl App {
    fn new(cc: &eframe::CreationContext, lock: Option<std::fs::File>, first_link: Option<String>) -> App {
        let here = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(Path::to_path_buf))
            .unwrap_or_else(|| PathBuf::from("."));
        let _ = std::fs::remove_file(here.join("ReaSync.exe.old")); // (left behind by an update)
        let args = parse_args();
        let mut style = (*cc.egui_ctx.style()).clone();
        style.spacing.item_spacing = egui::vec2(8.0, 6.0);
        style.spacing.button_padding = egui::vec2(10.0, 5.0);
        for (t, size) in [
            (egui::TextStyle::Body, 14.5),
            (egui::TextStyle::Button, 14.5),
            (egui::TextStyle::Heading, 20.0),
            (egui::TextStyle::Monospace, 13.0),
            (egui::TextStyle::Small, 12.0),
        ] {
            if let Some(f) = style.text_styles.get_mut(&t) {
                f.size = size;
            }
        }
        style.visuals.selection.bg_fill = ACCENT.gamma_multiply(0.45);
        style.visuals.selection.stroke = egui::Stroke::new(1.0, Color32::WHITE);
        cc.egui_ctx.set_style(style);
        // symbols ReaSync writes (\u{2713} \u{25cf} \u{2191} \u{25a0} ...): Windows' own symbol font fills in
        // what egui's font doesn't have
        let mut fonts = egui::FontDefinitions::default();
        let windir = std::env::var("WINDIR").unwrap_or_else(|_| "C:\\Windows".into());
        for (key, file) in [("segoe_symbol", "seguisym.ttf"), ("segoe_ui", "segoeui.ttf")] {
            if let Ok(bytes) = std::fs::read(Path::new(&windir).join("Fonts").join(file)) {
                fonts.font_data.insert(key.to_owned(), egui::FontData::from_owned(bytes).into());
                for fam in [egui::FontFamily::Proportional, egui::FontFamily::Monospace] {
                    fonts.families.entry(fam).or_default().push(key.to_owned());
                }
            }
        }
        cc.egui_ctx.set_fonts(fonts);
        let logo = image::load_from_memory(LOGO_PNG).ok().map(|img| {
            let img = img.to_rgba8();
            let ci = egui::ColorImage::from_rgba_unmultiplied([img.width() as usize, img.height() as usize], img.as_raw());
            cc.egui_ctx.load_texture("logo", ci, egui::TextureOptions::LINEAR)
        });
        let ctx = cc.egui_ctx.clone();
        let pythons = helper::find_python(args.python.clone(), &here);
        let (helper, python, fatal) = match Helper::start(&pythons, &here, move || ctx.request_repaint()) {
            Ok((h, p)) => (Some(h), Some(p), None),
            Err(e) => (None, None, Some(e)),
        };
        let now = Instant::now();
        let tab = args.tab;
        let mut app = App {
            here,
            args,
            helper,
            python,
            fatal,
            pending: HashMap::new(),
            st: None,
            name: String::new(),
            color: [128, 128, 128],
            color_dirty: None,
            form: Settings { reaper: String::new(), servers: HashMap::new(), add_code: String::new(), tests: HashMap::new() },
            server_entry: String::new(),
            presence: None,
            plugins: HashMap::new(),
            server_presence: HashMap::new(),
            server_offline: false,
            presence_busy: false,
            next_presence: now + Duration::from_millis(300),
            next_update_check: now + Duration::from_secs(1),
            update: None,
            session: Session::None,
            next_session: now,
            tab,
            tail: logs::Tail::new(logs::Source::Bridge),
            next_tail: now,
            follow: true,
            dialog: None,
            busy: None,
            note: None,
            logo,
            install_offered: false,
            chat: chat::Watch::default(),
            chat_input: String::new(),
            reasync_on: false,
            chat_seen: None,
            next_chat: now,
            read_sent: now,
            last_unread: 0,
            _lock: lock,
            link: first_link,
            next_link: now,
        };
        app.call("state", json!({}), Pending::State);
        app
    }

    fn call(&mut self, cmd: &str, args: Value, what: Pending) -> Option<u64> {
        let h = self.helper.as_mut()?;
        let id = h.call(cmd, args);
        self.pending.insert(id, what);
        Some(id)
    }

    /// A long job: the window shows its progress and stays responsive.
    fn call_busy(&mut self, cmd: &str, args: Value, what: Pending, text: &str) {
        if let Some(id) = self.call(cmd, args, what) {
            self.busy = Some((id, text.to_string()));
        }
    }

    fn say(&mut self, text: impl Into<String>) {
        self.note = Some(Note { text: text.into(), error: false, at: Instant::now() });
    }

    fn fail(&mut self, title: &str, text: impl Into<String>) {
        self.dialog = Some(Dialog::Message { title: title.into(), text: text.into() });
    }

    fn set_state(&mut self, st: State) {
        self.name = st.username.clone();
        self.color = hex_to_rgb(&st.color);
        self.form = Settings {
            reaper: st.reaper.clone(),
            servers: st.servers.iter().map(|x| (x.code.clone(), (x.name.clone(), x.address.clone()))).collect(),
            add_code: std::mem::take(&mut self.form.add_code),
            tests: std::mem::take(&mut self.form.tests),
        };
        // (for screenshots of the docs: REASYNC_SHOW=restore opens the first project's restore points,
        // =test runs Test connection on the first server, =new and =delete open those dialogs)
        if !self.install_offered {
            match std::env::var("REASYNC_SHOW").as_deref() {
                Ok("restore") => if let Some(p) = st.projects.first() {
                    self.install_offered = true;
                    self.dialog = Some(Dialog::Restore { code: p.code.clone(), name: p.name.clone(), points: None, error: String::new(), pick: None });
                    self.call("restore_points", json!({"code": p.code}), Pending::RestorePoints { code: p.code.clone() });
                },
                Ok("new") => if let Some(x) = st.servers.first() {
                    self.install_offered = true;
                    self.dialog = Some(Dialog::New { title: "Summer EP".into(), rpp: String::new(), server: x.code.clone(), discord: false });
                },
                Ok("delete") => if let Some(p) = st.projects.first() {
                    self.install_offered = true;
                    self.dialog = Some(Dialog::Delete { code: p.code.clone(), name: p.name.clone(), confirm: p.name.clone(), backup: true });
                },
                Ok("test") => if let Some(x) = st.servers.first() {
                    self.install_offered = true;
                    self.form.tests.insert(x.code.clone(), None);
                    self.call("test_server", json!({"server": x.code}), Pending::TestServer { code: x.code.clone() });
                },
                _ => {}
            }
        }
        if st.offer_install && !self.install_offered && self.dialog.is_none() {
            self.install_offered = true;
            self.dialog = Some(Dialog::Install);
        } else if self.args.install && !self.install_offered {
            self.install_offered = true;
            self.dialog = Some(Dialog::Install);
        }
        self.st = Some(st);
    }

    fn base(&self) -> Option<PathBuf> {
        self.st.as_ref().map(|s| PathBuf::from(&s.base))
    }

    fn open_from_link(&mut self, code: String, name: String) {
        self.tab = Tab::Projects;
        if self.name.trim().is_empty() {
            self.fail("ReaSync", format!("Pick your name first (top of the window) - it's what others see. Then press Open on \u{201c}{name}\u{201d}."));
        } else {
            self.call_busy("open", json!({"code": code}), Pending::Open { name }, "Starting...");
        }
    }

    /// Links handed over by another ReaSync.exe, and the one waiting to be opened.
    fn links(&mut self, ctx: &egui::Context) {
        let now = Instant::now();
        if now >= self.next_link {
            self.next_link = now + Duration::from_millis(400);
            if let Some(l) = link::take_handed(&link::base_dir()) {
                ctx.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
                ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
                if !l.is_empty() {
                    self.link = Some(l);
                }
            }
        }
        if self.link.is_some() && self.st.is_some() && self.busy.is_none() && self.helper.is_some() {
            let url = self.link.take().unwrap_or_default();
            self.call("open_link", json!({"url": url}), Pending::OpenLink);
        }
    }

    fn relaunch(&self, exe: &Path) {
        let mut cmd = std::process::Command::new(exe);
        if let Some(py) = &self.python {
            if py.pre_args.is_empty() {
                cmd.arg("--python").arg(&py.program);
            }
        }
        let _ = cmd.spawn();
    }

    // ------------------------------------------------------------------ answers from the helper
    fn pump(&mut self, ctx: &egui::Context) {
        let mut msgs = Vec::new();
        if let Some(h) = &self.helper {
            while let Ok(m) = h.rx.try_recv() {
                msgs.push(m);
            }
        }
        for m in msgs {
            match m {
                Msg::Progress { id, text } => {
                    if let Some((bid, t)) = &mut self.busy {
                        if *bid == id {
                            *t = text;
                        }
                    }
                }
                Msg::Dead => {
                    self.helper = None;
                    self.fatal = Some("ReaSync's helper (Python) stopped. Close this window and open ReaSync again.".into());
                }
                Msg::Reply { id, ok, result, error } => {
                    if matches!(&self.busy, Some((bid, _)) if *bid == id) {
                        self.busy = None;
                    }
                    if let Some(what) = self.pending.remove(&id) {
                        self.answer(ctx, what, ok, result, error);
                    }
                }
            }
        }
    }

    fn answer(&mut self, ctx: &egui::Context, what: Pending, ok: bool, result: Value, error: String) {
        match what {
            Pending::TestServer { code } => {
                let steps = if ok {
                    serde_json::from_value::<Vec<TestStep>>(result).unwrap_or_default()
                } else {
                    vec![TestStep { ok: Some(false), text: error, hint: String::new() }]
                };
                self.form.tests.insert(code, Some(steps));
            }
            Pending::AddServer => {
                if ok {
                    self.form.add_code.clear();
                    self.say("Server added - new projects and invites can use it now");
                    self.call("state", json!({}), Pending::State);
                } else {
                    self.fail("Add a server", error);
                }
            }
            Pending::State | Pending::Save | Pending::SetServer | Pending::EditServer => {
                if ok {
                    if let Ok(st) = serde_json::from_value::<State>(result) {
                        let was_set = self.st.as_ref().map(|s| s.server_set).unwrap_or(false);
                        self.set_state(st);
                        if matches!(what, Pending::SetServer) {
                            self.say("Server set");
                            self.server_entry.clear();
                            if !was_set {
                                self.next_update_check = Instant::now();
                            }
                        } else if matches!(what, Pending::Save) {
                            self.say("Saved");
                        }
                        self.next_presence = Instant::now();
                    }
                } else {
                    self.fail("ReaSync", error);
                }
            }
            Pending::SetColor => {}
            Pending::Join => {
                if ok {
                    if result.get("server_only").is_some() {
                        self.say("Server set - now paste a project code to join a project");
                    } else {
                        let name = result.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                        self.say(format!("Added \u{201c}{name}\u{201d} - press Open to start working on it"));
                    }
                    self.dialog = None;
                    self.call("state", json!({}), Pending::State);
                } else {
                    self.fail("Couldn't join", error);
                }
            }
            Pending::Plan { title, rpp, server, discord } => {
                if ok {
                    let files = result.get("files").and_then(Value::as_u64).unwrap_or(0);
                    let bytes = result.get("bytes").and_then(Value::as_u64).unwrap_or(0);
                    self.dialog = Some(Dialog::ConfirmImport { title, rpp, files, bytes, server, discord });
                } else {
                    self.fail("Couldn't read that project", error);
                }
            }
            Pending::NewProject => {
                if ok {
                    if result.get("is_code").is_some() {
                        self.say("That was a project code, so you've joined that project instead");
                    } else {
                        let name = result.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                        if let Some(inv) = result.get("invite").and_then(Value::as_str) {
                            ctx.copy_text(inv.to_string());
                        }
                        self.say(format!("Created \u{201c}{name}\u{201d} - the invite is copied: paste it to the people you want in it"));
                    }
                    self.dialog = None;
                    self.call("state", json!({}), Pending::State);
                } else {
                    self.fail("Couldn't create the project", error);
                }
            }
            Pending::Presence => {
                self.presence_busy = false;
                if ok {
                    let n = result.get("online").and_then(Value::as_u64).unwrap_or(0);
                    let projects = result
                        .get("projects")
                        .cloned()
                        .and_then(|v| serde_json::from_value::<HashMap<String, ProjPresence>>(v).ok())
                        .unwrap_or_default();
                    self.presence = Some((n, projects));
                    self.plugins = result
                        .get("plugins")
                        .cloned()
                        .and_then(|v| serde_json::from_value(v).ok())
                        .unwrap_or_default();
                    self.server_presence = result
                        .get("servers")
                        .cloned()
                        .and_then(|v| serde_json::from_value::<HashMap<String, ServerPresence>>(v).ok())
                        .unwrap_or_default();
                    self.server_offline = !self.server_presence.is_empty()
                        && self.server_presence.values().all(|x| x.online.is_none());
                } else {
                    self.presence = None;
                    self.server_offline = error.contains("timed out") || error.contains("refused") || error.contains("10061");
                }
            }
            Pending::CheckUpdate { manual } => {
                if ok && !result.is_null() {
                    let version = result.get("version").and_then(Value::as_str).unwrap_or("").to_string();
                    let missing = result
                        .get("missing")
                        .and_then(Value::as_array)
                        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                        .unwrap_or_default();
                    self.update = Some((version, missing));
                } else {
                    self.update = None;
                    if manual {
                        let v = self.st.as_ref().map(|s| s.version.clone()).unwrap_or_default();
                        if ok {
                            self.say(format!("ReaSync {v} is up to date"));
                        } else {
                            self.fail("Updates", format!("Couldn't check for updates: {error}"));
                        }
                    }
                }
            }
            Pending::Update => {
                if ok {
                    // the new ReaSync.exe is in place: start it, close this one
                    self.relaunch(&self.here.join("ReaSync.exe"));
                    ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                } else {
                    self.fail("Update ReaSync", format!("The update didn't install:\n{error}"));
                }
            }
            Pending::OpenLink => {
                if !ok {
                    self.fail("Open project", format!("Couldn't open that link:\n{error}"));
                } else if result.get("known").and_then(Value::as_bool).unwrap_or(false) {
                    let code = result.get("code").and_then(Value::as_str).unwrap_or("").to_string();
                    let name = result.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                    self.open_from_link(code, name);
                } else {
                    let name = result.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                    let text = result.get("text").and_then(Value::as_str).unwrap_or("").to_string();
                    self.dialog = Some(Dialog::JoinLink { name, text });
                }
            }
            Pending::JoinOpen => {
                if ok && result.get("code").is_some() {
                    let code = result.get("code").and_then(Value::as_str).unwrap_or("").to_string();
                    let name = result.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                    self.dialog = None;
                    self.call("state", json!({}), Pending::State);
                    self.open_from_link(code, name);
                } else if ok {
                    self.fail("Couldn't join", "That link has no project in it.");
                } else {
                    self.fail("Couldn't join", error);
                }
            }
            Pending::Open { name } => {
                if ok {
                    self.say(result.as_str().unwrap_or("Starting...").to_string());
                    self.next_session = Instant::now();
                    self.next_presence = Instant::now() + Duration::from_secs(3);
                    self.call("state", json!({}), Pending::State);
                } else {
                    self.fail("Couldn't open", format!("Couldn't open \u{201c}{name}\u{201d}:\n{error}"));
                }
            }
            Pending::Invite { name } => {
                if ok {
                    ctx.copy_text(result.as_str().unwrap_or("").to_string());
                    self.say(format!("Invite for \u{201c}{name}\u{201d} copied - paste it to someone (it has both codes)"));
                }
            }
            Pending::Remove => {
                self.call("state", json!({}), Pending::State);
            }
            Pending::Backup { code, name, confirm } => {
                if ok {
                    self.call_busy("delete", json!({"code": code, "confirm": confirm}), Pending::Delete { name },
                                   "Backup saved - deleting...");
                } else {
                    self.fail("Couldn't save the backup, so nothing was deleted", error);
                }
            }
            Pending::Delete { name } => {
                if ok {
                    let folder = result.get("folder").and_then(Value::as_str).unwrap_or("").to_string();
                    self.dialog = None;
                    self.say(format!("Deleted \u{201c}{name}\u{201d} from the server. Your own copy is still in {folder}"));
                    self.call("state", json!({}), Pending::State);
                    self.call("presence", json!({}), Pending::Presence);
                } else {
                    self.fail("Couldn't delete the project", error);
                }
            }
            Pending::RestorePoints { code } => {
                if let Some(Dialog::Restore { code: c, points, error: e, .. }) = self.dialog.as_mut() {
                    if *c == code {
                        if ok {
                            *points = Some(result.get("points").cloned()
                                .and_then(|v| serde_json::from_value::<Vec<RestorePoint>>(v).ok()).unwrap_or_default());
                        } else {
                            *points = Some(vec![]);
                            *e = error;
                        }
                    }
                }
            }
            Pending::Restore { name } => {
                if ok {
                    self.say(format!("\u{201c}{name}\u{201d} is back to the restore point - for everyone in it"));
                } else {
                    self.fail("Restore", format!("Couldn't restore:\n{error}"));
                }
            }
            Pending::Link => {
                if ok {
                    self.dialog = None;
                    self.say(format!("Discord linked: you are @{}", result.as_str().unwrap_or("?")));
                    self.call("state", json!({}), Pending::State);
                } else {
                    self.fail("Link Discord", format!("Couldn't link:\n{error}"));
                }
            }
            Pending::Install => {
                if ok {
                    let exe = result.get("exe").and_then(Value::as_str).map(PathBuf::from);
                    match exe.filter(|p| p.exists()) {
                        Some(p) => self.relaunch(&p),
                        None => {}
                    }
                    ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                } else {
                    self.fail("Install ReaSync", format!("ReaSync wasn't installed:\n{error}"));
                }
            }
        }
    }

    // ------------------------------------------------------------------ things that happen on their own
    fn tick(&mut self) {
        let now = Instant::now();
        let server_set = self.st.as_ref().map(|s| s.server_set).unwrap_or(false);
        if now >= self.next_session {
            self.next_session = now + Duration::from_millis(400);
            if let Some(base) = self.base() {
                let s = session::read(&base, now_secs());
                if s != self.session {
                    // joined, left or stopped: the online counts change too, so ask now
                    self.session = s;
                    self.next_presence = now + Duration::from_millis(600);
                }
            }
        }
        if server_set && !self.presence_busy && now >= self.next_presence {
            self.next_presence = now + Duration::from_secs(10);
            if self.call("presence", json!({}), Pending::Presence).is_some() {
                self.presence_busy = true;
            }
        }
        if server_set && now >= self.next_update_check {
            self.next_update_check = now + Duration::from_secs(600);
            self.call("check_update", json!({}), Pending::CheckUpdate { manual: false });
        }
        if let Some(at) = self.color_dirty {
            if now.duration_since(at) > Duration::from_millis(400) {
                self.color_dirty = None;
                let [r, g, b] = self.color;
                self.call("set_color", json!({"hex": format!("#{r:02x}{g:02x}{b:02x}")}), Pending::SetColor);
                self.say("Colour saved - your tracks and items use it");
            }
        }
        if now >= self.next_chat {
            self.next_chat = now + Duration::from_millis(300);
            if let Some(base) = self.base() {
                self.chat.poll(&base);
                let on = chat::reasync_running(&base, now_secs());
                // a project opened in REAPER: show its chat and progress. Closed: that tab goes away.
                // (Also on the first look, if a project is already open - unless --tab asked for another tab.)
                let first = self.chat_seen.is_none();
                if on && (self.chat_seen == Some(false) || (first && self.args.tab == Tab::Projects)) {
                    self.tab = Tab::Chat;
                }
                if !on && self.tab == Tab::Chat {
                    self.tab = Tab::Projects;
                }
                self.chat_seen = Some(on);
                self.reasync_on = on;
            }
        }
        if now >= self.next_tail {
            self.next_tail = now + Duration::from_millis(500);
            if let Some(st) = &self.st {
                let day = chrono::Local::now().format("%Y-%m-%d").to_string();
                self.tail.poll(Path::new(&st.logs), &day);
            }
        }
    }

    // ------------------------------------------------------------------ the window
    fn header(&mut self, ui: &mut egui::Ui) {
        ui.add_space(6.0);
        ui.horizontal(|ui| {
            if let Some(t) = &self.logo {
                ui.add(egui::Image::from_texture(egui::load::SizedTexture::new(t.id(), egui::vec2(44.0, 44.0))));
            }
            ui.vertical(|ui| {
                ui.label(RichText::new("ReaSync").heading().strong());
                let v = self.st.as_ref().map(|s| s.version.clone()).unwrap_or_default();
                ui.label(RichText::new(format!("version {v}")).small().color(MUTED));
            });
            ui.add_space(18.0);
            ui.label("Your name");
            let r = ui.add(egui::TextEdit::singleline(&mut self.name).desired_width(170.0).hint_text("what others see"));
            if r.lost_focus() && self.st.as_ref().map(|s| s.username != self.name.trim()).unwrap_or(false) {
                let n = self.name.trim().to_string();
                self.call("save", json!({"username": n}), Pending::Save);
            }
            let before = self.color;
            egui::color_picker::color_edit_button_srgb(ui, &mut self.color)
                .on_hover_text("Your colour: your tracks and items get it");
            if self.color != before {
                self.color_dirty = Some(Instant::now());
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                match (&self.presence, self.server_offline) {
                    (Some((n, _)), _) => {
                        let c = if *n > 0 { LIVE } else { MUTED };
                        ui.label(RichText::new(format!("{n} online")).strong().color(c))
                            .on_hover_text("People connected to your server right now");
                        dot(ui, c);
                    }
                    (None, true) => {
                        ui.label(RichText::new("server offline").strong().color(WARN));
                        dot(ui, WARN);
                    }
                    _ => {}
                }
            });
        });
        ui.add_space(4.0);
        let stale = self.st.as_ref().map(|s| s.stale_install.clone()).unwrap_or_default();
        if !stale.is_empty() {
            egui::Frame::new()
                .fill(Color32::from_rgb(60, 52, 30))
                .corner_radius(6.0)
                .inner_margin(egui::Margin::symmetric(10, 6))
                .show(ui, |ui| {
                    ui.horizontal(|ui| {
                        ui.label(RichText::new(format!(
                            "Your Start menu and desktop open an older ReaSync ({stale}, in Program Files)")).color(WARN));
                        if ui.button("Update it").on_hover_text("Bring it up to this version (Windows asks for permission), then use it").clicked() {
                            self.call_busy("update_install", json!({}), Pending::Install,
                                           "Updating the installed ReaSync... Windows will ask for permission.");
                        }
                    });
                });
            ui.add_space(4.0);
        }
        if let Some((ver, missing)) = self.update.clone() {
            egui::Frame::new()
                .fill(Color32::from_rgb(60, 52, 30))
                .corner_radius(6.0)
                .inner_margin(egui::Margin::symmetric(10, 6))
                .show(ui, |ui| {
                    ui.horizontal(|ui| {
                        let cur = self.st.as_ref().map(|s| s.version.clone()).unwrap_or_default();
                        let text = if missing.is_empty() {
                            format!("ReaSync {ver} is available (you have {cur})")
                        } else {
                            format!("ReaSync {cur} is missing {} - get {} from GitHub", missing.join(", "),
                                    if missing.len() == 1 { "it" } else { "them" })
                        };
                        ui.label(RichText::new(text).color(WARN));
                        if ui.button(if missing.is_empty() { "Update now" } else { "Get it now" }).clicked() {
                            self.dialog = Some(Dialog::Update { version: ver.clone(), missing: missing.clone() });
                        }
                    });
                });
        }
    }

    fn session_banner(&mut self, ui: &mut egui::Ui) {
        let (text, color) = match &self.session {
            Session::None => return,
            Session::Live { project, latency_ms, .. } => {
                let ms = latency_ms.map(|m| format!("  \u{00b7}  {m:.0} ms to the server")).unwrap_or_default();
                (format!("LIVE in \u{201c}{project}\u{201d}{ms}"), LIVE)
            }
            Session::Connecting { project, error: Some(e) } => (format!("{project}: {e}"), WARN),
            Session::Connecting { project, error: None } => (format!("Connecting to the server for \u{201c}{project}\u{201d}..."), WARN),
            Session::Left { project } => (
                format!("ReaSync was stopped in REAPER, so you've left \u{201c}{project}\u{201d}. Open it again to carry on."),
                MUTED,
            ),
        };
        egui::Frame::new()
            .stroke(egui::Stroke::new(1.0, color))
            .corner_radius(6.0)
            .inner_margin(egui::Margin::symmetric(10, 6))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    dot(ui, color);
                    ui.label(RichText::new(text).color(color).strong());
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if ui.small_button("Show log").clicked() {
                            self.tab = Tab::Log;
                        }
                    });
                });
            });
        ui.add_space(6.0);
    }

    fn projects_tab(&mut self, ui: &mut egui::Ui) {
        let Some(st) = self.st.clone() else {
            ui.label("Loading...");
            return;
        };
        if !st.server_set {
            ui.add_space(20.0);
            egui::Frame::group(ui.style()).inner_margin(16.0).show(ui, |ui| {
                ui.label(RichText::new("Connect to your ReaSync server").heading());
                ui.label("Paste the server code you were given (it starts with SRV-). Everyone working together uses the same one.");
                ui.label(RichText::new("Whoever runs the server gets it with:  sudo reasync code").small().color(MUTED));
                ui.add_space(6.0);
                ui.horizontal(|ui| {
                    let r = ui.add(egui::TextEdit::singleline(&mut self.server_entry).desired_width(380.0).hint_text("SRV-..."));
                    let go = ui.add_enabled(!self.server_entry.trim().is_empty(), egui::Button::new("Connect")).clicked()
                        || (r.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter)));
                    if go && !self.server_entry.trim().is_empty() {
                        let code = self.server_entry.trim().to_string();
                        self.call_busy("set_server", json!({"code": code}), Pending::SetServer, "Checking the server code...");
                    }
                });
            });
            return;
        }
        self.session_banner(ui);
        let first_server = st.servers.first().map(|x| x.code.clone()).unwrap_or_default();
        ui.horizontal(|ui| {
            if ui.add(egui::Button::new(RichText::new("+  New project").strong()).fill(ACCENT.gamma_multiply(0.6))).clicked() {
                self.dialog = Some(Dialog::New { title: String::new(), rpp: String::new(), server: first_server.clone(), discord: true });
            }
            if ui.button("Join with a code").clicked() {
                self.dialog = Some(Dialog::Join { text: String::new() });
            }
        });
        ui.add_space(4.0);
        if st.projects.is_empty() {
            ui.add_space(30.0);
            ui.vertical_centered(|ui| {
                ui.label(RichText::new("No projects yet").heading().color(MUTED));
                ui.label("Got an invite? Press \u{201c}Join with a code\u{201d} and paste it. Starting something? \u{201c}New project\u{201d}.");
            });
            return;
        }
        let live = self.session.code().map(String::from);
        let busy = self.busy.is_some();
        egui::ScrollArea::vertical().auto_shrink([false; 2]).show(ui, |ui| {
            for srv in &st.servers {
                let mut projects: Vec<&Project> = st.projects.iter().filter(|p| p.server == srv.code).collect();
                projects.sort_by(|a, b| b.last.partial_cmp(&a.last).unwrap_or(std::cmp::Ordering::Equal));
                // the server's heading: its name, where it is, and who's on it
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    ui.label(RichText::new(&srv.name).strong().size(15.5));
                    ui.label(RichText::new(&srv.display).small().color(MUTED));
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        match self.server_presence.get(&srv.code) {
                            Some(ServerPresence { online: Some(n), .. }) => {
                                let c = if *n > 0 { LIVE } else { MUTED };
                                ui.label(RichText::new(format!("{n} online")).small().color(c));
                                dot(ui, c);
                            }
                            Some(x) => {
                                ui.label(RichText::new("can't reach it").small().color(WARN)).on_hover_text(&x.error);
                                dot(ui, WARN);
                            }
                            None => {}
                        }
                    });
                });
                if projects.is_empty() {
                    ui.label(RichText::new("No projects on this server yet.").small().color(MUTED));
                }
                for p in projects {
                    self.project_card(ui, p, live.as_deref(), busy);
                    ui.add_space(4.0);
                }
                ui.add_space(6.0);
            }
        });
    }

    fn project_card(&mut self, ui: &mut egui::Ui, p: &Project, live: Option<&str>, busy: bool) {
        let pres = self.presence.as_ref().and_then(|(_, m)| m.get(&p.code)).cloned();
        let is_live = live == Some(p.code.as_str());
        let stroke = if is_live { egui::Stroke::new(1.5, LIVE) } else { ui.visuals().widgets.noninteractive.bg_stroke };
        egui::Frame::group(ui.style()).stroke(stroke).inner_margin(egui::Margin::symmetric(12, 8)).show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.horizontal(|ui| {
                ui.vertical(|ui| {
                    ui.horizontal(|ui| {
                        ui.label(RichText::new(&p.name).strong().size(16.0));
                        if is_live {
                            ui.label(RichText::new("LIVE").small().strong().color(LIVE));
                        }
                    });
                    // short: who's in it (only when someone is), what's left to download (only when there's
                    // something), and when you last opened it. The details are in the tooltip.
                    let who = match &pres {
                        Some(x) if !x.names.is_empty() => format!("{} here", x.names.join(", ")),
                        _ => String::new(),
                    };
                    let mut detail = Vec::new();
                    if let Some(x) = &pres {
                        detail.push(if x.total == 0 { "nobody has joined it yet".to_string() }
                                    else { format!("{} {} worked on it", x.total, if x.total == 1 { "person has" } else { "people have" }) });
                    }
                    let size = match &pres {
                        Some(ProjPresence { bytes: Some(b), todo: Some(now), full_todo: Some(full), proxied, full_res, .. }) => {
                            let proxies = *proxied && !*full_res;
                            detail.push(format!("{} of audio", size_text(*b)));
                            if proxies && *full >= 1_000_000 {
                                detail.push(format!("{} more for full-res", size_text(*full)));
                            }
                            if *now >= 1_000_000 { format!("{} to download", size_text(*now)) } else { String::new() }
                        }
                        _ => String::new(),
                    };
                    let line = [who, size, short_when(p.last)]
                        .into_iter()
                        .filter(|s| !s.is_empty())
                        .collect::<Vec<_>>()
                        .join("  \u{00b7}  ");
                    let plugins = self.plugins.get(&p.code).filter(|l| !l.is_empty());
                    ui.horizontal(|ui| {
                        let r = ui.label(RichText::new(line).small().color(if pres.as_ref().map(|x| x.online > 0).unwrap_or(false) { LIVE } else { MUTED }));
                        if !detail.is_empty() {
                            r.on_hover_text(format!("{}\nlast opened {}", detail.join("\n"), when(p.last)));
                        }
                        if let Some(l) = plugins {
                            plugins_used(ui, l);
                        }
                    });
                });
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    ui.menu_button("More", |ui| {
                        ui.label(RichText::new(format!("Project code: {}", p.code)).small().color(MUTED));
                        if ui.button("Restore points...").on_hover_text("Put the project back to how it was earlier today").clicked() {
                            self.dialog = Some(Dialog::Restore { code: p.code.clone(), name: p.name.clone(), points: None,
                                                                  error: String::new(), pick: None });
                            self.call("restore_points", json!({"code": p.code}), Pending::RestorePoints { code: p.code.clone() });
                            ui.close_menu();
                        }
                        if ui.button("Remove from my list...").clicked() {
                            self.dialog = Some(Dialog::Remove { code: p.code.clone(), name: p.name.clone() });
                            ui.close_menu();
                        }
                        if pres.as_ref().map(|x| x.mine).unwrap_or(false)
                            && ui.button(RichText::new("Delete from the server...").color(ERR)).on_hover_text("You made this project, so you can delete it for everyone").clicked() {
                            self.dialog = Some(Dialog::Delete { code: p.code.clone(), name: p.name.clone(), confirm: String::new(), backup: true });
                            ui.close_menu();
                        }
                    });
                    if ui.button("Copy invite").on_hover_text("Copies a message with the codes others need").clicked() {
                        self.call("invite", json!({"code": p.code}), Pending::Invite { name: p.name.clone() });
                    }
                    let open = egui::Button::new(RichText::new(if is_live { "Open again" } else { "Open" }).strong())
                        .fill(if is_live { Color32::from_gray(60) } else { ACCENT.gamma_multiply(0.75) });
                    if ui.add_enabled(!busy, open).on_hover_text("Opens it in REAPER and joins the session").clicked() {
                        if self.name.trim().is_empty() {
                            self.fail("ReaSync", "Pick your name first (top of the window) - it's what others see.");
                        } else {
                            self.call_busy("open", json!({"code": p.code}), Pending::Open { name: p.name.clone() }, "Starting...");
                        }
                    }
                });
            });
        });
    }

    fn unread(&self) -> u64 {
        if !self.reasync_on {
            return 0;
        }
        self.chat.state.as_ref().map(|s| s.unread).unwrap_or(0)
    }

    /// A new message: flash the taskbar if you're elsewhere; mark it read once you're looking at it.
    fn chat_attention(&mut self, ctx: &egui::Context) {
        let unread = self.unread();
        let focused = ctx.input(|i| i.focused);
        if unread > self.last_unread && !focused {
            ctx.send_viewport_cmd(egui::ViewportCommand::RequestUserAttention(egui::UserAttentionType::Informational));
        }
        self.last_unread = unread;
        if unread > 0 && focused && self.tab == Tab::Chat && self.read_sent.elapsed() > Duration::from_secs(1) {
            self.read_sent = Instant::now();
            if let Some(base) = self.base() {
                let _ = chat::send(&base, json!({"cmd": "chat_read"}));
            }
        }
    }

    fn chat_tab(&mut self, ui: &mut egui::Ui) {
        let Some(base) = self.base() else { return };
        let st = self.chat.state.clone().unwrap_or_default();
        let on = self.reasync_on;
        if !on {
            egui::Frame::new()
                .stroke(egui::Stroke::new(1.0, MUTED))
                .corner_radius(6.0)
                .inner_margin(egui::Margin::symmetric(10, 6))
                .show(ui, |ui| {
                    ui.label(RichText::new("ReaSync isn't running in REAPER. Open a project to chat and see who's doing what.").color(MUTED));
                });
            ui.add_space(6.0);
        }
        let plain = ui.visuals().text_color();
        let col = move |c: &[f32]| {
            if c.len() >= 3 {
                Color32::from_rgb((c[0] * 255.0) as u8, (c[1] * 255.0) as u8, (c[2] * 255.0) as u8)
            } else {
                plain
            }
        };
        // left: what's happening, and who's here
        egui::SidePanel::left("progress").resizable(true).default_width(380.0).min_width(240.0).show_inside(ui, |ui| {
            egui::ScrollArea::vertical().auto_shrink([false; 2]).show(ui, |ui| {
                // sync: the whole project at once, and pausing (these used to be in REAPER's window)
                ui.label(RichText::new("SYNC").small().strong().color(MUTED));
                let live = on && st.live;
                if st.paused && on {
                    ui.label(RichText::new("Sync is paused - your edits aren't sent").strong().color(WARN));
                }
                if st.compare > 0 && on {
                    ui.label(RichText::new(format!(
                        "Waiting for you: {} track(s) differ from the server. Pick which version to keep in REAPER's \
                         \"pick which version to keep\" window - nothing syncs until you do.", st.compare))
                        .strong().color(WARN));
                }
                ui.horizontal_wrapped(|ui| {
                    if ui.add_enabled(live, egui::Button::new("Push my project"))
                        .on_hover_text("Send your whole project to the server: it becomes everyone's version")
                        .clicked()
                    {
                        self.dialog = Some(Dialog::Sync { push: true });
                    }
                    if ui.add_enabled(live, egui::Button::new("Pull the server's project"))
                        .on_hover_text("Replace your copy with the server's version")
                        .clicked()
                    {
                        self.dialog = Some(Dialog::Sync { push: false });
                    }
                    let pause = if st.paused {
                        egui::Button::new(RichText::new("Resume sync").strong()).fill(WARN.gamma_multiply(0.45))
                    } else {
                        egui::Button::new("Pause sync")
                    };
                    if ui.add_enabled(on, pause)
                        .on_hover_text(if st.paused { "Start sending your edits again" } else { "Stop sending your edits for now" })
                        .clicked()
                    {
                        let _ = chat::send(&base, json!({"cmd": "pause", "on": !st.paused}));
                    }
                });
                if let Some(m) = st.msg.as_ref().filter(|m| on && !m.is_empty()) {
                    ui.label(RichText::new(format!("REAPER: {m}")).small().color(MUTED));
                }
                ui.add_space(8.0);
                ui.label(RichText::new("PROGRESS").small().strong().color(MUTED));
                if on && st.live {
                    ui.horizontal(|ui| {
                        dot(ui, LIVE);
                        ui.label(RichText::new(format!("LIVE in \u{201c}{}\u{201d}  \u{00b7}  {} other{} here",
                                                       st.project.clone().unwrap_or_default(), st.others,
                                                       if st.others == 1 { "" } else { "s" })).strong().color(LIVE));
                    });
                } else if on {
                    ui.label(RichText::new("OFFLINE - not syncing").color(MUTED));
                }
                for p in &st.progress {
                    ui.label(RichText::new(&p.text).color(col(&p.col)));
                    if let Some(f) = p.frac {
                        ui.add(egui::ProgressBar::new(f.clamp(0.0, 1.0)).desired_height(5.0));
                    }
                }
                for r in &st.recording {
                    ui.label(RichText::new(r).strong().color(Color32::from_rgb(240, 80, 80)));
                }
                // Full-res: the original audio instead of the server's proxies (REAPER keeps it per project)
                ui.horizontal(|ui| {
                    let b = if st.full_res {
                        egui::Button::new(RichText::new("Full-res audio: ON").strong()).fill(LIVE.gamma_multiply(0.45))
                    } else {
                        egui::Button::new("Full-res audio: OFF")
                    };
                    if ui.add_enabled(on && st.live, b)
                        .on_hover_text(if st.full_res { "Go back to small proxies for big files (the originals you have stay)" }
                                       else { "Download the original audio of every big file (needed for a final mix or render)" })
                        .clicked()
                    {
                        let _ = chat::send(&base, json!({"cmd": "full_res", "on": !st.full_res}));
                    }
                    if !st.full_res && st.proxies > 0 {
                        ui.label(RichText::new(format!("{} take{} on proxies - turn this on before rendering",
                                                       st.proxies, if st.proxies == 1 { "" } else { "s" })).small().color(WARN));
                    }
                });
                let xp = self.st.as_ref().map(|s| s.transfers_paused).unwrap_or(false);
                ui.horizontal(|ui| {
                    let b = if xp {
                        egui::Button::new(RichText::new("Resume transfers").strong()).fill(WARN.gamma_multiply(0.45))
                    } else {
                        egui::Button::new("Pause transfers")
                    };
                    if ui.add(b).on_hover_text(if xp { "Start uploading and downloading audio again" }
                                               else { "Stop uploading and downloading audio for now (edits still sync)" }).clicked()
                    {
                        self.call("transfers", json!({"paused": !xp}), Pending::Save);
                    }
                    if xp {
                        ui.label(RichText::new("Audio transfers are paused - edits still sync").small().color(WARN));
                    }
                });
                ui.add_space(8.0);
                ui.label(RichText::new(if st.people.is_empty() { "PEOPLE - nobody else here yet" } else { "PEOPLE" })
                    .small().strong().color(MUTED));
                for p in &st.people {
                    egui::Frame::group(ui.style()).inner_margin(egui::Margin::symmetric(8, 5)).show(ui, |ui| {
                        ui.set_width(ui.available_width());
                        ui.horizontal(|ui| {
                            let c = hex_to_rgb(&p.color);
                            let (r, _) = ui.allocate_exact_size(egui::vec2(11.0, 14.0), egui::Sense::hover());
                            ui.painter().rect_filled(r, 2.0, Color32::from_rgb(c[0], c[1], c[2]));
                            ui.label(RichText::new(&p.line).color(if p.rec { Color32::from_rgb(240, 100, 100) } else { ui.visuals().text_color() }));
                            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                if ui.add_enabled(on, egui::Button::new("Copy mix").small())
                                    .on_hover_text(format!("Make {}'s faders, pans, mutes and solos yours (REAPER asks first)", p.name))
                                    .clicked()
                                {
                                    let _ = chat::send(&base, json!({"cmd": "copy_mix", "user": p.name}));
                                    self.say(format!("Asked REAPER for {}'s mix - confirm it in REAPER", p.name));
                                }
                            });
                        });
                        if let Some(t) = &p.reh {
                            ui.label(RichText::new(t).small().color(Color32::from_rgb(128, 178, 255)));
                        }
                        if let Some(t) = &p.sync {
                            ui.label(RichText::new(t).small().color(col(&p.sync_col)));
                        }
                        if let Some(t) = &p.last {
                            ui.label(RichText::new(t).small().color(MUTED));
                        }
                    });
                }
                if !st.feed.is_empty() {
                    ui.add_space(8.0);
                    ui.label(RichText::new("RECENT").small().strong().color(MUTED));
                    for f in &st.feed {
                        ui.label(RichText::new(f).small().color(MUTED));
                    }
                }
            });
        });
        // right: the chat, newest at the bottom, and the box to type in
        egui::TopBottomPanel::bottom("chat_input").show_inside(ui, |ui| {
            ui.add_space(6.0);
            ui.horizontal(|ui| {
                let w = ui.available_width() - 80.0;
                let r = ui.add_enabled(on, egui::TextEdit::singleline(&mut self.chat_input).desired_width(w)
                    .char_limit(500).hint_text("Type a message... (Enter sends)"));
                let enter = r.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
                let can = on && !self.chat_input.trim().is_empty();
                if (ui.add_enabled(can, egui::Button::new("Send")).clicked() || enter) && can {
                    match chat::chat(&base, &self.chat_input) {
                        Ok(()) => self.chat_input.clear(),
                        Err(e) => self.fail("Chat", format!("Couldn't send it: {e}")),
                    }
                    r.request_focus();
                }
            });
            ui.add_space(4.0);
        });
        egui::CentralPanel::default().show_inside(ui, |ui| {
            if st.chat.is_empty() {
                ui.label(RichText::new("No messages yet - say hi below").color(MUTED));
                return;
            }
            egui::ScrollArea::vertical().auto_shrink([false; 2]).stick_to_bottom(true).show(ui, |ui| {
                for m in &st.chat {
                    let c = hex_to_rgb(&m.color);
                    ui.horizontal_wrapped(|ui| {
                        ui.label(RichText::new(time_of(m.t)).small().color(MUTED));
                        ui.label(RichText::new(format!("{}:", m.who)).strong().color(Color32::from_rgb(c[0], c[1], c[2])));
                        ui.label(&m.text);
                    });
                }
            });
        });
    }

    fn log_tab(&mut self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            for s in logs::Source::ALL {
                if ui.selectable_label(self.tail.source == s, s.label()).clicked() && self.tail.source != s {
                    self.tail = logs::Tail::new(s);
                    self.next_tail = Instant::now();
                }
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui.button("Open logs folder").clicked() {
                    if let Some(st) = &self.st {
                        open_path(&st.logs);
                    }
                }
                if ui.button("Copy").clicked() {
                    ui.ctx().copy_text(self.tail.lines.join("\n"));
                    self.say("Log copied");
                }
                ui.checkbox(&mut self.follow, "Follow");
            });
        });
        ui.separator();
        if self.tail.lines.is_empty() {
            ui.label(RichText::new("Nothing logged today yet. Open a project and its connection log shows up here.").color(MUTED));
            return;
        }
        let rows = self.tail.lines.len();
        let h = ui.text_style_height(&egui::TextStyle::Monospace);
        egui::ScrollArea::both()
            .auto_shrink([false; 2])
            .stick_to_bottom(self.follow)
            .show_rows(ui, h, rows, |ui, range| {
                for line in &self.tail.lines[range] {
                    let c = if line.contains("ERROR") || line.contains("failed") || line.contains("couldn't") {
                        Color32::from_rgb(235, 110, 100)
                    } else if line.contains("joined") || line.contains("connected") || line.contains("sent ") {
                        Color32::from_rgb(200, 220, 200)
                    } else {
                        ui.visuals().text_color()
                    };
                    ui.label(RichText::new(line).monospace().color(c));
                }
            });
    }

    fn settings_tab(&mut self, ui: &mut egui::Ui) {
        let Some(st) = self.st.clone() else { return };
        egui::ScrollArea::vertical().auto_shrink([false; 2]).show(ui, |ui| {
            ui.heading("Servers");
            ui.label(RichText::new("Each project belongs to one server. Pasting an invite from another server adds that server here.").small().color(MUTED));
            ui.add_space(4.0);
            let n_servers = st.servers.len();
            for (i, srv) in st.servers.iter().enumerate() {
                let (mut name, mut addr) = self.form.servers.get(&srv.code).cloned().unwrap_or_default();
                let projects = st.projects.iter().filter(|p| p.server == srv.code).count();
                egui::Frame::group(ui.style()).inner_margin(egui::Margin::symmetric(12, 8)).show(ui, |ui| {
                    ui.set_width(ui.available_width());
                    egui::Grid::new(("srv", i)).num_columns(2).spacing([12.0, 6.0]).show(ui, |ui| {
                        ui.label("Name");
                        ui.horizontal(|ui| {
                            ui.add(egui::TextEdit::singleline(&mut name).desired_width(240.0));
                            if i == 0 && n_servers > 1 {
                                ui.label(RichText::new("first: new projects go here unless you pick another").small().color(MUTED));
                            }
                        });
                        ui.end_row();
                        ui.label("Server code");
                        ui.horizontal(|ui| {
                            ui.label(RichText::new(&srv.code).monospace().color(MUTED));
                            if ui.small_button("Copy").clicked() {
                                ui.ctx().copy_text(srv.code.clone());
                                self.say("Server code copied");
                            }
                        });
                        ui.end_row();
                        ui.label("Address override");
                        ui.add(egui::TextEdit::singleline(&mut addr).desired_width(320.0).hint_text("optional: host or host:port"));
                        ui.end_row();
                    });
                    ui.horizontal(|ui| {
                        let changed = name.trim() != srv.name || addr.trim() != srv.address;
                        if ui.add_enabled(changed, egui::Button::new("Save")).clicked() {
                            self.call("edit_server", json!({"code": srv.code, "name": name.trim(), "address": addr.trim()}),
                                      Pending::EditServer);
                        }
                        if i > 0 && ui.button("Move to the top").clicked() {
                            self.call("edit_server", json!({"code": srv.code, "first": true}), Pending::EditServer);
                        }
                        let testing = matches!(self.form.tests.get(&srv.code), Some(None));
                        if ui.add_enabled(!testing, egui::Button::new(if testing { "Testing..." } else { "Test connection" })).clicked() {
                            self.form.tests.insert(srv.code.clone(), None);
                            self.call("test_server", json!({"server": srv.code}), Pending::TestServer { code: srv.code.clone() });
                        }
                        if ui.button("Remove...").clicked() {
                            self.dialog = Some(Dialog::RemoveServer { code: srv.code.clone(), name: srv.name.clone(), projects });
                        }
                        ui.label(RichText::new(format!("{projects} project{}", if projects == 1 { "" } else { "s" })).small().color(MUTED));
                    });
                    if let Some(Some(steps)) = self.form.tests.get(&srv.code) {
                        ui.add_space(6.0);
                        for st in steps {
                            let (mark, col) = match st.ok {
                                Some(true) => ("\u{2713}", OK),
                                Some(false) => ("\u{2717}", ERR),
                                None => ("!", WARN),
                            };
                            ui.horizontal_wrapped(|ui| {
                                ui.label(RichText::new(mark).strong().color(col));
                                ui.label(RichText::new(&st.text).color(if st.ok == Some(true) { ui.visuals().text_color() } else { col }));
                            });
                            if !st.hint.is_empty() {
                                ui.horizontal_wrapped(|ui| {
                                    ui.add_space(18.0);
                                    ui.label(RichText::new(&st.hint).small().color(MUTED));
                                });
                            }
                        }
                        if steps.iter().all(|s| s.ok != Some(false)) {
                            ui.label(RichText::new("All good - this server works from this PC.").small().color(OK));
                        }
                    }
                });
                self.form.servers.insert(srv.code.clone(), (name, addr));
                ui.add_space(4.0);
            }
            ui.horizontal(|ui| {
                ui.label("Add a server");
                let r = ui.add(egui::TextEdit::singleline(&mut self.form.add_code).desired_width(360.0).hint_text("paste its SRV-... code"));
                let go = ui.add_enabled(!self.form.add_code.trim().is_empty(), egui::Button::new("Add")).clicked()
                    || (r.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter)) && !self.form.add_code.trim().is_empty());
                if go {
                    let code = self.form.add_code.trim().to_string();
                    self.call_busy("add_server", json!({"code": code}), Pending::AddServer, "Checking the server...");
                }
            });
            ui.label(RichText::new("Address override: only if a server's address changed, or e.g. 192.168.1.50:9340 on that server's own network.").small().color(MUTED));
            ui.add_space(14.0);
            ui.separator();
            ui.heading("Transfers");
            ui.horizontal(|ui| {
                ui.label("Upload speed limit");
                let cur = st.upload_limit_kbps;
                let name = |k: u64| if k == 0 { "No limit".to_string() } else if k >= 1024 { format!("{} MB/s", k / 1024) } else { format!("{k} KB/s") };
                egui::ComboBox::from_id_salt("uplimit").selected_text(name(cur)).show_ui(ui, |ui| {
                    for k in [0u64, 256, 512, 1024, 2048, 5120, 10240] {
                        if ui.selectable_label(cur == k, name(k)).clicked() && cur != k {
                            self.call("transfers", json!({"up_kbps": k}), Pending::Save);
                        }
                    }
                });
            });
            ui.label(RichText::new("Keeps big recordings from swamping your internet while you send them. Downloads aren't limited.").small().color(MUTED));
            ui.add_space(14.0);
            ui.separator();
            ui.heading("REAPER");
            ui.horizontal(|ui| {
                ui.add(egui::TextEdit::singleline(&mut self.form.reaper).desired_width(380.0).hint_text("reaper.exe"));
                if ui.button("Browse...").clicked() {
                    if let Some(p) = rfd::FileDialog::new().add_filter("REAPER", &["exe"]).set_title("Where's reaper.exe?").pick_file() {
                        self.form.reaper = p.display().to_string();
                    }
                }
                if ui.add_enabled(self.form.reaper.trim() != st.reaper, egui::Button::new("Save")).clicked() {
                    self.call("save", json!({"reaper": self.form.reaper.trim()}), Pending::Save);
                }
            });
            ui.add_space(14.0);
            ui.separator();
            ui.heading("Discord");
            ui.horizontal(|ui| {
                if ui.button("Link Discord...").clicked() {
                    let first = st.servers.first().map(|x| x.code.clone()).unwrap_or_default();
                    self.dialog = Some(Dialog::Link { code: String::new(), server: first });
                }
                if !st.discord_user.is_empty() {
                    ui.label(RichText::new(format!("linked as @{}", st.discord_user)).color(MUTED));
                }
            });
            let mut rp = st.discord_presence;
            let mut rpp = st.discord_show_project;
            let a = ui.checkbox(&mut rp, "Show what I'm doing in Discord (Rich Presence)").changed();
            let b = ui.add_enabled(rp, egui::Checkbox::new(&mut rpp, "...with the project's name")).changed();
            if a || b {
                self.call("save", json!({"discord_presence": rp, "discord_show_project": rpp}), Pending::Save);
            }
            ui.add_space(14.0);
            ui.separator();
            ui.heading("ReaSync");
            ui.horizontal(|ui| {
                ui.label(format!("Version {}", st.version));
                if ui.button("Check for updates").clicked() {
                    self.call_busy("check_update", json!({}), Pending::CheckUpdate { manual: true }, "Checking for updates...");
                }
                if ui.button("Open logs folder").clicked() {
                    open_path(&st.logs);
                }
            });
            if st.offer_install {
                if ui.button("Install into Program Files...").clicked() {
                    self.dialog = Some(Dialog::Install);
                }
            }
            ui.label(RichText::new(format!("Settings and logs: {}", st.base)).small().color(MUTED));
            ui.label(RichText::new(format!("Program: {}", st.here)).small().color(MUTED));
        });
    }

    fn dialogs(&mut self, ctx: &egui::Context) {
        let Some(mut d) = self.dialog.take() else { return };
        let mut keep = true;
        let servers = self.st.as_ref().map(|s| s.servers.clone()).unwrap_or_default();
        // which server: a drop-down, only when there's more than one
        let pick_server = |ui: &mut egui::Ui, id: &str, server: &mut String| {
            if servers.len() > 1 {
                ui.horizontal(|ui| {
                    ui.label("Server");
                    let shown = servers.iter().find(|x| &x.code == server).map(|x| x.name.clone()).unwrap_or_default();
                    egui::ComboBox::from_id_salt(id).selected_text(shown).show_ui(ui, |ui| {
                        for x in &servers {
                            ui.selectable_value(server, x.code.clone(), format!("{}  ({})", x.name, x.display));
                        }
                    });
                });
            }
        };
        let window = |title: &str| {
            egui::Window::new(title.to_string())
                .collapsible(false)
                .resizable(false)
                .anchor(egui::Align2::CENTER_CENTER, [0.0, 0.0])
                .default_width(460.0)
        };
        match &mut d {
            Dialog::Join { text } => {
                window("Join a project").show(ctx, |ui| {
                    ui.label("Paste the project code, or the whole invite you were sent:");
                    let r = ui.add(egui::TextEdit::multiline(text).desired_rows(3).desired_width(420.0).hint_text("ABCD-EFGH-JKLMN"));
                    r.request_focus();
                    ui.horizontal(|ui| {
                        if ui.add_enabled(!text.trim().is_empty(), egui::Button::new("Join")).clicked() {
                            let t = text.trim().to_string();
                            self.call_busy("join", json!({"text": t}), Pending::Join, "Checking the code with the server...");
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::New { title, rpp, server, discord } => {
                window("New project").show(ctx, |ui| {
                    ui.label("Give it a title (everyone sees this in their list):");
                    ui.add(egui::TextEdit::singleline(title).desired_width(420.0));
                    pick_server(ui, "new_server", server);
                    ui.add_space(6.0);
                    ui.label("Start from:");
                    let mut blank = rpp.is_empty();
                    ui.radio_value(&mut blank, true, "A blank project");
                    let pick = ui.radio_value(&mut blank, false, "A saved project file (.rpp) - its whole folder is copied in, audio included");
                    if pick.clicked() || (!blank && rpp.is_empty()) {
                        if let Some(p) = rfd::FileDialog::new().add_filter("REAPER project", &["rpp", "RPP"]).set_title("The project to start from").pick_file() {
                            *rpp = p.display().to_string();
                        }
                    }
                    if blank {
                        rpp.clear();
                    }
                    if !rpp.is_empty() {
                        ui.label(RichText::new(rpp.as_str()).small().color(MUTED));
                        ui.label(RichText::new("Best saved with \u{201c}Copy all media into project directory\u{201d}.").small().color(MUTED));
                    }
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        ui.label("Discord:");
                        ui.selectable_value(discord, true, "Show").on_hover_text("A post in your Discord server's ReaSync channel, with a Request to join button");
                        ui.selectable_value(discord, false, "Hide").on_hover_text("No post: only people you send the invite to know about it");
                    });
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        if ui.add_enabled(!title.trim().is_empty(), egui::Button::new("Create")).clicked() {
                            let t = title.trim().to_string();
                            if rpp.is_empty() {
                                self.call_busy("new_project", json!({"name": t, "server": server.as_str(), "discord": *discord}), Pending::NewProject, "Creating the project...");
                            } else {
                                let r = rpp.clone();
                                self.call_busy("import_plan", json!({"rpp": r}), Pending::Plan { title: t, rpp: r, server: server.clone(), discord: *discord },
                                               "Looking at the project folder...");
                            }
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::ConfirmImport { title, rpp, files, bytes, server, discord } => {
                let (t, r, f, b, sv, dc) = (title.clone(), rpp.clone(), *files, *bytes, server.clone(), *discord);
                window("New project").show(ctx, |ui| {
                    ui.label(format!("\u{201c}{t}\u{201d} starts from that project: {f} files, {:.1} GB are copied into your shared folder.",
                                     b as f64 / 1e9));
                    ui.horizontal(|ui| {
                        if ui.button("Create").clicked() {
                            self.call_busy("new_project", json!({"name": t, "rpp": r, "server": sv, "discord": dc}), Pending::NewProject, "Creating the project...");
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Link { code, server } => {
                window("Link Discord").show(ctx, |ui| {
                    ui.label("In your Discord server, type  /link  and paste the code it gives you:");
                    ui.add(egui::TextEdit::singleline(code).desired_width(200.0));
                    pick_server(ui, "link_server", server);
                    ui.horizontal(|ui| {
                        if ui.add_enabled(!code.trim().is_empty(), egui::Button::new("Link")).clicked() {
                            let c = code.trim().to_string();
                            self.call_busy("discord_link", json!({"code": c, "server": server.as_str()}), Pending::Link, "Linking...");
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Remove { code, name } => {
                let (c, n) = (code.clone(), name.clone());
                window("Remove project").show(ctx, |ui| {
                    ui.label(format!("Remove \u{201c}{n}\u{201d} from your list?"));
                    ui.label(RichText::new("It stays on the server: you can join again with its code.").small().color(MUTED));
                    ui.horizontal(|ui| {
                        if ui.button("Remove").clicked() {
                            self.call("remove", json!({"code": c}), Pending::Remove);
                            keep = false;
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Delete { code, name, confirm, backup } => {
                let (c, n) = (code.clone(), name.clone());
                window("Delete project").show(ctx, |ui| {
                    ui.label(format!("Delete \u{201c}{n}\u{201d} from the server, for everyone?"));
                    ui.label(RichText::new("Its code stops working, anyone in it is disconnected and its Discord post goes. \
                                            Your own folder of it stays on this PC. (The server's owner can still bring it back.)").small().color(MUTED));
                    ui.add_space(6.0);
                    ui.checkbox(backup, "Download a backup first: your folder of it, plus the server's copy of every original audio file");
                    ui.add_space(6.0);
                    ui.label("Type its title to confirm:");
                    ui.add(egui::TextEdit::singleline(confirm).desired_width(420.0).hint_text(n.as_str()));
                    let typed = confirm.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase()
                        == n.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase();
                    ui.horizontal(|ui| {
                        let go = egui::Button::new(RichText::new("Delete").color(Color32::WHITE)).fill(ERR.gamma_multiply(0.8));
                        if ui.add_enabled(typed, go).clicked() {
                            let cf = confirm.clone();
                            if *backup {
                                let day = chrono::Local::now().format("%Y-%m-%d");
                                let safe: String = n.chars().map(|ch| if "\\/:*?\"<>|".contains(ch) { '_' } else { ch }).collect();
                                if let Some(path) = rfd::FileDialog::new().add_filter("Zip", &["zip"])
                                    .set_file_name(format!("{safe} backup {day}.zip")).set_title("Save the backup").save_file() {
                                    self.call_busy("backup", json!({"code": c, "path": path.display().to_string()}),
                                                   Pending::Backup { code: c.clone(), name: n.clone(), confirm: cf }, "Saving the backup...");
                                }
                            } else {
                                self.call_busy("delete", json!({"code": c, "confirm": cf}), Pending::Delete { name: n.clone() }, "Deleting...");
                            }
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::RemoveServer { code, name, projects } => {
                let (c, n, k) = (code.clone(), name.clone(), *projects);
                window("Remove server").show(ctx, |ui| {
                    ui.label(format!("Remove the server \u{201c}{n}\u{201d} from your list?"));
                    if k > 0 {
                        ui.label(format!("Its {k} project{} leave your list too.", if k == 1 { "" } else { "s" }));
                    }
                    ui.label(RichText::new("Nothing is deleted on the server, and your session folders stay. Add it again with its code any time.").small().color(MUTED));
                    ui.horizontal(|ui| {
                        if ui.button("Remove").clicked() {
                            self.call("remove_server", json!({"code": c}), Pending::EditServer);
                            keep = false;
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Sync { push } => {
                let push = *push;
                window(if push { "Push my project" } else { "Pull the server's project" }).show(ctx, |ui| {
                    if push {
                        ui.label("Send your whole project to the server?");
                        ui.label("It becomes everyone's version: what the others have that you don't is replaced.");
                    } else {
                        ui.label("Replace your copy with the server's version?");
                        ui.label("Changes you haven't sent yet are lost.");
                    }
                    ui.horizontal(|ui| {
                        if ui.button(if push { "Push" } else { "Pull" }).clicked() {
                            if let Some(base) = self.base() {
                                let cmd = if push { "push_full" } else { "pull_full" };
                                match chat::send(&base, json!({"cmd": cmd})) {
                                    Ok(()) => self.say(if push { "Sending your project to the server..." } else { "Getting the server's project..." }),
                                    Err(e) => self.fail("Sync", format!("Couldn't reach ReaSync in REAPER: {e}")),
                                }
                            }
                            keep = false;
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Restore { code, name, points, error, pick } => {
                let (c, n) = (code.clone(), name.clone());
                egui::Window::new(format!("Restore points - {n}"))
                    .collapsible(false)
                    .resizable(false)
                    .anchor(egui::Align2::CENTER_CENTER, [0.0, 0.0])
                    .default_width(520.0)
                    .show(ctx, |ui| {
                        match (points.as_ref(), *pick) {
                            (None, _) => {
                                ui.horizontal(|ui| {
                                    ui.spinner();
                                    ui.label("Asking the server...");
                                });
                            }
                            (Some(_), _) if !error.is_empty() => {
                                ui.label(RichText::new(error.as_str()).color(ERR));
                            }
                            (Some(pts), None) if pts.is_empty() => {
                                ui.label("No restore points yet. The server saves one every 10 minutes while people work on the project, and keeps the last day.");
                            }
                            (Some(pts), None) => {
                                ui.label(RichText::new("The server saves the project every 10 minutes while people work on it, and keeps the last day. \
                                                        Pick one to put the project back to it - for everyone in it.").small().color(MUTED));
                                ui.add_space(4.0);
                                egui::ScrollArea::vertical().max_height(360.0).show(ui, |ui| {
                                    for (i, p) in pts.iter().enumerate() {
                                        ui.horizontal(|ui| {
                                            ui.vertical(|ui| {
                                                ui.label(RichText::new(format!("{}  \u{00b7}  {}", when(p.t), ago(p.t))).strong());
                                                let mut what = format!("{} track{}, {} item{}", p.tracks, if p.tracks == 1 { "" } else { "s" },
                                                                       p.items, if p.items == 1 { "" } else { "s" });
                                                let names: Vec<&str> = p.names.iter().map(String::as_str).filter(|s| !s.is_empty()).collect();
                                                if !names.is_empty() {
                                                    what += &format!(": {}", names.join(", "));
                                                    if p.tracks as usize > p.names.len() { what += ", ..."; }
                                                }
                                                ui.label(RichText::new(what).small().color(MUTED));
                                            });
                                            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                                if ui.button("Restore...").clicked() {
                                                    *pick = Some(i);
                                                }
                                            });
                                        });
                                        ui.separator();
                                    }
                                });
                            }
                            (Some(pts), Some(i)) => {
                                let p = &pts[i.min(pts.len() - 1)];
                                ui.label(format!("Put \u{201c}{n}\u{201d} back to how it was at {} ({})?", when(p.t), ago(p.t)));
                                ui.add_space(4.0);
                                ui.label("\u{2022} Everyone in the project gets this version straight away.\n\
                                          \u{2022} The audio stays: nothing recorded is deleted.\n\
                                          \u{2022} The current version is saved as a restore point first, so you can come back to it.");
                                ui.add_space(6.0);
                                ui.horizontal(|ui| {
                                    let b = egui::Button::new(RichText::new("Restore").strong()).fill(ACCENT.gamma_multiply(0.75));
                                    if ui.add(b).clicked() {
                                        self.call_busy("restore", json!({"code": c, "name": p.name}), Pending::Restore { name: n.clone() }, "Restoring...");
                                        keep = false;
                                    }
                                    if ui.button("Back").clicked() {
                                        *pick = None;
                                    }
                                });
                            }
                        }
                        if pick.is_none() {
                            ui.add_space(6.0);
                            if ui.button("Close").clicked() {
                                keep = false;
                            }
                        }
                    });
            }
            Dialog::Install => {
                window("Install ReaSync").show(ctx, |ui| {
                    ui.label("Install ReaSync properly?");
                    ui.label("\u{2022} into Program Files\n\u{2022} Start menu and desktop shortcuts\n\u{2022} listed in Settings \u{203a} Apps, with an uninstaller");
                    ui.label(RichText::new("Windows will ask for permission. Close REAPER first. Your projects and settings stay as they are.").small().color(MUTED));
                    ui.horizontal(|ui| {
                        if ui.button("Install").clicked() {
                            self.call_busy("install", json!({}), Pending::Install, "Installing... Windows will ask for permission.");
                            keep = false;
                        }
                        if ui.button("Not now").clicked() {
                            self.call("save", json!({"install_declined": true}), Pending::Save);
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Update { version, missing } => {
                let (v, m) = (version.clone(), missing.clone());
                window("Update ReaSync").show(ctx, |ui| {
                    if m.is_empty() {
                        ui.label(format!("Update to ReaSync {v}? It's downloaded from ReaSync's GitHub releases."));
                    } else {
                        ui.label(format!("Fetch the missing file(s) of ReaSync {v} from GitHub? ({})", m.join(", ")));
                    }
                    ui.label(RichText::new("If ReaSync is running in REAPER, it restarts on the new version (your project stays open).").small().color(MUTED));
                    ui.horizontal(|ui| {
                        if ui.button("Update").clicked() {
                            self.call_busy("update", json!({}), Pending::Update, "Downloading the update from GitHub...");
                            keep = false;
                        }
                        if ui.button("Later").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::JoinLink { name, text } => {
                window("Open project").show(ctx, |ui| {
                    let shown = if name.is_empty() { "this project".to_string() } else { format!("\u{201c}{name}\u{201d}") };
                    ui.label(RichText::new(format!("Join {shown} and open it?")).strong());
                    ui.label(RichText::new("It's added to your projects, and REAPER opens it with everyone who's in it.").color(MUTED));
                    ui.add_space(4.0);
                    ui.horizontal(|ui| {
                        if ui.add(egui::Button::new(RichText::new("Join and open").strong()).fill(ACCENT.gamma_multiply(0.75))).clicked() {
                            let t = text.clone();
                            self.call_busy("join", json!({"text": t}), Pending::JoinOpen, "Checking the code with the server...");
                        }
                        if ui.button("Cancel").clicked() {
                            keep = false;
                        }
                    });
                });
            }
            Dialog::Message { title, text } => {
                let t = title.clone();
                window(&t).show(ctx, |ui| {
                    ui.label(text.as_str());
                    if ui.button("OK").clicked() {
                        keep = false;
                    }
                });
            }
        }
        // a request may have opened another dialog (an error): that one wins
        if keep && self.dialog.is_none() {
            self.dialog = Some(d);
        }
    }
}

impl eframe::App for App {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.pump(ctx);
        self.tick();
        self.links(ctx);
        self.chat_attention(ctx);
        ctx.request_repaint_after(Duration::from_millis(400));

        if let Some(err) = self.fatal.clone() {
            egui::CentralPanel::default().show(ctx, |ui| {
                ui.add_space(40.0);
                ui.vertical_centered(|ui| {
                    ui.heading("ReaSync can't start");
                    ui.label(err);
                    ui.add_space(8.0);
                    ui.label(RichText::new("ReaSync needs Python 3 (python.org). Run \u{201c}ReaSync Setup.bat\u{201d} again: it finds or installs it.").color(MUTED));
                });
            });
            return;
        }

        egui::TopBottomPanel::top("top").show(ctx, |ui| {
            self.header(ui);
            ui.add_space(2.0);
            ui.horizontal(|ui| {
                let unread = self.unread();
                let chat_label = if unread > 0 { format!("Chat & progress ({unread})") } else { "Chat & progress".to_string() };
                for (t, label) in [(Tab::Projects, "Projects"), (Tab::Chat, chat_label.as_str()), (Tab::Log, "Log"), (Tab::Settings, "Settings")] {
                    let text = RichText::new(label).size(15.5);
                    let text = if t == Tab::Chat && unread > 0 && self.tab != t { text.color(WARN) } else { text };
                    let text = if self.tab == t { text.strong().color(Color32::WHITE) } else { text };
                    let usable = t != Tab::Chat || self.reasync_on;
                    let r = ui.add_enabled(usable, egui::SelectableLabel::new(self.tab == t, text));
                    let r = if usable { r } else { r.on_disabled_hover_text("Open a project to chat and see its progress") };
                    if r.clicked() {
                        self.tab = t;
                    }
                }
            });
            ui.add_space(2.0);
        });
        egui::TopBottomPanel::bottom("status").show(ctx, |ui| {
            ui.horizontal(|ui| {
                if let Some((_, text)) = &self.busy {
                    ui.spinner();
                    ui.label(text);
                } else if let Some(n) = &self.note {
                    if n.at.elapsed() < Duration::from_secs(12) {
                        ui.label(RichText::new(&n.text).color(if n.error { WARN } else { ui.visuals().text_color() }));
                    }
                } else if self.st.as_ref().map(|s| s.projects.is_empty() && s.server_set).unwrap_or(false) {
                    ui.label(RichText::new("No projects yet: Join with a code (if someone sent you one) or New project.").color(MUTED));
                }
            });
        });
        egui::CentralPanel::default().show(ctx, |ui| match self.tab {
            Tab::Projects => self.projects_tab(ui),
            Tab::Chat => self.chat_tab(ui),
            Tab::Log => self.log_tab(ui),
            Tab::Settings => self.settings_tab(ui),
        });
        self.dialogs(ctx);
    }
}

fn icon() -> Option<egui::IconData> {
    let img = image::load_from_memory(LOGO_PNG).ok()?.to_rgba8();
    Some(egui::IconData { width: img.width(), height: img.height(), rgba: img.into_raw() })
}

fn main() -> eframe::Result {
    let mut vp = egui::ViewportBuilder::default()
        .with_title("ReaSync")
        .with_inner_size([900.0, 640.0])
        .with_min_inner_size([680.0, 460.0]);
    if let Some(i) = icon() {
        vp = vp.with_icon(std::sync::Arc::new(i));
    }
    // an old copy (a download, an old shortcut) opens the installed ReaSync instead, if that's up to date
    if link::hand_to_installed() {
        return Ok(());
    }
    // one launcher window: a second one (e.g. a clicked reasync:// link) hands over to it and quits
    let base = link::base_dir();
    let first_link = link::from_args(std::env::args());
    // (a click on a link hands over at once; otherwise wait a moment: an update starts the new window
    // just before the old one closes)
    let lock = match link::wait_for_lock(&base, if first_link.is_some() { 0 } else { 3 }) {
        link::Lock::Mine(f) => Some(f),
        link::Lock::Taken => {
            link::hand_over(&base, first_link.as_deref().unwrap_or(""));
            return Ok(());
        }
        link::Lock::Unknown => None,
    };
    let _ = link::take_handed(&base); // (one left over from before isn't for now)
    let options = eframe::NativeOptions { viewport: vp, ..Default::default() };
    eframe::run_native("ReaSync", options, Box::new(move |cc| Ok(Box::new(App::new(cc, lock, first_link)))))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn hovering_lists_the_plugins() {
        let l = vec![SongPlugin { n: "ReaEQ".into(), synced: true, who: vec![] },
                     SongPlugin { n: "Pro-Q 3".into(), synced: false, who: vec!["Robin".into()] }];
        fn texts(s: &egui::Shape, out: &mut Vec<String>) {
            match s {
                egui::Shape::Text(t) => out.push(t.galley.text().to_string()),
                egui::Shape::Vec(v) => v.iter().for_each(|x| texts(x, out)),
                _ => {}
            }
        }
        let ctx = egui::Context::default();
        let mut frame = |t: f64, at: Option<egui::Pos2>| {
            let input = egui::RawInput {
                time: Some(t),
                screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(600.0, 400.0))),
                events: at.map(egui::Event::PointerMoved).into_iter().collect(),
                ..Default::default()
            };
            let mut seen = Vec::new();
            for s in ctx.run(input, |ctx| { egui::CentralPanel::default().show(ctx, |ui| plugins_used(ui, &l)); }).shapes {
                texts(&s.shape, &mut seen);
            }
            seen
        };
        assert_eq!(frame(0.0, None), ["Plugins used in song (2)"]); // closed until you hover
        frame(0.1, Some(egui::pos2(30.0, 15.0)));
        let mut seen = Vec::new();
        for i in 1..40 {
            seen = frame(0.1 + i as f64 * 0.1, None);
        }
        for want in ["Synced for everyone", "ReaEQ", "Pro-Q 3", "Robin"] {
            assert!(seen.iter().any(|x| x == want), "{want} missing from {seen:?}");
        }
        frame(5.0, Some(egui::pos2(500.0, 390.0)));
        assert_eq!(frame(5.5, None), ["Plugins used in song (2)"]); // and closes again
    }

    #[test]
    fn colours_and_dates() {
        assert_eq!(hex_to_rgb("#e65046"), [0xe6, 0x50, 0x46]);
        assert_eq!(hex_to_rgb("bad"), [0xba, 128, 128]);
        assert_eq!(when(0.0), "never opened");
        assert!(!when(1_800_000_000.0).is_empty());
    }

    #[test]
    fn state_parses_from_helper() {
        let v = json!({"version": "1.4.0", "base": "b", "logs": "l", "here": "h", "username": "Jo",
                       "projects": [{"name": "Song", "code": "AAAA-BBBB-CCCCC", "last": 5.0}],
                       "server_code": "SRV-X", "server": "", "reaper": "", "server_display": "1.2.3.4:9340",
                       "server_set": true, "discord_presence": true, "discord_show_project": false,
                       "discord_user": "", "color": "#ffffff", "offer_install": false, "reasync_running": false});
        let st: State = serde_json::from_value(v).unwrap();
        assert_eq!(st.projects[0].name, "Song");
        assert!(st.server_set);
    }
}
