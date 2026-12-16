use super::*;
use crate::windows::{register_notifications, APP_ID};
use tauri::{
    image::Image,
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
};
use tauri_winrt_notification::Toast;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    FlashWindowEx, GetForegroundWindow, FLASHWINFO, FLASHW_STOP, FLASHW_TIMERNOFG, FLASHW_TRAY,
};

#[derive(Clone, Copy, Default, PartialEq)]
pub(super) struct Downloads {
    pub count: u32,
    pub received: u64,
    pub total: u64,
    pub percent: Option<u8>,
}

fn progress(items: impl Iterator<Item = Downloads>) -> (u64, String) {
    let mut count = 0u64;
    let mut received = 0u128;
    let mut total = 0u128;
    let mut known = true;
    for item in items.filter(|d| d.count > 0) {
        count += u64::from(item.count);
        received += u128::from(item.received);
        total += u128::from(item.total);
        known &= item.total > 0 && item.percent.is_some();
    }
    let text = if known && total > 0 {
        format!("{}%", (received * 100 / total).min(99))
    } else {
        format!("已接收 {} KB", received / 1024)
    };
    (count, text)
}

pub(super) fn install(app: &App) -> tauri::Result<()> {
    let icon = app
        .default_window_icon()
        .ok_or_else(|| std::io::Error::other("未找到应用图标"))?;
    TrayIconBuilder::with_id("clonoth")
        .icon(icon.clone())
        .tooltip("Clonoth")
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if matches!(
                event,
                TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                }
            ) {
                clients::restore(tray.app_handle());
            }
        })
        .on_menu_event(|app, event| {
            let key = event.id.as_ref();
            match key {
                "choose" => clients::chooser(app, None, None),
                "local" => {
                    if let Err(err) = clients::navigate(app, None, "", "new", None) {
                        crate::report(&err)
                    }
                }
                "stop-local" => panel::request(
                    app,
                    Intent {
                        action: Action::Stop,
                        ..Default::default()
                    },
                    false,
                ),
                "stop-cu" => {
                    let id = app
                        .state::<Desktop>()
                        .state
                        .lock()
                        .unwrap()
                        .latest("local")
                        .map(|c| c.saved.id.clone());
                    if let Some(id) = id {
                        eval(app, &id, "stop()");
                    }
                }
                "settings" => panel::settings(app),
                "exit" => panel::request(app, Intent::default(), false),
                _ => {
                    if let Some(id) = key.strip_prefix("focus:") {
                        clients::focus(app, id);
                    }
                }
            }
        })
        .build(app)?;
    refresh(app.handle());
    Ok(())
}

fn label(s: Status) -> String {
    match s.service {
        Service::Unknown => "正在连接…".into(),
        Service::Locked => "未登录".into(),
        Service::Offline => "服务未连接".into(),
        Service::Online => format!(
            "{} 个任务 · {} 项待审批{}",
            s.tasks,
            s.approvals,
            if s.granted {
                " · 已授权计算机操作"
            } else {
                ""
            }
        ),
    }
}

