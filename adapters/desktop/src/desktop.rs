//! One desktop per installation. Each chat WebView is bound to one server for its lifetime.
use crate::{
    backend::Backend,
    windows::{self, Close, Installation, Preferences},
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, VecDeque},
    os::windows::io::OwnedHandle,
    path::PathBuf,
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{
    webview::NewWindowResponse, App, AppHandle, Manager, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder, Window, WindowEvent,
};
mod attention;
mod clients;
mod geometry;
mod panel;
mod servers;
mod tray;
use servers::{Saved, Server};

#[derive(Clone, Copy, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Service {
    #[default]
    Unknown,
    Locked,
    Offline,
    Online,
}

#[derive(Clone, Copy, Default, PartialEq, Serialize, Deserialize)]
pub struct Status {
    service: Service,
    tasks: u32,
    approvals: u32,
    granted: bool,
    local: bool,
    cu_known: bool,
}
impl Status {
    fn needs_confirmation(self) -> bool {
        self.service != Service::Online
            || self.tasks > 0
            || self.approvals > 0
            || self.granted
            || !self.cu_known
    }
}

#[derive(Clone, Copy, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
enum Local {
    Stopped,
    Starting,
    Running,
    Stopping,
    Failed,
}

#[derive(Clone, Copy, Default, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
enum View {
    #[default]
    Closed,
    Choice,
    Settings,
    Checking,
    Confirm,
}

#[derive(Clone, Copy, Default, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
enum Action {
    #[default]
    Exit,
    Close,
    Replace,
    Stop,
    Restart,
}

#[derive(Default, Clone)]
struct Intent {
    action: Action,
    target: Option<String>,
    destination: Option<String>,
}

struct Client {
    saved: Saved,
    server: Server,
    ready: bool,
    release: bool,
    workspace: String,
    session: Option<String>,
    attention: attention::Attention,
    dirty: bool,
    downloads: tray::Downloads,
    status: Status,
    updated: Instant,
    screen: Option<geometry::Screen>,
}
struct Desktop {
    root: PathBuf,
    installation: Installation,
    backend: Arc<Mutex<Option<Backend>>>,
    state: Mutex<State>,
}
struct State {
    prefs: Preferences,
    clients: BTreeMap<String, Client>,
    servers: Vec<Server>,
    local: Local,
    port: Option<u16>,
    local_error: Option<String>,
    last: Option<String>,
    source: Option<String>,
    prefill: Option<String>,
    view: View,
    intent: Intent,
    request: u32,
    checking: Option<String>,
    remember_exit: bool,
    notices: VecDeque<(String, String)>,
    outages: BTreeMap<String, attention::Outage>,
    exiting: bool,
}

impl State {
    fn busy(&self) -> bool {
        self.exiting
            || self.clients.values().any(|c| !c.ready)
            || matches!(self.local, Local::Starting | Local::Stopping)
    }
    fn latest(&self, server: &str) -> Option<&Client> {
        self.clients
            .values()
            .filter(|c| c.ready && c.server.id == server)
            .max_by_key(|c| c.updated)
    }
    fn local_status(&self) -> Status {
        self.latest("local").map(|c| c.status).unwrap_or_default()
    }
    fn list(&self) -> Value {
        let mut servers = Vec::with_capacity(self.servers.len());
        for server in &self.servers {
            let windows: Vec<_> = self
                .clients
                .values()
                .filter(|c| c.ready && c.server.id == server.id)
                .map(|c| json!({"id": c.saved.id, "title": c.title()}))
                .collect();
            let running = if server.origin.is_empty() {
                self.local == Local::Running
            } else {
                self.latest(&server.id)
                    .is_some_and(|c| c.status.service == Service::Online)
            };
            servers.push(json!({"name": server.name, "origin": server.origin, "windows": windows, "running": running}));
        }
        json!({"servers":servers})
    }
}

