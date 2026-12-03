//! Where things live, how the server is started, which port, and which URLs stay in the
//! window. Pure functions only, so all of it is unit tested.

use std::ffi::OsString;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Preferred port: stable so the page's localStorage (keyed by origin) survives launches,
/// and not the dev server's 8765 so both can run at once.
pub const PREFERRED_PORT: u16 = 8770;

/// Dev-only: run the server with this python.exe instead of the bundled one.
pub const PYTHON_OVERRIDE_ENV: &str = "AICORP_LAUNCHER_PYTHON";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Paths {
    /// Folder holding AI Corp.exe (replaced on upgrade).
    pub install: PathBuf,
    /// AICORP_HOME: projects, history, secrets (kept on upgrade).
    pub data: PathBuf,
    pub logs: PathBuf,
    /// WebView2 user-data folder (localStorage, cookies).
    pub webview: PathBuf,
    pub python: PathBuf,
    /// MinGit's cmd folder, put last on PATH as a fallback git.
    pub git_cmd: PathBuf,
}

impl Paths {
    /// Paths for an install whose launcher is `exe`, with data under `local_app_data`.
    /// `python_override` (from AICORP_LAUNCHER_PYTHON) is ignored when empty.
    pub fn new(exe: &Path, local_app_data: &Path, python_override: Option<&str>) -> Paths {
        let install = exe.parent().map(Path::to_path_buf).unwrap_or_default();
        let data = local_app_data.join("AI Corp");
        let runtime = install.join("runtime");
        let python = match python_override.map(str::trim) {
            Some(p) if !p.is_empty() => PathBuf::from(p),
            _ => runtime.join("python").join("python.exe"),
        };
        Paths {
            logs: data.join("logs"),
            webview: data.join("webview"),
            git_cmd: runtime.join("git").join("cmd"),
            python,
            data,
            install,
        }
    }

    /// The real paths of this process: its own exe and %LOCALAPPDATA%.
    pub fn from_env() -> std::io::Result<Paths> {
        let exe = std::env::current_exe()?;
        let lad = std::env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::NotFound, "LOCALAPPDATA is not set"))?;
        let ov = std::env::var(PYTHON_OVERRIDE_ENV).ok();
        Ok(Paths::new(&exe, &lad, ov.as_deref()))
    }

    pub fn window_state(&self) -> PathBuf {
        self.data.join("window.json")
    }

    pub fn server_log(&self) -> PathBuf {
        self.logs.join("server.log")
    }

    /// Folder of python.exe (and its Scripts folder next to it, for the bundled runtime).
    fn python_dir(&self) -> PathBuf {
        self.python.parent().map(Path::to_path_buf).unwrap_or_default()
    }
}

/// Variables the server gets on top of the user's environment. PATH order: bundled Python,
/// its Scripts, the user's own PATH, MinGit last (a user's Git for Windows wins, which
/// Claude Code needs to find Git Bash).
pub fn server_env(p: &Paths, user_path: &str) -> Vec<(String, String)> {
    let py = p.python_dir();
    let mut parts: Vec<String> = vec![py.display().to_string(), py.join("Scripts").display().to_string()];
    parts.extend(user_path.split(';').filter(|s| !s.is_empty()).map(str::to_owned));
    parts.push(p.git_cmd.display().to_string());
    vec![
        ("PATH".into(), parts.join(";")),
        ("AICORP_HOME".into(), p.data.display().to_string()),
        ("AICORP_DESKTOP".into(), "1".into()),
        ("PYTHONNOUSERSITE".into(), "1".into()),
        ("AICORP_VOICE_STT".into(), "off".into()),
    ]
}

