//! Windows integration for this portable installation. No administrator privileges.
use serde::{Deserialize, Serialize};
use std::{
    env, fs, io,
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
    path::{Path, PathBuf},
    ptr::null,
};
use windows_sys::Win32::{
    Foundation::{GetLastError, ERROR_ALREADY_EXISTS, WAIT_OBJECT_0},
    System::Threading::{CreateEventW, SetEvent, WaitForSingleObject},
};
use winreg::{enums::HKEY_CURRENT_USER, RegKey};

const RUN: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
pub const APP_ID: &str = "app.clonoth.desktop";

#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Close {
    #[default]
    Ask,
    Tray,
    Exit,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum StartupMode {
    #[default]
    Demand,
    Always,
    Manual,
}

#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(default, rename_all = "camelCase")]
pub struct Preferences {
    pub startup_mode: StartupMode,
    pub close: Close,
    pub hidden: bool,
    pub startup: bool,
    pub protect: bool,
    pub notices: bool,
    pub taskbar_flash: bool,
    pub badges: bool,
}
impl Default for Preferences {
    fn default() -> Self {
        Self {
            close: Close::Ask,
            startup_mode: StartupMode::Demand,
            hidden: false,
            startup: false,
            protect: true,
            notices: false,
            taskbar_flash: true,
            badges: true,
        }
    }
}

pub struct Installation {
    settings: PathBuf,
    id: String,
    command: String,
}

impl Installation {
    pub fn new(root: &Path) -> io::Result<Self> {
        // Keep different portable directories independent, even with identical app IDs.
        let path = root.canonicalize()?.to_string_lossy().to_lowercase();
        let hash = path.bytes().fold(0xcbf29ce484222325_u64, |n, b| {
            (n ^ b as u64).wrapping_mul(0x100000001b3)
        });
        Ok(Self {
            settings: root.join("app/data/desktop.json"),
            id: format!("Clonoth-{hash:016x}"),
            command: format!("\"{}\" --autostart", env::current_exe()?.display()),
        })
    }

    // Signal even while the first instance is waiting for Python. Keep desktop.lock
    // as the exclusive data lock (also protects against older versions).
    pub fn acquire(&self) -> io::Result<Option<OwnedHandle>> {
        let name: Vec<u16> = format!("Local\\{}-activate\0", self.id)
            .encode_utf16()
            .collect();
        let event = unsafe { CreateEventW(null(), 0, 0, name.as_ptr()) };
        if event.is_null() {
            return Err(io::Error::last_os_error());
        }
        let exists = unsafe { GetLastError() } == ERROR_ALREADY_EXISTS;
        let owned = unsafe { OwnedHandle::from_raw_handle(event) };
        if !exists {
            return Ok(Some(owned));
        }
        if !env::args_os().any(|s| s == "--autostart")
            && unsafe { SetEvent(owned.as_raw_handle()) } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(None)
    }

    pub fn settings_dir(&self) -> &Path {
        self.settings.parent().unwrap()
    }

    pub fn server(&self) -> io::Result<String> {
        let source = match fs::read(self.settings_dir().join("desktop-server.json")) {
            Ok(bytes) => bytes,
            Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(String::new()),
            Err(err) => return Err(err),
        };
        let origin: String = serde_json::from_slice(&source)?;
        validate_origin(&origin)?;
        Ok(origin)
    }

    #[cfg(test)]
    pub fn save_server(&self, origin: &str) -> io::Result<()> {
        validate_origin(origin)?;
        let dest = self.settings_dir().join("desktop-server.json");
        let pending = dest.with_extension("json.new");
        fs::write(&pending, serde_json::to_vec(origin)?)?;
        fs::rename(pending, dest)
    }

    pub fn load(&self) -> Preferences {
        let mut prefs: Preferences = fs::read(&self.settings)
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or_default();
        prefs.startup = RegKey::predef(HKEY_CURRENT_USER)
            .open_subkey(RUN)
            .and_then(|key| key.get_value::<String, _>(&self.id))
            .is_ok_and(|v| v == self.command);
        prefs
    }

    pub fn save(&self, old: Preferences, next: Preferences) -> io::Result<()> {
        let pending = self.settings.with_extension("json.new");
        fs::write(&pending, serde_json::to_vec_pretty(&next)?)?;
        if old.startup != next.startup {
            self.startup(next.startup)?;
        }
        if let Err(err) = fs::rename(&pending, &self.settings) {
            if old.startup != next.startup {
                let _ = self.startup(old.startup);
            }
            return Err(err);
        }
        Ok(())
    }

    fn startup(&self, enabled: bool) -> io::Result<()> {
        let (key, _) = RegKey::predef(HKEY_CURRENT_USER).create_subkey(RUN)?;
        if enabled {
            key.set_value(&self.id, &self.command)
        } else if key
            .get_value::<String, _>(&self.id)
            .is_ok_and(|v| v == self.command)
        {
            key.delete_value(&self.id)
        } else {
            Ok(())
        }
    }
}

