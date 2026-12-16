//! Persistent connection metadata. Credentials live only in the matching WebView profile.
use super::{geometry, Client, State};
use crate::windows::{validate_origin, Installation, StartupMode};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    fs, io,
    path::Path,
    sync::atomic::{AtomicU64, Ordering},
    time::{SystemTime, UNIX_EPOCH},
};

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Server {
    pub id: String,
    pub name: String,
    pub origin: String,
}

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Saved {
    pub id: String,
    pub server: String,
    #[serde(default)]
    pub placement: Option<geometry::Placement>,
    #[serde(default)]
    pub hidden: bool,
}

fn unique(prefix: &str) -> String {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let time = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    format!(
        "{prefix}-{time:x}{:x}",
        NEXT.fetch_add(1, Ordering::Relaxed)
    )
}

fn valid_id(id: &str, prefix: &str) -> bool {
    id.strip_prefix(prefix).is_some_and(|rest| {
        !rest.is_empty() && rest.len() < 60 && rest.bytes().all(|b| b.is_ascii_hexdigit())
    })
}

fn read<T: DeserializeOwned>(path: &Path) -> io::Result<Option<T>> {
    match fs::read(path) {
        Ok(bytes) => Ok(Some(serde_json::from_slice(&bytes)?)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(err),
    }
}

fn write(path: &Path, value: &impl Serialize) -> io::Result<()> {
    let pending = path.with_extension("json.new");
    fs::write(&pending, serde_json::to_vec_pretty(value)?)?;
    fs::rename(pending, path)
}

impl Saved {
    pub fn new(server: &Server) -> Self {
        Self {
            id: unique(if server.origin.is_empty() {
                "local"
            } else {
                "remote"
            }),
            server: server.id.clone(),
            placement: None,
            hidden: false,
        }
    }
}

impl Server {
    pub fn new(origin: &str, name: &str) -> Result<Self, String> {
        validate_origin(origin).map_err(|e| e.to_string())?;
        if origin.is_empty() || origin.len() > 2048 {
            return Err("请输入有效的服务器地址。".into());
        }
        let name = name.trim();
        if name.chars().count() > 64 || name.chars().any(char::is_control) {
            return Err("名称应在 64 个字符以内且不含换行。".into());
        }
        Ok(Self {
            id: unique("server"),
            name: if name.is_empty() {
                origin.into()
            } else {
                name.into()
            },
            origin: origin.into(),
        })
    }
}

pub(super) fn load(
    installation: &Installation,
    mode: StartupMode,
) -> io::Result<(Vec<Server>, Vec<Saved>)> {
    let data = installation.settings_dir();
    fs::create_dir_all(data)?;
    let mut servers = vec![Server {
        id: "local".into(),
        name: "本地服务".into(),
        origin: String::new(),
    }];
    let path = data.join("desktop-servers.json");
    if let Some(saved) = read::<Vec<Server>>(&path)? {
        for server in saved {
            validate_origin(&server.origin)?;
            if !valid_id(&server.id, "server-")
                || servers
                    .iter()
                    .any(|s| s.id == server.id || s.origin == server.origin)
                || server.name.chars().any(char::is_control)
            {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "desktop-servers.json 中的连接记录无效或重复",
                ));
            }
            servers.push(server);
        }
    } else {
        let origin = installation.server()?;
        if !origin.is_empty() {
            servers.push(Server::new(&origin, "").map_err(io::Error::other)?);
        }
        write(&path, &servers[1..].to_vec())?;
    }
    let mut seen = BTreeSet::new();
    let mut saved = read::<Vec<Saved>>(&data.join("desktop-windows.json"))?.unwrap_or_else(|| {
        let mut first = Saved::new(servers.last().unwrap());
        first.placement = geometry::legacy(data);
        vec![first]
    });
    saved.retain(|slot| {
        let local = slot.server == "local";
        (!local || mode != StartupMode::Manual)
            && servers.iter().any(|v| v.id == slot.server)
            && valid_id(&slot.id, if local { "local-" } else { "remote-" })
            && seen.insert(slot.id.clone())
    });
    if mode == StartupMode::Always && !saved.iter().any(|slot| slot.server == "local") {
        let mut local = Saved::new(&servers[0]);
        local.hidden = !saved.is_empty();
        saved.push(local);
    }
    if saved.iter().all(|slot| slot.hidden) {
        if let Some(last) = saved.last_mut() {
            last.hidden = false;
        }
    }
    Ok((servers, saved))
}

