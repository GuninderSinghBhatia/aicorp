//! The AI Corp server process: started inside a job object so it (and everything it starts:
//! claude, git, agent commands) dies with the launcher, logged to rotated files, polled for health.

use crate::config::{server_command, Paths};
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::path::Path;
use std::process::{Child, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows::Win32::System::Threading::{CREATE_NO_WINDOW, CREATE_SUSPENDED};

/// Server logs kept: server.log plus server.1.log .. server.4.log.
pub const KEEP_LOGS: usize = 5;

#[derive(Debug)]
pub enum StartError {
    /// The process ended before it answered.
    Exited,
    TimedOut,
}

/// A job object that kills every process in it when the last handle closes (the launcher
/// exiting for any reason, crash or Task Manager included).
struct Job(HANDLE);

// SAFETY: a job handle is a kernel object handle, usable from any thread.
unsafe impl Send for Job {}
unsafe impl Sync for Job {}

impl Job {
    fn new() -> io::Result<Job> {
        unsafe {
            let h = CreateJobObjectW(None, None).map_err(io::Error::other)?;
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            SetInformationJobObject(
                h,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
            .map_err(io::Error::other)?;
            Ok(Job(h))
        }
    }
}

impl Drop for Job {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

pub struct Server {
    pub port: u16,
    child: Mutex<Child>,
    _job: Job,
}

impl Server {
    pub fn start(p: &Paths, port: u16, fake: bool) -> io::Result<Server> {
        fs::create_dir_all(&p.logs)?;
        fs::create_dir_all(&p.data)?;
        let log_path = p.server_log();
        rotate_logs(&log_path, KEEP_LOGS)?;
        let log = File::create(&log_path)?;
        let job = Job::new()?;
        let user_path = std::env::var("PATH").unwrap_or_default();
        let mut cmd = server_command(p, port, fake, &user_path);
        cmd.stdin(Stdio::null())
            .stdout(log.try_clone()?)
            .stderr(log)
            .creation_flags((CREATE_SUSPENDED | CREATE_NO_WINDOW).0);
        let child = cmd.spawn()?;
        unsafe {
            let ph = HANDLE(child.as_raw_handle());
            if let Err(e) = AssignProcessToJobObject(job.0, ph) {
                let mut c = child;
                let _ = c.kill();
                return Err(io::Error::other(e));
            }
            resume_threads(child.id())?;
        }
        Ok(Server { port, child: Mutex::new(child), _job: job })
    }

    pub fn exited(&self) -> bool {
        let mut c = self.child.lock().unwrap();
        !matches!(c.try_wait(), Ok(None))
    }

    /// Poll /api/health every 250 ms until it answers ok, the process ends, or time runs out.
    pub fn wait_healthy(&self, timeout: Duration) -> Result<(), StartError> {
        let end = Instant::now() + timeout;
        loop {
            if self.exited() {
                return Err(StartError::Exited);
            }
            if let Some(body) = http_get(self.port, "/api/health") {
                if body.contains("\"ok\":true") || body.contains("\"ok\": true") {
                    return Ok(());
                }
            }
            if Instant::now() >= end {
                return Err(StartError::TimedOut);
            }
            std::thread::sleep(Duration::from_millis(250));
        }
    }

    /// True if any run is working right now; false on any error (never block a close on it).
    pub fn live_runs(&self) -> bool {
        http_get(self.port, "/api/runs").map(|b| any_busy(&b)).unwrap_or(false)
    }
}

/// Resume the threads of a process created suspended (std has no handle to its main thread).
unsafe fn resume_threads(pid: u32) -> io::Result<()> {
    use windows::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows::Win32::System::Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME};
    let snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0).map_err(io::Error::other)?;
    let mut te = THREADENTRY32 { dwSize: std::mem::size_of::<THREADENTRY32>() as u32, ..Default::default() };
    let mut resumed = 0;
    let mut ok = Thread32First(snap, &mut te).is_ok();
    while ok {
        if te.th32OwnerProcessID == pid {
            if let Ok(th) = OpenThread(THREAD_SUSPEND_RESUME, false, te.th32ThreadID) {
                ResumeThread(th);
                let _ = CloseHandle(th);
                resumed += 1;
            }
        }
        ok = Thread32Next(snap, &mut te).is_ok();
    }
    let _ = CloseHandle(snap);
    if resumed == 0 {
        return Err(io::Error::other("could not resume the server process"));
    }
    Ok(())
}

/// A tiny HTTP/1.0 GET to the local server; the body, or None on any failure.
pub fn http_get(port: u16, path: &str) -> Option<String> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut s = TcpStream::connect_timeout(&addr, Duration::from_millis(500)).ok()?;
    s.set_read_timeout(Some(Duration::from_secs(3))).ok()?;
    write!(s, "GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n").ok()?;
    let mut buf = Vec::new();
    s.read_to_end(&mut buf).ok()?;
    let text = String::from_utf8_lossy(&buf).into_owned();
    let (head, body) = text.split_once("\r\n\r\n")?;
    head.starts_with("HTTP/1.1 200").then(|| body.to_owned()).or_else(|| head.starts_with("HTTP/1.0 200").then(|| body.to_owned()))
}