pub fn server_args(port: u16, fake: bool) -> Vec<String> {
    let mut a: Vec<String> = ["-m", "aicorp", "serve", "--host", "127.0.0.1", "--port"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    a.push(port.to_string());
    if fake {
        a.push("--fake".into());
    }
    a
}

/// The server command, not yet spawned. Paths go in as separate arguments: std quotes them,
/// so folders with spaces or non-ASCII names need no manual quoting.
pub fn server_command(p: &Paths, port: u16, fake: bool, user_path: &str) -> Command {
    let mut c = Command::new(&p.python);
    c.args(server_args(port, fake));
    c.current_dir(&p.data);
    for (k, v) in server_env(p, user_path) {
        c.env(k, OsString::from(v));
    }
    c
}

/// The preferred port if it can be bound on 127.0.0.1, else any free one.
pub fn pick_port(preferred: u16) -> u16 {
    if preferred != 0 && TcpListener::bind(("127.0.0.1", preferred)).is_ok() {
        return preferred;
    }
    TcpListener::bind(("127.0.0.1", 0))
        .and_then(|l| l.local_addr())
        .map(|a| a.port())
        .unwrap_or(preferred)
}

/// True for URLs the office window itself may show: the local server on this port and the
/// built-in splash and failure pages. Everything else opens in the user's browser.
pub fn allowed_in_window(url: &str, port: u16) -> bool {
    if url == "about:blank" || url.starts_with("data:text/html") {
        return true;
    }
    let origin = format!("http://127.0.0.1:{port}");
    match url.strip_prefix(&origin) {
        Some(rest) => rest.is_empty() || rest.starts_with('/') || rest.starts_with('?') || rest.starts_with('#'),
        None => false,
    }
}

/// URLs that may be handed to the system (default browser, mail app). Never file:, shell
/// or app-protocol links, which ShellExecute would happily run.
pub fn external_ok(url: &str) -> bool {
    let u = url.trim().to_ascii_lowercase();
    u.starts_with("https://") || u.starts_with("http://") || u.starts_with("mailto:")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn external_ok_only_web_and_mail() {
        assert!(external_ok("https://auth.openai.com/x"));
        assert!(external_ok("http://example.com"));
        assert!(external_ok("mailto:a@b.c"));
        assert!(!external_ok(r"file:///C:/Windows/System32/calc.exe"));
        assert!(!external_ok(r"C:\Windows\System32\calc.exe"));
        assert!(!external_ok("ms-settings:"));
        assert!(!external_ok("javascript:alert(1)"));
    }

    fn paths() -> Paths {
        Paths::new(
            Path::new(r"C:\Users\A B\AppData\Local\Programs\AI Corp\AI Corp.exe"),
            Path::new(r"C:\Users\A B\AppData\Local"),
            None,
        )
    }

    #[test]
    fn paths_layout() {
        let p = paths();
        assert_eq!(p.install, PathBuf::from(r"C:\Users\A B\AppData\Local\Programs\AI Corp"));
        assert_eq!(p.data, PathBuf::from(r"C:\Users\A B\AppData\Local\AI Corp"));
        assert_eq!(p.logs, p.data.join("logs"));
        assert_eq!(p.webview, p.data.join("webview"));
        assert_eq!(p.python, p.install.join(r"runtime\python\python.exe"));
        assert_eq!(p.git_cmd, p.install.join(r"runtime\git\cmd"));
        assert_eq!(p.window_state(), p.data.join("window.json"));
    }

    #[test]
    fn python_override_used_when_set() {
        let exe = Path::new(r"C:\x\AI Corp.exe");
        let lad = Path::new(r"C:\lad");
        let p = Paths::new(exe, lad, Some(r"D:\dev\.venv\Scripts\python.exe"));
        assert_eq!(p.python, PathBuf::from(r"D:\dev\.venv\Scripts\python.exe"));
        let q = Paths::new(exe, lad, Some("  "));
        assert_eq!(q.python, PathBuf::from(r"C:\x\runtime\python\python.exe"));
    }

    fn env_of(v: &[(String, String)], k: &str) -> String {
        v.iter().find(|(n, _)| n == k).map(|(_, x)| x.clone()).unwrap_or_default()
    }

    #[test]
    fn server_env_path_order() {
        let p = paths();
        let env = server_env(&p, r"C:\Windows\System32;;C:\Program Files\Git\cmd");
        let parts: Vec<String> = env_of(&env, "PATH").split(';').map(str::to_owned).collect();
        let py = p.install.join(r"runtime\python");
        assert_eq!(
            parts,
            vec![
                py.display().to_string(),
                py.join("Scripts").display().to_string(),
                r"C:\Windows\System32".to_string(),
                r"C:\Program Files\Git\cmd".to_string(),
                p.git_cmd.display().to_string(),
            ]
        );
    }

    #[test]
    fn server_env_sets_flags() {
        let p = paths();
        let env = server_env(&p, "");
        assert_eq!(env_of(&env, "AICORP_HOME"), p.data.display().to_string());
        assert_eq!(env_of(&env, "AICORP_DESKTOP"), "1");
        assert_eq!(env_of(&env, "PYTHONNOUSERSITE"), "1");
        assert_eq!(env_of(&env, "AICORP_VOICE_STT"), "off");
    }

    #[test]
    fn server_args_shape() {
        assert_eq!(server_args(8770, false), ["-m", "aicorp", "serve", "--host", "127.0.0.1", "--port", "8770"]);
        assert_eq!(server_args(9000, true).last().map(String::as_str), Some("--fake"));
    }

    #[test]
    fn server_command_quotes_paths_with_spaces() {
        let p = Paths::new(
            Path::new(r"C:\Users\A B\Programs\AI Corp\AI Corp.exe"),
            Path::new(r"C:\Users\A B\AppData\Local"),
            None,
        );
        let c = server_command(&p, 8770, true, "");
        assert_eq!(Path::new(c.get_program()), p.python.as_path());
        let args: Vec<String> = c.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        assert_eq!(args, server_args(8770, true));
        assert_eq!(c.get_current_dir(), Some(p.data.as_path()));
        let home = c
            .get_envs()
            .find(|(k, _)| *k == "AICORP_HOME")
            .and_then(|(_, v)| v)
            .map(|v| v.to_string_lossy().into_owned());
        assert_eq!(home.as_deref(), Some(r"C:\Users\A B\AppData\Local\AI Corp"));
    }

    #[test]
    fn pick_port_uses_preferred_when_free() {
        let free = TcpListener::bind(("127.0.0.1", 0)).unwrap().local_addr().unwrap().port();
        // The listener above is dropped, so the port is free again.
        assert_eq!(pick_port(free), free);
    }

    #[test]
    fn pick_port_falls_back_when_preferred_taken() {
        let held = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let taken = held.local_addr().unwrap().port();
        let got = pick_port(taken);
        assert_ne!(got, taken);
        assert!(TcpListener::bind(("127.0.0.1", got)).is_ok());
    }

    #[test]
    fn allowed_in_window_cases() {
        assert!(allowed_in_window("http://127.0.0.1:8770/x", 8770));
        assert!(allowed_in_window("http://127.0.0.1:8770/", 8770));
        assert!(allowed_in_window("http://127.0.0.1:8770/?run=abc", 8770));
        assert!(allowed_in_window("about:blank", 8770));
        assert!(!allowed_in_window("http://127.0.0.1:9999/", 8770));
        assert!(!allowed_in_window("http://127.0.0.1:87700/", 8770));
        assert!(!allowed_in_window("https://auth.openai.com/oauth", 8770));
        assert!(!allowed_in_window("http://localhost:8770/", 8770));
        assert!(!allowed_in_window("http://127.0.0.1:8770@evil.example/", 8770));
    }
}