// One service summary per endpoint, one focus action per window. Build the native
// menu only after releasing the lock, since Win32 can re-enter the event handler.
fn menu(app: &AppHandle) -> tauri::Result<()> {
    let Some(icon) = app.tray_by_id("clonoth") else {
        return Ok(());
    };
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let mut rows = Vec::new();
    let mut priority = 0;
    for server in &s.servers {
        if let Some(client) = s.latest(&server.id) {
            let status = client.status;
            priority = priority.max(if status.granted || status.approvals > 0 {
                3
            } else if status.service == Service::Offline {
                2
            } else if status.tasks > 0 {
                1
            } else {
                0
            });
            rows.push((
                format!("summary:{}", server.id),
                format!("{} · {}", server.name, label(status)),
                false,
            ));
            for c in s
                .clients
                .values()
                .filter(|c| c.ready && c.server.id == server.id)
            {
                let progress = if c.downloads.count > 0 {
                    format!(" · 正在下载 {} 个文件", c.downloads.count)
                } else {
                    String::new()
                };
                rows.push((
                    format!("focus:{}", c.saved.id),
                    format!(
                        "    {}{}{progress}",
                        c.title(),
                        if c.saved.hidden { "（后台）" } else { "" }
                    ),
                    true,
                ));
            }
        }
    }
    let local = s.local;
    let status = s.local_status();
    let badges = s.prefs.badges;
    drop(s);
    let menu = Menu::new(app)?;
    let item = |id: &str, text: &str, enabled| -> tauri::Result<()> {
        let safe = text
            .chars()
            .take(110)
            .collect::<String>()
            .replace('&', "&&");
        menu.append(&MenuItem::with_id(app, id, safe, enabled, None::<&str>)?)
    };
    item("choose", "新建窗口 / 管理连接…", true)?;
    if !rows.is_empty() {
        menu.append(&PredefinedMenuItem::separator(app)?)?;
    }
    for (id, text, enabled) in rows {
        item(&id, &text, enabled)?;
    }
    menu.append(&PredefinedMenuItem::separator(app)?)?;
    item(
        "local",
        match local {
            Local::Running => "打开本地窗口",
            Local::Starting => "本地服务启动中…",
            Local::Stopping => "本地服务停止中…",
            _ => "启动本地服务",
        },
        !matches!(local, Local::Starting | Local::Stopping),
    )?;
    item("stop-local", "停止本地服务…", local == Local::Running)?;
    item(
        "stop-cu",
        "停止本机计算机操作",
        local == Local::Running && (status.local || status.granted),
    )?;
    item("settings", "桌面设置…", true)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;
    item("exit", "退出 Clonoth", true)?;
    icon.set_menu(Some(menu))?;
    if let Some(image) = app.default_window_icon() {
        let color = match priority {
            3 => Some([254, 175, 44]),
            2 => Some([196, 68, 54]),
            1 => Some([239, 235, 224]),
            _ => None,
        };
        icon.set_icon(Some(if let Some(rgb) = color.filter(|_| badges) {
            badge(image, rgb)
        } else {
            image.clone()
        }))?;
    }
    Ok(())
}
pub(super) fn refresh(app: &AppHandle) {
    if let Err(e) = menu(app) {
        eprintln!("更新托盘失败。{e}");
    }
    tooltip(app);
}

pub(super) fn tooltip(app: &AppHandle) {
    let Some(icon) = app.tray_by_id("clonoth") else {
        return;
    };
    let d = app.state::<Desktop>();
    let s = d.state.lock().unwrap();
    let mut statuses = Vec::new();
    for server in &s.servers {
        if let Some(c) = s.latest(&server.id) {
            statuses.push(format!(
                "{} · {}",
                server.name.chars().take(18).collect::<String>(),
                label(c.status)
            ));
        }
    }
    let (count, progress) = progress(s.clients.values().map(|c| c.downloads));
    drop(s);
    let mut text = "Clonoth".to_owned();
    if count > 0 {
        text.push_str(&format!("\n正在下载 {count} 个文件 · {progress}"));
    }
    for (index, line) in statuses.iter().enumerate() {
        if text.encode_utf16().count() + line.encode_utf16().count() > 114 {
            text.push_str(&format!("\n另有 {} 个连接", statuses.len() - index));
            break;
        }
        text.push('\n');
        text.push_str(line);
    }
    let _ = icon.set_tooltip(Some(text));
}