/// Does a /api/runs answer contain a run with "busy": true?
pub fn any_busy(json: &str) -> bool {
    match serde_json::from_str::<serde_json::Value>(json) {
        Ok(serde_json::Value::Array(runs)) => runs.iter().any(|r| r.get("busy") == Some(&serde_json::Value::Bool(true))),
        _ => false,
    }
}

/// server.log -> server.1.log -> ... keeping `keep` files in all (the oldest is dropped).
pub fn rotate_logs(log: &Path, keep: usize) -> io::Result<()> {
    let dir = log.parent().unwrap_or(Path::new("."));
    let stem = log.file_stem().and_then(|s| s.to_str()).unwrap_or("server");
    let numbered = |i: usize| dir.join(format!("{stem}.{i}.log"));
    if keep < 2 {
        let _ = fs::remove_file(log);
        return Ok(());
    }
    let _ = fs::remove_file(numbered(keep - 1));
    for i in (1..keep - 1).rev() {
        let from = numbered(i);
        if from.exists() {
            fs::rename(&from, numbered(i + 1))?;
        }
    }
    if log.exists() {
        fs::rename(log, numbered(1))?;
    }
    Ok(())
}

/// The last lines of server.log, for the failure screen.
pub fn log_tail(p: &Paths, n: usize) -> String {
    let text = fs::read(p.server_log()).map(|b| String::from_utf8_lossy(&b).into_owned()).unwrap_or_default();
    crate::pages::tail_lines(&text, n)
}

/// Did the server die because its port was taken?
pub fn port_in_use(p: &Paths) -> bool {
    let t = log_tail(p, 60).to_lowercase();
    t.contains("address already in use") || t.contains("10048") || t.contains("only one usage of each socket address")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rotate_logs_keeps_five() {
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("server.log");
        for i in 0..6 {
            rotate_logs(&log, KEEP_LOGS).unwrap();
            fs::write(&log, format!("run {i}")).unwrap();
        }
        let mut names: Vec<String> = fs::read_dir(dir.path())
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        assert_eq!(names, ["server.1.log", "server.2.log", "server.3.log", "server.4.log", "server.log"]);
        assert_eq!(fs::read_to_string(&log).unwrap(), "run 5");
        assert_eq!(fs::read_to_string(dir.path().join("server.4.log")).unwrap(), "run 1");
    }

    #[test]
    fn live_runs_parses_busy() {
        assert!(any_busy(r#"[{"run_id":"a","busy":false},{"run_id":"b","busy":true}]"#));
        assert!(!any_busy(r#"[{"run_id":"a","busy":false,"status":"awaiting_approval"}]"#));
        assert!(!any_busy("[]"));
        assert!(!any_busy("not json"));
        assert!(!any_busy(r#"{"busy":true}"#));
    }
}
