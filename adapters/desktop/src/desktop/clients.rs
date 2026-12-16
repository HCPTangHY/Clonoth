//! Dynamic Windows WebViews must be built off the UI thread. Never hold the state lock
//! across a WebView call: the UI thread may be dispatching a close or focus event.
use super::*;

pub(super) fn chooser(app: &AppHandle, source: Option<String>, prefill: Option<String>) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    if s.view != View::Closed {
        drop(s);
        panel::bring_forward(app);
        return;
    }
    s.source = source;
    s.prefill = prefill;
    drop(s);
    if let Some(w) = app.get_webview_window("chooser") {
        let _ = w.eval("window.refreshChooser?.()");
        show(&w);
    }
}

pub(super) fn hide_chooser(app: &AppHandle, user: bool) {
    if let Some(w) = app.get_webview_window("chooser") {
        let _ = w.hide();
    }
    if user {
        let d = app.state::<Desktop>();
        let s = d.state.lock().unwrap();
        if s.clients.is_empty() && !s.busy() && s.local != Local::Running {
            drop(s);
            panel::request(app, Intent::default(), false);
        }
    }
}

pub(super) fn second_launch(app: &AppHandle) {
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let visible = s.clients.values().any(|c| c.ready && !c.saved.hidden);
    drop(s);
    if visible {
        chooser(app, None, None);
    } else {
        restore(app);
    }
}

pub(super) fn restore(app: &AppHandle) {
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    if s.view != View::Closed {
        drop(s);
        panel::bring_forward(app);
        return;
    }
    let id = s
        .last
        .as_ref()
        .filter(|id| s.clients.contains_key(*id))
        .or_else(|| s.clients.keys().next())
        .cloned();
    drop(s);
    if let Some(id) = id {
        if focus(app, &id) {
            return;
        }
    }
    chooser(app, None, None);
}

pub(super) fn focus(app: &AppHandle, id: &str) -> bool {
    let Some(w) = app.get_webview_window(id) else {
        return false;
    };
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let Some(c) = s.clients.get_mut(id) else {
        return false;
    };
    c.saved.hidden = false;
    c.release = false;
    s.last = Some(id.into());
    drop(s);
    show(&w);
    save_layout(app);
    tray::refresh(app);
    true
}

fn capture(app: &AppHandle, id: &str) {
    if let Some(w) = app.get_webview_window(id) {
        if let Ok(Some(placement)) = geometry::remember(&w) {
            if let Some(c) = app
                .state::<Desktop>()
                .state
                .lock()
                .unwrap()
                .clients
                .get_mut(id)
            {
                c.saved.placement = Some(placement);
            }
        }
    }
}

pub(super) fn capture_all(app: &AppHandle) {
    let ids: Vec<_> = app
        .state::<Desktop>()
        .state
        .lock()
        .unwrap()
        .clients
        .keys()
        .cloned()
        .collect();
    for id in ids {
        capture(app, &id);
    }
    save_layout(app);
}

pub(super) fn hide(app: &AppHandle, id: &str, release: bool) {
    capture(app, id);
    if let Some(w) = app.get_webview_window(id) {
        if let Err(e) = w.hide() {
            crate::report(&e.to_string());
            return;
        }
        let _ = w.as_ref().hide();
        tray::stop_flash(app, id, None);
        if let Some(c) = app
            .state::<Desktop>()
            .state
            .lock()
            .unwrap()
            .clients
            .get_mut(id)
        {
            c.saved.hidden = true;
            c.release = release && !c.dirty;
        }
        save_layout(app);
        tray::refresh(app);
    }
}