fn badge(icon: &Image<'_>, rgb: [u8; 3]) -> Image<'static> {
    let (w, h) = (icon.width(), icon.height());
    let mut pixels = icon.rgba().to_vec();
    let r = w.min(h) as f32 * 0.23;
    for (i, px) in pixels.chunks_exact_mut(4).enumerate() {
        let dx = (w - i as u32 % w) as f32 - r;
        let dy = (h - i as u32 / w) as f32 - r;
        let distance = dx * dx + dy * dy;
        if distance <= r * r {
            let [a, b, c] = if distance < (r - 1.).powi(2) {
                rgb
            } else {
                [37, 37, 37]
            };
            px.copy_from_slice(&[a, b, c, 255]);
        }
    }
    Image::new_owned(pixels, w, h)
}

fn flash_taskbar(w: &WebviewWindow, flash: Option<attention::Flash>) {
    let Ok(hwnd) = w.hwnd() else { return };
    let (flags, count) = match flash {
        Some(attention::Flash::Brief(count)) => (FLASHW_TRAY, count),
        Some(attention::Flash::UntilFocus) => (FLASHW_TRAY | FLASHW_TIMERNOFG, u32::MAX),
        None => (FLASHW_STOP, 0),
    };
    // FlashWindowEx returns the previous active state, not a success flag.
    unsafe {
        FlashWindowEx(&FLASHWINFO {
            cbSize: std::mem::size_of::<FLASHWINFO>() as u32,
            hwnd: hwnd.0,
            dwFlags: flags,
            uCount: count,
            dwTimeout: 0,
        });
    }
}

pub(super) fn stop_flash(app: &AppHandle, source: &str, id: Option<u32>) {
    let stop = app
        .state::<Desktop>()
        .state
        .lock()
        .unwrap()
        .clients
        .get_mut(source)
        .is_some_and(|client| client.attention.clear(id));
    if stop {
        if let Some(w) = app.get_webview_window(source) {
            flash_taskbar(&w, None);
        }
    }
}

pub(super) fn notice(
    app: &AppHandle,
    source: &str,
    kind: &str,
    id: u32,
    event: Option<String>,
    session: Option<&str>,
) -> bool {
    let Some((text, pattern)) = attention::alert(kind) else {
        return false;
    };
    let Some(w) = app.get_webview_window(source) else {
        return false;
    };
    let visible = w.is_visible().unwrap_or(false);
    if visible
        && w.hwnd()
            .is_ok_and(|h| h.0 == unsafe { GetForegroundWindow() })
    {
        return false;
    }
    let d = app.state::<Desktop>();
    let mut s = d.state.lock().unwrap();
    let flash = visible && s.prefs.taskbar_flash;
    let toast = s.prefs.notices;
    if s.exiting || !(flash || toast) {
        return false;
    }
    let Some(c) = s.clients.get(source) else {
        return false;
    };
    let server = c.server.id.clone();
    // Each window receives the same stream. A hidden copy must not consume
    // the event before a window with a taskbar button can handle it.
    if session.is_some() || !visible {
        let peers = s
            .clients
            .values()
            .filter(|peer| {
                peer.ready
                    && peer.server.id == server
                    && !peer.saved.hidden
                    && !matches!(peer.status.service, Service::Locked | Service::Offline)
            })
            .map(|peer| (peer.saved.id.as_str(), peer.session.as_deref()));
        if !attention::should_handle(peers, source, visible, session, s.last.as_deref()) {
            return false;
        }
    }
    if let Some(event) = event.filter(|e| !e.is_empty() && e.len() < 256) {
        let key = (server.clone(), event);
        if s.notices.contains(&key) {
            return false;
        }
        if s.notices.len() >= 256 {
            s.notices.pop_front();
        }
        s.notices.push_back(key);
    }
    let start = flash
        && s.clients
            .get_mut(source)
            .is_some_and(|client| client.attention.start(id, pattern));
    drop(s);
    if start {
        flash_taskbar(&w, Some(pattern));
    }
    if !toast || register_notifications().is_err() {
        return flash;
    }
    let handle = app.clone();
    let target = source.to_owned();
    Toast::new(APP_ID)
        .title("Clonoth")
        .text1(text)
        .on_activated(move |_| {
            let app = handle.clone();
            let target = target.clone();
            let server = server.clone();
            let _ = handle.run_on_main_thread(move || {
                if clients::focus(&app, &target) {
                    if id != 0 {
                        eval(&app, &target, &format!("activate({id})"));
                    }
                } else {
                    let other = app
                        .state::<Desktop>()
                        .state
                        .lock()
                        .unwrap()
                        .latest(&server)
                        .map(|c| c.saved.id.clone());
                    if let Some(other) = other {
                        clients::focus(&app, &other);
                    } else {
                        clients::chooser(&app, None, None);
                    }
                }
            });
            Ok(())
        })
        .show()
        .is_ok()
        || flash
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn weighted_progress_and_unknown_lengths() {
        let first = Downloads {
            count: 1,
            received: 50,
            total: 100,
            percent: Some(50),
        };
        let other = Downloads {
            count: 1,
            received: 150,
            total: 900,
            percent: Some(16),
        };
        assert_eq!(progress([first, other].into_iter()), (2, "20%".to_string()));
        let unknown = Downloads {
            count: 1,
            received: 2048,
            ..Default::default()
        };
        assert_eq!(
            progress([first, unknown].into_iter()),
            (2, "已接收 2 KB".to_string())
        );
    }
}