// Store only canonical origins. No credentials, paths, queries or fragments.
// An empty selection refers to the managed Python backend.
pub fn validate_origin(value: &str) -> io::Result<()> {
    if value.is_empty() {
        return Ok(());
    }
    if let Ok(url) = tauri::Url::parse(value) {
        let loopback = matches!(url.host_str(), Some("127.0.0.1" | "[::1]"));
        if url.origin().ascii_serialization() == value
            && (url.scheme() == "https" || (url.scheme() == "http" && loopback))
        {
            return Ok(());
        }
    }
    Err(io::Error::new(
        io::ErrorKind::InvalidInput,
        "请使用 HTTPS 服务器地址，或本机回环地址。地址中不能包含路径、凭据或参数。",
    ))
}

pub fn open_web_link(value: &str) -> io::Result<()> {
    use windows_sys::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL};

    let url = tauri::Url::parse(value)
        .ok()
        .filter(|url| {
            matches!(url.scheme(), "http" | "https")
                && url.has_host()
                && url.username().is_empty()
                && url.password().is_none()
                && !value.chars().any(char::is_control)
        })
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "无效的网页链接"))?;
    let target: Vec<u16> = url.as_str().encode_utf16().chain([0]).collect();
    // Pass the canonical URL as a single document, without command-line arguments.
    let result = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            windows_sys::core::w!("open"),
            target.as_ptr(),
            null(),
            null(),
            SW_SHOWNORMAL,
        )
    };
    if result as isize <= 32 {
        return Err(io::Error::other("无法打开默认浏览器"));
    }
    Ok(())
}

pub fn wait_for_launch(event: &OwnedHandle) -> bool {
    unsafe { WaitForSingleObject(event.as_raw_handle(), 6000) == WAIT_OBJECT_0 }
}

pub fn register_notifications() -> io::Result<()> {
    let (key, _) = RegKey::predef(HKEY_CURRENT_USER)
        .create_subkey(format!(r"Software\Classes\AppUserModelId\{APP_ID}"))?;
    key.set_value("DisplayName", &"Clonoth")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_only_origins_and_the_local_selection() {
        for origin in [
            "",
            "https://example.org:8888",
            "http://127.0.0.1:8765",
            "http://[::1]:8765",
        ] {
            validate_origin(origin).unwrap();
        }
        for origin in [
            "http://example.org",
            "http://127.0.0.1.example.org",
            "https://u:p@example.org",
            "https://example.org/web/",
            "https://example.org?key=x",
            "https://example.org#tab",
            "file:///etc/hosts",
            "javascript:alert(1)",
            "https://localhost\n",
        ] {
            assert!(validate_origin(origin).is_err(), "{origin}");
        }
    }

    #[test]
    fn an_existing_copy_wakes_only_its_own_directory() {
        let root = env::temp_dir().join(format!("clonoth-check-{}", std::process::id()));
        fs::create_dir_all(root.join("app/data")).unwrap();
        let first = Installation::new(&root).unwrap();
        let other = Installation::new(&root.join("app")).unwrap();
        let event = first.acquire().unwrap().unwrap();
        let _other = other.acquire().unwrap().unwrap();
        assert!(first.acquire().unwrap().is_none());
        assert!(wait_for_launch(&event));
        drop(event);
        assert!(first.acquire().unwrap().is_some());
        assert_eq!(first.server().unwrap(), "");
        first.save_server("https://example.org").unwrap();
        assert!(first.save_server("http://example.org").is_err());
        assert_eq!(first.server().unwrap(), "https://example.org");
        first.save_server("").unwrap();
        assert_eq!(first.server().unwrap(), "");
        let initial = first.load();
        assert_eq!(initial.close, Close::Ask);
        assert!(initial.protect && !initial.hidden && !initial.startup && !initial.notices);
        assert!(initial.taskbar_flash);
        let legacy: Preferences = serde_json::from_str(r#"{"notices":true}"#).unwrap();
        assert!(legacy.taskbar_flash && legacy.notices);
        let next = Preferences {
            taskbar_flash: false,
            close: Close::Tray,
            hidden: true,
            ..initial
        };
        first.save(initial, next).unwrap();
        assert_eq!(first.load().close, Close::Tray);
        assert!(first.load().hidden);
        assert!(!first.load().taskbar_flash);
        first.save(next, initial).unwrap();
        assert_eq!(first.load().close, Close::Ask);
        fs::write(&first.settings, b"{").unwrap();
        assert_eq!(first.load().close, Close::Ask);
        fs::remove_dir_all(root).unwrap();
    }
}
