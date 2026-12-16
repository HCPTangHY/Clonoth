#![windows_subsystem = "windows"]

use std::{
    env, io,
    ptr::null_mut,
    sync::{Arc, Mutex},
};
use tauri::RunEvent;
use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};

mod backend;
mod desktop;
mod windows;

fn report(message: &str) {
    let text: Vec<u16> = message.encode_utf16().chain([0]).collect();
    unsafe {
        MessageBoxW(
            null_mut(),
            text.as_ptr(),
            windows_sys::core::w!("Clonoth"),
            MB_OK | MB_ICONERROR,
        );
    }
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let exe = env::current_exe()?;
    let root = exe
        .parent()
        .ok_or_else(|| io::Error::other("找不到应用目录"))?
        .to_owned();
    let installation = windows::Installation::new(&root)?;
    let Some(wake) = installation.acquire()? else {
        return Ok(());
    };
    let backend = Arc::new(Mutex::new(None));
    let service = Arc::clone(&backend);
    let app = tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            desktop::desktop_status,
            desktop::desktop_downloads,
            desktop::desktop_open_link,
            desktop::desktop_notice,
            desktop::desktop_settings,
            desktop::desktop_connect,
            desktop::desktop_list,
            desktop::desktop_open,
            desktop::desktop_context,
            desktop::chooser_state,
            desktop::chooser_action,
            desktop::panel_state,
            desktop::panel_action
        ])
        .on_window_event(desktop::window_event)
        .setup(move |app| desktop::install(app, installation, root, service, wake))
        .build(tauri::generate_context!())?;
    app.run(move |_, event| {
        if let RunEvent::Exit = event {
            // The process tree belongs to this installation, never to an individual window.
            let mut service = backend.lock().unwrap();
            drop(service.take());
        }
    });
    Ok(())
}

#[cfg(test)]
#[test]
fn embedded_web_and_settings_have_disjoint_entries() {
    let context: tauri::Context<tauri::Wry> = tauri::generate_context!();
    let assets = context.assets();
    for (name, marker) in [
        ("index.html", "id=\"root\""),
        ("desktop.html", "panel.js"),
        ("chooser.html", "chooser.js"),
    ] {
        let data = assets.get(&name.into()).expect("missing HTML entry");
        let html = std::str::from_utf8(&data).unwrap();
        assert!(html.contains(marker), "wrong page for {name}");
        for file in html
            .split('"')
            .filter(|v| v.ends_with(".js") || v.ends_with(".css"))
        {
            assert!(
                assets.get(&file.into()).is_some_and(|s| !s.is_empty()),
                "missing {file}"
            );
        }
    }
}

fn main() {
    if let Err(err) = run() {
        report(&err.to_string());
    }
}