pub(super) fn retire(app: &AppHandle, id: &str, force: bool) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let Some(c) = s.clients.get(id) else { return };
    // Retain a local event stream for status, exit checks and notifications.
    if !force
        && c.server.origin.is_empty()
        && s.local == Local::Running
        && !s
            .clients
            .values()
            .any(|v| v.saved.id != id && v.server.origin.is_empty() && v.ready)
    {
        let discard = c.dirty || c.downloads.count > 0;
        drop(s);
        hide(app, id, false);
        // A confirmed close must also discard the draft/abort the download when
        // the last local renderer is being kept for the service heartbeat.
        if discard {
            if let Some(w) = app.get_webview_window(id) {
                if let Err(err) = w.reload() {
                    crate::report(&err.to_string());
                }
            }
        }
        return;
    }
    if s.source.as_deref() == Some(id) {
        s.source = None;
    }
    let removed = s.clients.remove(id);
    drop(s);
    if let Some(w) = app.get_webview_window(id) {
        if let Err(error) = w.destroy() {
            if let Some(client) = removed {
                d.state.lock().unwrap().clients.insert(id.into(), client);
            }
            crate::report(&error.to_string());
        }
    }
    save_layout(app);
    refresh(app);
}

pub(super) fn retitle(app: &AppHandle) {
    let entries: Vec<_> = app
        .state::<Desktop>()
        .state
        .lock()
        .unwrap()
        .clients
        .iter()
        .map(|(id, c)| (id.clone(), c.title()))
        .collect();
    for (id, title) in entries {
        if let Some(w) = app.get_webview_window(&id) {
            let _ = w.set_title(&title);
            let _ = w.eval("window.dispatchEvent(new Event('clonoth:servers-changed'))");
        }
    }
}

pub(super) fn navigate(
    app: &AppHandle,
    source: Option<String>,
    origin: &str,
    mode: &str,
    id: Option<String>,
) -> Result<(), String> {
    windows::validate_origin(origin).map_err(|e| e.to_string())?;
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    if s.view != View::Closed || s.exiting {
        return Err("请先完成当前桌面操作。".into());
    }
    let server = s
        .servers
        .iter()
        .find(|server| server.origin == origin)
        .ok_or("请先在连接管理中添加服务器。")?
        .clone();
    if server.id == "local"
        && matches!(s.local, Local::Starting | Local::Stopping)
        && mode != "focus"
    {
        return Err("本地服务正在启动或停止，请稍后再试。".into());
    }
    match mode {
        "focus" => {
            let target = id
                .filter(|k| s.clients.get(k).is_some_and(|c| c.server.id == server.id))
                .ok_or("该窗口已关闭。")?;
            drop(s);
            if !focus(app, &target) {
                return Err("窗口尚未就绪。".into());
            }
        }
        "new" => {
            // Keep windows with unsent text intact if the previous backend failed.
            // Explicitly opening a new window never repurposes a hidden draft.
            let reuse = s
                .clients
                .values()
                .find(|c| {
                    s.local == Local::Running
                        && c.server.id == "local"
                        && server.id == "local"
                        && c.saved.hidden
                        && !c.dirty
                        && c.downloads.count == 0
                        && !c.release
                        && c.ready
                })
                .map(|c| c.saved.id.clone());
            drop(s);
            if let Some(id) = reuse {
                focus(app, &id);
            } else {
                spawn(app, Saved::new(&server), None, false);
            }
        }
        "replace" => {
            let id = source
                .filter(|k| s.clients.contains_key(k))
                .ok_or("原窗口已关闭。请在新窗口中打开。")?;
            drop(s);
            panel::request(
                app,
                Intent {
                    action: Action::Replace,
                    target: Some(id),
                    destination: Some(origin.into()),
                },
                false,
            );
        }
        _ => return Err("未知的连接操作。".into()),
    }
    Ok(())
}

pub(super) fn replace(app: &AppHandle, id: &str, origin: &str) {
    capture(app, id);
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let Some(server) = s.servers.iter().find(|v| v.origin == origin) else {
        return;
    };
    let Some(c) = s.clients.get(id) else { return };
    let mut saved = Saved::new(server);
    saved.placement = c.saved.placement.clone();
    drop(s);
    // Keep the original alive until the replacement WebView was successfully created.
    spawn(app, saved, Some(id.into()), false);
}

pub(super) fn restore_startup(app: &AppHandle, mut saved: Vec<Saved>, hidden: bool) {
    if saved.is_empty() {
        if !hidden {
            chooser(app, None, None);
        }
        return;
    }
    // An offline local service should never delay restoring remote windows.
    saved.sort_by_key(|slot| slot.server == "local");
    for slot in saved {
        spawn(app, slot, None, hidden);
    }
}

