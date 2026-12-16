//! The private panel owns all destructive confirmations. Count only the windows
//! affected by the pending action and consult a local renderer for local work.
use super::*;

fn affected(s: &State) -> (u64, usize) {
    s.clients
        .values()
        .filter(|c| match s.intent.action {
            Action::Stop | Action::Restart => c.server.origin.is_empty(),
            Action::Close | Action::Replace => s.intent.target.as_ref() == Some(&c.saved.id),
            Action::Exit => true,
        })
        .fold((0, 0), |(count, dirty), c| {
            (
                count + u64::from(c.downloads.count),
                dirty + usize::from(c.dirty),
            )
        })
}

pub(super) fn snapshot(app: &AppHandle) -> Value {
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let (downloads, dirty) = affected(&s);
    json!({
        "view": s.view, "prefs": s.prefs, "status": s.local_status(),
        "localRunning": matches!(s.local, Local::Running | Local::Starting),
        "downloads": downloads, "dirty": dirty, "action": s.intent.action,
        "destination": s.intent.destination,
        "canHide": matches!(s.intent.action, Action::Close | Action::Exit),
    })
}

pub(super) fn bring_forward(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("panel") {
        show(&w);
    }
}
fn present(app: &AppHandle, view: View) {
    app.state::<Desktop>().state.lock().unwrap().view = view;
    if let Some(w) = app.get_webview_window("panel") {
        let height = match view {
            View::Settings => 612.,
            View::Choice => 400.,
            View::Confirm => 356.,
            _ => 272.,
        };
        let _ = w.set_size(tauri::LogicalSize::new(520., height));
        let _ = w.center();
        let _ = w.eval("window.refreshPanel?.()");
        show(&w);
    }
}
pub(super) fn settings(app: &AppHandle) {
    if app.state::<Desktop>().state.lock().unwrap().view == View::Closed {
        present(app, View::Settings);
    } else {
        bring_forward(app);
    }
}
pub(super) fn update(app: &AppHandle) {
    if matches!(
        app.state::<Desktop>().state.lock().unwrap().view,
        View::Confirm | View::Choice
    ) {
        if let Some(w) = app.get_webview_window("panel") {
            let _ = w.eval("window.refreshPanel?.(true)");
        }
    }
}
pub(super) fn dismiss(app: &AppHandle) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    s.view = View::Closed;
    s.intent = Intent::default();
    s.checking = None;
    s.remember_exit = false;
    drop(s);
    if let Some(w) = app.get_webview_window("panel") {
        let _ = w.hide();
    }
    if let Some(w) = app
        .get_webview_window("chooser")
        .filter(|w| w.is_visible().unwrap_or(false))
    {
        let _ = w.eval("window.refreshChooser?.()");
    }
}

pub(super) fn close_client(app: &AppHandle, id: &str) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    if s.view != View::Closed {
        drop(s);
        bring_forward(app);
        return;
    }
    let Some(c) = s.clients.get(id) else { return };
    let last = !s
        .clients
        .values()
        .any(|other| other.saved.id != id && !other.saved.hidden && other.ready);
    let close = s.prefs.close;
    let guard = c.dirty || c.downloads.count > 0;
    let intent = Intent {
        action: if last { Action::Exit } else { Action::Close },
        target: Some(id.into()),
        destination: None,
    };
    if last && close == Close::Ask {
        s.intent = intent;
        drop(s);
        present(app, View::Choice);
        return;
    }
    drop(s);
    if last && close == Close::Tray {
        clients::hide(app, id, false);
    } else if last || guard {
        request(app, intent, false);
    } else {
        clients::retire(app, id, false);
    }
}

