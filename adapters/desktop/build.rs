use std::path::Path;

fn main() {
    let client = Path::new("../web/frontend/dist-standalone");
    println!("cargo:rerun-if-changed={}", client.display());
    let chooser = Path::new("../web/frontend/dist-chooser");
    println!("cargo:rerun-if-changed={}", chooser.display());
    assert!(
        chooser.join("chooser.js").is_file() && chooser.join("chooser.css").is_file(),
        "Run npm run build:chooser in adapters/web/frontend before building Desktop"
    );
    println!("cargo:rerun-if-changed=panel");
    println!("cargo:rerun-if-changed=permissions/desktop.toml");
    println!("cargo:rerun-if-changed=tauri.conf.json");
    assert!(
        client.join("index.html").is_file(),
        "Run npm run build:standalone in adapters/web/frontend before building Desktop"
    );
    // Both trees are embedded at the root. Only the native panel may provide
    // the assets used by the privileged desktop-controls window.
    for name in [
        "desktop.html",
        "panel.css",
        "panel.js",
        "chooser.html",
        "chooser.js",
        "chooser.css",
    ] {
        assert!(
            !client.join(name).exists(),
            "Reserved desktop asset: {name}"
        );
    }
    tauri_build::build()
}
