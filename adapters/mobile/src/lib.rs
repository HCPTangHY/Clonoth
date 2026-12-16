use tauri::{WebviewUrl, WebviewWindowBuilder};

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .setup(|app| {
            WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .use_https_scheme(false)
                .on_navigation(|url| {
                    url.origin().ascii_serialization() == "http://tauri.localhost"
                        && matches!(url.path(), "/" | "/index.html")
                })
                .initialization_script("window.__CLONOTH_ANDROID__ = true;")
                .build()?;
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("Clonoth Android startup failed");
}