fn show(window: &WebviewWindow) {
    if window.is_minimized().unwrap_or(false) {
        let _ = window.unminimize();
    }
    let _ = window.as_ref().show();
    let _ = window.show();
    let _ = window.set_focus();
}
fn eval(app: &AppHandle, id: &str, expression: &str) {
    if let Some(window) = app.get_webview_window(id) {
        let _ = window.eval(format!("window.clonothDesktop?.{expression}"));
    }
}
fn save_layout(app: &AppHandle) {
    let d = app.state::<Desktop>();
    let result = d
        .state
        .lock()
        .unwrap()
        .save_layout(d.installation.settings_dir());
    if let Err(err) = result {
        crate::report(&format!("无法保存窗口位置。{err}"));
    }
}
fn refresh(app: &AppHandle) {
    tray::refresh(app);
    if let Some(w) = app
        .get_webview_window("chooser")
        .filter(|w| w.is_visible().unwrap_or(false))
    {
        let _ = w.eval("window.refreshChooser?.()");
    }
}

pub fn install(
    app: &mut App,
    installation: Installation,
    root: PathBuf,
    backend: Arc<Mutex<Option<Backend>>>,
    wake: OwnedHandle,
) -> Result<(), Box<dyn std::error::Error>> {
    let prefs = installation.load();
    let (servers, saved) = servers::load(&installation, prefs.startup_mode)?;
    let data = installation.settings_dir().to_owned();
    app.manage(Desktop {
        root,
        installation,
        backend,
        state: Mutex::new(State {
            prefs,
            servers,
            clients: BTreeMap::new(),
            local: Local::Stopped,
            port: None,
            local_error: None,
            last: None,
            source: None,
            prefill: None,
            view: View::Closed,
            intent: Intent::default(),
            request: 0,
            checking: None,
            remember_exit: false,
            notices: VecDeque::new(),
            outages: BTreeMap::new(),
            exiting: false,
        }),
    });
    for (label, entry, title) in [
        ("panel", "desktop.html", "Clonoth · 桌面应用"),
        ("chooser", "chooser.html", "Clonoth · 连接服务器"),
    ] {
        let address = format!("http://tauri.localhost/{entry}");
        let builder = WebviewWindowBuilder::new(app, label, WebviewUrl::App(entry.into()))
            .data_directory(data.join(format!("desktop-{label}")))
            .title(title)
            .visible(false)
            .focused(false)
            .center()
            .on_navigation(move |url| url.as_str() == address)
            .on_new_window(|_, _| NewWindowResponse::Deny);
        if label == "panel" {
            builder
                .decorations(false)
                .shadow(false)
                .resizable(false)
                .inner_size(520., 400.)
                .build()?;
        } else {
            builder
                .inner_size(720., 600.)
                .min_inner_size(460., 360.)
                .prevent_overflow()
                .build()?;
        }
    }
    tray::install(app)?;
    let handle = app.handle().clone();
    clients::restore_startup(&handle, saved, prefs.hidden);
    thread::spawn(move || loop {
        let activated = windows::wait_for_launch(&wake);
        let app = handle.clone();
        if handle
            .run_on_main_thread(move || {
                if activated {
                    clients::second_launch(&app);
                }
                clients::tick(&app);
            })
            .is_err()
        {
            break;
        }
    });
    Ok(())
}

pub fn window_event(window: &Window, event: &WindowEvent) {
    let app = window.app_handle();
    let Some(d) = app.try_state::<Desktop>() else {
        return;
    };
    let id = window.label();
    match event {
        WindowEvent::CloseRequested { api, .. } => {
            api.prevent_close();
            if id == "panel" {
                panel::dismiss(app);
            } else if id == "chooser" {
                clients::hide_chooser(app, true);
            } else {
                panel::close_client(app, id);
            }
        }
        WindowEvent::Focused(true) => {
            let mut s = d.state.lock().unwrap();
            if s.clients.contains_key(id) {
                s.last = Some(id.into());
                drop(s);
                tray::stop_flash(app, id, None);
                eval(app, id, "poll(0)");
            }
        }
        WindowEvent::Destroyed => {
            let mut s = d.state.lock().unwrap();
            if !s.exiting && s.clients.remove(id).is_some() {
                drop(s);
                save_layout(app);
                refresh(app);
            }
        }
        _ => {}
    }
}