impl State {
    pub(super) fn save_layout(&self, data: &Path) -> io::Result<()> {
        if self.exiting || self.clients.values().any(|c| !c.ready) {
            return Ok(());
        }
        let mut slots: Vec<_> = self
            .clients
            .values()
            .filter(|c| !c.release)
            .map(|c| c.saved.clone())
            .collect();
        slots.sort_by_key(|slot| self.last.as_deref() == Some(&slot.id));
        write(&data.join("desktop-windows.json"), &slots)
    }

    pub(super) fn edit_server(
        &mut self,
        data: &Path,
        origin: &str,
        name: Option<&str>,
        remove: bool,
    ) -> Result<(), String> {
        if origin.is_empty() {
            return Err("本地服务不能移除或重命名。".into());
        }
        let mut next = self.servers.clone();
        if remove {
            if self
                .clients
                .values()
                .any(|client| client.server.origin == origin)
            {
                return Err("请先关闭该服务器的所有窗口。".into());
            }
            next.retain(|s| s.origin != origin);
        } else if let Some(server) = next.iter_mut().find(|s| s.origin == origin) {
            if let Some(value) = name.filter(|s| !s.trim().is_empty()) {
                server.name = Server::new(origin, value)?.name;
            } else {
                return Ok(());
            }
        } else {
            next.push(Server::new(origin, name.unwrap_or_default())?);
        }
        write(&data.join("desktop-servers.json"), &next[1..].to_vec())
            .map_err(|e| e.to_string())?;
        self.servers = next;
        for client in self
            .clients
            .values_mut()
            .filter(|c| c.server.origin == origin)
        {
            if let Some(s) = self.servers.iter().find(|s| s.origin == origin) {
                client.server.name = s.name.clone();
            }
        }
        Ok(())
    }
}

impl Client {
    pub fn title(&self) -> String {
        if self.workspace.is_empty() {
            format!("{} — Clonoth", self.server.name)
        } else {
            format!("{} — {} — Clonoth", self.workspace, self.server.name)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn migration_restores_only_allowed_windows() {
        let root = std::env::temp_dir().join(unique("clonoth-migration"));
        fs::create_dir_all(root.join("app/data")).unwrap();
        let install = Installation::new(&root).unwrap();
        install.save_server("https://example.org").unwrap();
        let (servers, mut slots) = load(&install, StartupMode::Demand).unwrap();
        assert_eq!(servers.len(), 2);
        assert_eq!(slots.len(), 1);
        assert_eq!(slots[0].server, servers[1].id);
        let original = slots[0].id.clone();
        slots.push(slots[0].clone());
        slots.push(Saved::new(&servers[0]));
        slots.push(Saved {
            id: "panel".into(),
            server: servers[1].id.clone(),
            placement: None,
            hidden: false,
        });
        write(&install.settings_dir().join("desktop-windows.json"), &slots).unwrap();
        let (_, manual) = load(&install, StartupMode::Manual).unwrap();
        assert_eq!(manual.len(), 1);
        assert_eq!(manual[0].id, original);
        let (_, resumed) = load(&install, StartupMode::Always).unwrap();
        assert_eq!(resumed.len(), 2);
        assert_eq!(resumed[1].server, "local");
        assert_eq!(install.server().unwrap(), "https://example.org");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn ids_are_distinct_and_do_not_accept_paths() {
        let server = Server::new("https://example.org", "Test").unwrap();
        let a = Saved::new(&server);
        let b = Saved::new(&server);
        assert_ne!(a.id, b.id);
        assert!(valid_id(&a.id, "remote-"));
        for id in ["server-../other", "server-", "server-\\foo", "other-a"] {
            assert!(!valid_id(id, "server-"));
        }
    }
}