fn start_service(app: &AppHandle) -> Result<u16, String> {
    let d = app.state::<Desktop>();
    // Only worker threads take this lock with a blocking wait. Concurrent local launches
    // share the same readiness handshake and the same owned process.
    let mut owned = d.backend.lock().unwrap();
    {
        let mut s = d.state.lock().unwrap();
        if s.local == Local::Stopping || s.exiting {
            return Err("服务正在退出。".into());
        }
        if let (Some(_), Some(port)) = (&*owned, s.port) {
            return Ok(port);
        }
        s.local = Local::Starting;
        s.local_error = None;
    }
    let result = Backend::start(&d.root);
    let mut s = d.state.lock().unwrap();
    match result {
        Ok((backend, port)) => {
            *owned = Some(backend);
            s.port = Some(port);
            s.local = Local::Running;
            Ok(port)
        }
        Err(err) => {
            s.port = None;
            s.local = Local::Failed;
            s.local_error = Some(err.to_string());
            Err(err.to_string())
        }
    }
}

fn spawn(app: &AppHandle, slot: Saved, replace: Option<String>, minimized: bool) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let Some(server) = s.servers.iter().find(|v| v.id == slot.server).cloned() else {
        return;
    };
    if s.exiting || s.clients.contains_key(&slot.id) {
        return;
    }
    if server.origin.is_empty() && matches!(s.local, Local::Stopped | Local::Failed) {
        s.local = Local::Starting;
    }
    if !s.clients.values().any(|c| c.server.id == server.id) {
        s.outages.remove(&server.id);
    }
    s.clients.insert(
        slot.id.clone(),
        Client {
            saved: slot.clone(),
            server: server.clone(),
            ready: false,
            release: false,
            workspace: String::new(),
            session: None,
            attention: Default::default(),
            dirty: false,
            downloads: Default::default(),
            status: Status::default(),
            updated: Instant::now(),
            screen: None,
        },
    );
    drop(s);
    refresh(app);
    let handle = app.clone();
    thread::spawn(move || {
        let result = build(&handle, &slot, &server);
        let app = handle.clone();
        let _ = handle.run_on_main_thread(move || {
            let d = app.state::<Desktop>();
            let mut s = d.state.lock().unwrap();
            if s.exiting {
                return;
            }
            match result {
                Ok((w, screen)) => {
                    let Some(c) = s.clients.get_mut(&slot.id) else {
                        drop(s);
                        let _ = w.destroy();
                        return;
                    };
                    c.screen = screen;
                    c.ready = true;
                    c.saved.hidden = slot.hidden || minimized;
                    let visible = !c.saved.hidden;
                    drop(s);
                    if visible {
                        show(&w);
                    } else {
                        let _ = w.as_ref().hide();
                    }
                    if let Some(old) = replace {
                        retire(&app, &old, false);
                    }
                    eval(&app, &slot.id, "poll(0)");
                    save_layout(&app);
                }
                Err(error) => {
                    s.clients.remove(&slot.id);
                    drop(s);
                    chooser(&app, replace, Some(server.origin));
                    crate::report(&format!("无法打开窗口。{error}"));
                }
            }
            refresh(&app);
        });
    });
}