#[tauri::command]
pub fn desktop_list(window: WebviewWindow) -> Value {
    window.state::<Desktop>().state.lock().unwrap().list()
}
#[tauri::command]
pub fn desktop_connect(window: WebviewWindow, origin: Option<String>) -> Result<(), String> {
    if let Some(url) = &origin {
        windows::validate_origin(url).map_err(|e| e.to_string())?;
    }
    clients::chooser(window.app_handle(), Some(window.label().into()), origin);
    Ok(())
}
#[tauri::command]
pub fn desktop_open(
    window: WebviewWindow,
    origin: String,
    mode: String,
    id: Option<String>,
) -> Result<(), String> {
    clients::navigate(
        window.app_handle(),
        Some(window.label().into()),
        &origin,
        &mode,
        id,
    )
}
#[tauri::command]
pub fn desktop_context(
    window: WebviewWindow,
    workspace: String,
    dirty: bool,
    session: Option<String>,
) {
    let d = window.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let Some(c) = s.clients.get_mut(window.label()) else {
        return;
    };
    c.session = session.filter(|sid| !sid.is_empty() && sid.len() <= 256);
    let dirty_changed = dirty != c.dirty;
    c.dirty = dirty;
    let name: String = workspace
        .chars()
        .filter(|c| !c.is_control())
        .take(80)
        .collect();
    if name == c.workspace {
        drop(s);
        if dirty_changed {
            panel::update(window.app_handle());
        }
        return;
    }
    c.workspace = name;
    let title = c.title();
    drop(s);
    let _ = window.set_title(&title);
    if dirty_changed {
        panel::update(window.app_handle());
    }
    refresh(window.app_handle());
}
#[tauri::command]
pub fn chooser_state(app: AppHandle) -> Value {
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let mut list = s.list();
    list["source"] = json!(s.source);
    list["prefill"] = json!(s.prefill);
    list["busy"] = json!(s.exiting || s.view != View::Closed);
    list["localState"] = json!(s.local);
    list["localError"] = json!(s.local_error);
    list["port"] = json!(s.port);
    list
}
#[tauri::command]
pub fn chooser_action(
    app: AppHandle,
    action: String,
    origin: Option<String>,
    name: Option<String>,
    id: Option<String>,
) -> Result<(), String> {
    let d = app.state::<Desktop>();
    match action.as_str() {
        "cancel" => clients::hide_chooser(&app, true),
        "logs" => {
            let logs = d.installation.settings_dir().join("logs");
            std::fs::create_dir_all(&logs).map_err(|e| e.to_string())?;
            let home = std::env::var_os("SystemRoot").ok_or("无法找到 Windows 目录。")?;
            std::process::Command::new(PathBuf::from(home).join("explorer.exe"))
                .arg(logs)
                .spawn()
                .map_err(|e| e.to_string())?;
        }
        "stop" | "restart" => {
            if d.state.lock().unwrap().local != Local::Running {
                return Err("本地服务尚未启动。".into());
            }
            panel::request(
                &app,
                Intent {
                    action: if action == "stop" {
                        Action::Stop
                    } else {
                        Action::Restart
                    },
                    ..Default::default()
                },
                false,
            );
        }
        "new" | "replace" | "focus" | "save" | "remove" => {
            let origin = origin.ok_or("缺少服务器地址")?;
            let mut s = d.state.lock().unwrap();
            if s.view != View::Closed || s.exiting {
                return Err("请先完成当前桌面操作。".into());
            }
            if !origin.is_empty() && action != "focus" {
                s.edit_server(
                    d.installation.settings_dir(),
                    &origin,
                    name.as_deref(),
                    action == "remove",
                )?;
            }
            let source = s.source.clone();
            drop(s);
            if action == "save" || action == "remove" {
                clients::retitle(&app);
                refresh(&app);
            } else {
                clients::navigate(&app, source, &origin, &action, id)?;
                clients::hide_chooser(&app, false);
            }
        }
        _ => return Err("未知的窗口操作。".into()),
    }
    Ok(())
}