pub(super) fn request(app: &AppHandle, intent: Intent, remember: bool) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    if !matches!(s.view, View::Closed | View::Choice) || s.exiting {
        drop(s);
        bring_forward(app);
        return;
    }
    s.remember_exit = remember;
    s.intent = intent;
    let local_check = s.local == Local::Running
        && (matches!(s.intent.action, Action::Stop | Action::Restart)
            || (s.intent.action == Action::Exit && s.prefs.protect));
    let target = if local_check {
        s.latest("local").map(|c| c.saved.id.clone())
    } else {
        None
    };
    let Some(target) = target else {
        let confirm = local_check
            || s.local == Local::Starting
            || s.intent.action != Action::Exit
            || affected(&s) != (0, 0);
        drop(s);
        if confirm {
            present(app, View::Confirm);
        } else if let Err(e) = commit(app) {
            crate::report(&e);
            dismiss(app);
        }
        return;
    };
    s.request = s.request.wrapping_add(1).max(1);
    let request = s.request;
    s.checking = Some(target.clone());
    drop(s);
    present(app, View::Checking);
    eval(app, &target, &format!("poll({request})"));
    let handle = app.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_secs(3));
        let app = handle.clone();
        let _ = handle.run_on_main_thread(move || checked(&app, request, Status::default()));
    });
}

pub(super) fn checked(app: &AppHandle, request: u32, status: Status) {
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    if s.view != View::Checking || s.request != request {
        return;
    }
    if let Some(id) = s.checking.take() {
        if let Some(c) = s.clients.get_mut(&id) {
            c.status = status;
            c.updated = Instant::now();
        }
    }
    let confirm =
        s.intent.action != Action::Exit || affected(&s) != (0, 0) || status.needs_confirmation();
    drop(s);
    if confirm {
        present(app, View::Confirm);
    } else if let Err(e) = commit(app) {
        crate::report(&e);
        dismiss(app);
    }
}

fn save(d: &Desktop, next: Preferences) -> Result<(), String> {
    let mut s = d.state.lock().unwrap();
    d.installation
        .save(s.prefs, next)
        .map_err(|e| format!("无法保存桌面设置。{e}"))?;
    s.prefs = next;
    Ok(())
}
fn commit(app: &AppHandle) -> Result<(), String> {
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let intent = s.intent.clone();
    let remember = s.remember_exit;
    let mut prefs = s.prefs;
    drop(s);
    if remember && intent.action == Action::Exit {
        prefs.close = Close::Exit;
        save(&d, prefs)?;
    }
    dismiss(app);
    match intent.action {
        Action::Close => clients::retire(app, &intent.target.ok_or("窗口已关闭")?, false),
        Action::Replace => clients::replace(
            app,
            &intent.target.ok_or("窗口已关闭")?,
            &intent.destination.ok_or("请选择服务器")?,
        ),
        Action::Stop | Action::Restart => clients::stop(app, intent.action == Action::Restart),
        Action::Exit => {
            clients::capture_all(app);
            d.state.lock().unwrap().exiting = true;
            app.exit(0);
        }
    }
    Ok(())
}
pub(super) fn submit(
    app: &AppHandle,
    action: &str,
    remember: bool,
    prefs: Option<Preferences>,
) -> Result<(), String> {
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let view = s.view;
    let intent = s.intent.clone();
    let mut before = s.prefs;
    drop(s);
    match (view, action) {
        (_, "cancel") => dismiss(app),
        (View::Choice | View::Confirm, "tray")
            if matches!(intent.action, Action::Exit | Action::Close) =>
        {
            if view == View::Choice && remember {
                before.close = Close::Tray;
                save(&d, before)?;
            }
            if intent.action == Action::Close {
                clients::hide(app, &intent.target.ok_or("缺少窗口")?, true);
            } else {
                let ids: Vec<_> = d.state.lock().unwrap().clients.keys().cloned().collect();
                for id in ids {
                    clients::hide(app, &id, false);
                }
                clients::hide_chooser(app, false);
            }
            dismiss(app);
        }
        (View::Choice, "exit") => request(app, intent, remember),
        (View::Confirm, "confirm") => commit(app)?,
        (View::Settings, "save") => {
            let next = prefs.ok_or("缺少设置")?;
            if next.notices {
                windows::register_notifications().map_err(|e| e.to_string())?;
            }
            save(&d, next)?;
            let ids: Vec<_> = d.state.lock().unwrap().clients.keys().cloned().collect();
            for id in ids {
                if !next.taskbar_flash {
                    tray::stop_flash(app, &id, None);
                }
                eval(app, &id, &format!("configure({})", next.notices));
            }
            dismiss(app);
            refresh(app);
        }
        _ => return Err("窗口状态已改变，请重新操作。".into()),
    }
    Ok(())
}