fn build(
    app: &AppHandle,
    slot: &Saved,
    server: &Server,
) -> Result<(WebviewWindow, Option<geometry::Screen>), String> {
    let local = server.origin.is_empty();
    let (url, origin) = if local {
        let port = start_service(app)?;
        let url = tauri::Url::parse(&format!("http://127.0.0.1:{port}/web/"))
            .map_err(|e| e.to_string())?;
        let origin = url.origin();
        (WebviewUrl::External(url), origin)
    } else {
        (
            WebviewUrl::App("index.html".into()),
            tauri::Url::parse("http://tauri.localhost")
                .unwrap()
                .origin(),
        )
    };
    let d = app.state::<Desktop>();
    let data = d.installation.settings_dir();
    let profile = if local {
        data.join("webview")
    } else {
        data.join("desktop-webviews").join(&server.id)
    };
    let script = include_str!("../desktop.js")
        .replace("__ORIGIN__", &origin.ascii_serialization())
        .replace("__WINDOW_ID__", &slot.id)
        .replace("__SERVER_JSON__", &json!(server.origin).to_string());
    let w = WebviewWindowBuilder::new(app, &slot.id, url)
        .initialization_script(script)
        .visible(false)
        .focused(false)
        .title(format!("{} — Clonoth", server.name))
        .prevent_overflow()
        .data_directory(profile)
        .disable_drag_drop_handler()
        .on_navigation(move |next| {
            next.origin() == origin
                && if local {
                    next.path().starts_with("/web/")
                } else {
                    matches!(next.path(), "/" | "/index.html")
                }
        })
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()
        .map_err(|e| e.to_string())?;
    let screen = geometry::initialize(&w, slot.placement.as_ref()).unwrap_or(None);
    Ok((w, screen))
}

pub(super) fn stop(app: &AppHandle, restart: bool) {
    capture_all(app);
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    if s.local != Local::Running {
        return;
    }
    s.local = Local::Stopping;
    s.port = None;
    let saved: Vec<_> = s
        .clients
        .values()
        .filter(|c| c.server.origin.is_empty())
        .map(|c| c.saved.clone())
        .collect();
    drop(s);
    for c in &saved {
        retire(app, &c.id, true);
    }
    let handle = app.clone();
    thread::spawn(move || {
        let d = handle.state::<Desktop>();
        let mut owned = d.backend.lock().unwrap();
        drop(owned.take());
        drop(owned);
        let app = handle.clone();
        let _ = handle.run_on_main_thread(move || {
            let d = app.state::<Desktop>();
            d.state.lock().unwrap().local = Local::Stopped;
            if restart {
                restore_startup(&app, saved, false);
            } else if d.state.lock().unwrap().clients.is_empty() {
                chooser(&app, None, None);
            }
            refresh(&app);
        });
    });
}

pub(super) fn tick(app: &AppHandle) {
    let d = app.state::<Desktop>();
    let crashed = if let Ok(mut service) = d.backend.try_lock() {
        if service.as_mut().is_some_and(|b| !b.running()) {
            drop(service.take());
            true
        } else {
            false
        }
    } else {
        false
    };
    let mut s = d.state.lock().unwrap();
    if crashed {
        s.local = Local::Failed;
        s.port = None;
        s.local_error = Some("本地进程已退出，请重新打开本地服务。".into());
    }
    let mut changed = crashed;
    let mut poll = BTreeMap::new();
    let mut recovery = Vec::new();
    let mut screens = Vec::new();
    for (id, c) in &mut s.clients {
        if !c.ready {
            continue;
        }
        // Poll one client per server. Probe its peers only if all reports went stale.
        let stale = c.updated.elapsed() > Duration::from_secs(18);
        // A suspended WebView cannot report. Probe again without counting an HTTP failure.
        if stale && c.status.service == Service::Online {
            c.status = Status::default();
            changed = true;
        }
        if !c.saved.hidden {
            screens.push((id.clone(), c.screen.take()));
        }
        if stale {
            recovery.push((c.server.id.clone(), id.clone()));
        } else {
            let current = poll
                .entry(c.server.id.clone())
                .or_insert((c.updated, id.clone()));
            if c.updated > current.0 {
                *current = (c.updated, id.clone());
            }
        }
    }
    drop(s);
    for (id, mut screen) in screens {
        if let Some(w) = app.get_webview_window(&id) {
            let _ = geometry::recheck(&w, &mut screen);
        }
        if let Some(c) = d.state.lock().unwrap().clients.get_mut(&id) {
            c.screen = screen;
        }
    }
    for (server, id) in recovery {
        if !poll.contains_key(&server) {
            eval(app, &id, "poll(0)");
        }
    }
    for (_, id) in poll.into_values() {
        eval(app, &id, "poll(0)");
    }
    if changed {
        refresh(app);
    }
}