#[tauri::command]
pub fn desktop_status(
    window: WebviewWindow,
    mut status: Status,
    request: u32,
    stop_failed: bool,
) -> bool {
    let app = window.app_handle();
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let checked = request != 0
        && s.request == request
        && s.checking.as_deref() == Some(window.label())
        && s.view == View::Checking;
    let enabled = s.prefs.notices;
    if request != 0 && !checked {
        return enabled;
    }
    let Some(c) = s.clients.get(window.label()) else {
        return false;
    };
    let local = c.server.origin.is_empty();
    let server = c.server.id.clone();
    if !local {
        status.local = false;
    }
    // A failed exit check must require confirmation even during the grace period.
    if checked && status.service == Service::Offline {
        drop(s);
        panel::checked(app, request, Status::default());
        return enabled;
    }
    let now = Instant::now();
    let previous = s
        .latest(&server)
        .map(|peer| peer.status)
        .unwrap_or_default();
    let mut disconnected = false;
    if status.service == Service::Offline {
        let outage = s
            .outages
            .entry(server.clone())
            .or_insert_with(|| attention::Outage::new(now, previous.service == Service::Online));
        match outage.failed(now) {
            attention::Failure::Retry => status = previous,
            attention::Failure::Offline => (),
            attention::Failure::Alert => disconnected = true,
        }
    } else {
        s.outages.remove(&server);
    }
    let c = s.clients.get_mut(window.label()).unwrap();
    let changed = previous != status || c.status != status;
    c.status = status;
    c.updated = now;
    drop(s);
    if checked {
        panel::checked(app, request, status);
    }
    if changed {
        refresh(app);
        panel::update(app);
    }
    if disconnected {
        // Outage already limits this to one notification across all windows.
        tray::notice(app, window.label(), "disconnect", 0, None, None);
    }
    if stop_failed && local {
        crate::report(
            "未能确认停止计算机操作，请在目标设备按 Ctrl+Alt+F11。请检查登录状态和服务连接。",
        );
    }
    enabled
}
#[tauri::command]
pub fn desktop_downloads(
    window: WebviewWindow,
    count: u32,
    percent: Option<u8>,
    received: u64,
    total: Option<u64>,
) {
    let app = window.app_handle();
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let Some(c) = s.clients.get_mut(window.label()) else {
        return;
    };
    let changed = c.downloads.count != count;
    c.downloads = tray::Downloads {
        count,
        received,
        total: total.unwrap_or(0),
        percent,
    };
    let release = c.release && !c.dirty && count == 0 && c.saved.hidden;
    drop(s);
    if release {
        clients::retire(app, window.label(), false);
    }
    if changed {
        tray::refresh(app);
        panel::update(app);
    } else {
        tray::tooltip(app);
    }
}
#[tauri::command]
pub fn desktop_open_link(url: String) -> Result<(), String> {
    windows::open_web_link(&url).map_err(|e| e.to_string())
}
#[tauri::command]
pub fn desktop_settings(app: AppHandle) {
    panel::settings(&app);
}
#[tauri::command]
pub fn desktop_notice(
    window: WebviewWindow,
    kind: String,
    id: u32,
    event_key: Option<String>,
    session: Option<String>,
) -> bool {
    if kind == "clear" {
        tray::stop_flash(window.app_handle(), window.label(), Some(id));
        return false;
    }
    tray::notice(
        window.app_handle(),
        window.label(),
        &kind,
        id,
        event_key,
        session.as_deref(),
    )
}
#[tauri::command]
pub fn panel_state(app: AppHandle) -> Value {
    panel::snapshot(&app)
}
#[tauri::command]
pub fn panel_action(
    app: AppHandle,
    action: String,
    remember: Option<bool>,
    prefs: Option<Preferences>,
) -> Result<(), String> {
    panel::submit(&app, &action, remember.unwrap_or(false), prefs)
}
