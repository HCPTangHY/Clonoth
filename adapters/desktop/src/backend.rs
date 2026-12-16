use std::{
    fs,
    io::{self, BufRead, BufReader},
    mem::{size_of, zeroed},
    os::windows::{
        fs::OpenOptionsExt,
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
        process::CommandExt,
    },
    path::Path,
    process::{Child, Command, Stdio},
    ptr::null,
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::System::{JobObjects::*, Threading::CREATE_NO_WINDOW};

// The job owns only this instance's backend tree, never a process found by port.
fn job() -> io::Result<OwnedHandle> {
    unsafe {
        let handle = CreateJobObjectW(null(), null());
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        let owned = OwnedHandle::from_raw_handle(handle);
        let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = zeroed();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        ) == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(owned)
    }
}

pub struct Backend {
    child: Child,
    _job: OwnedHandle,
    _lock: fs::File,
}

impl Backend {
    pub fn running(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    pub fn start(root: &Path) -> io::Result<(Self, u16)> {
        let app = root.join("app");
        let logs = app.join("data/logs");
        fs::create_dir_all(&logs)?;
        let lock = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .share_mode(0)
            .open(app.join("data/desktop.lock"))
            .map_err(|err| {
                io::Error::new(
                    err.kind(),
                    format!("请检查是否已启动 Clonoth，或目录是否可写：{err}"),
                )
            })?;
        let log = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(logs.join("desktop.log"))?;
        let group = job()?;
        let mut child = Command::new(root.join("runtime/python.exe"))
            .args(["-B", "-X", "utf8", "main.py", "--desktop", "--port", "0"])
            .current_dir(&app)
            .creation_flags(CREATE_NO_WINDOW)
            .env_remove("CLONOTH_SUPERVISOR_URL")
            .env_remove("CLONOTH_ADMIN_TOKEN")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(log.try_clone()?)
            .spawn()?;
        if unsafe { AssignProcessToJobObject(group.as_raw_handle(), child.as_raw_handle()) } == 0 {
            let err = io::Error::last_os_error();
            let _ = child.kill();
            let _ = child.wait();
            return Err(err);
        }
        let pipe = child.stdout.take().unwrap();
        let backend = Self {
            child,
            _job: group,
            _lock: lock,
        };
        let (sender, receiver) = mpsc::channel();
        thread::spawn(move || {
            use std::io::Write;
            let mut log = log;
            let mut source = BufReader::new(pipe);
            let mut line = Vec::new();
            while let Ok(n) = source.read_until(b'\n', &mut line) {
                if n == 0 {
                    break;
                }
                let _ = log.write_all(&line);
                if let Some(raw) = String::from_utf8_lossy(&line)
                    .trim()
                    .strip_prefix("CLONOTH_READY ")
                {
                    if let Ok(port) = raw.parse::<u16>() {
                        if port > 0 {
                            let _ = sender.send(port);
                        }
                    }
                }
                line.clear();
            }
        });
        let port = receiver
            .recv_timeout(Duration::from_secs(90))
            .map_err(|err| {
                io::Error::other(format!(
                    "后端未启动：{err}。请查看 app/data/logs/desktop.log"
                ))
            })?;
        Ok((backend, port))
    }
}

impl Drop for Backend {
    fn drop(&mut self) {
        // EOF requests a cooperative exit. Closing the job is the last resort.
        drop(self.child.stdin.take());
        let limit = Instant::now() + Duration::from_secs(65);
        while matches!(self.child.try_wait(), Ok(None)) && Instant::now() < limit {
            thread::sleep(Duration::from_millis(100));
        }
    }
}
