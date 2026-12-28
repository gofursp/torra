// Prevents an extra console window on Windows in release builds.
// DO NOT REMOVE!!
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Torra desktop shell (Tauri 2).
//!
//! The shell really wraps the Torra server instead of only pointing a
//! webview at it:
//!
//! * On launch it looks for a server to spawn (`torra serve`): the
//!   `TORRA_SERVER_CMD` override first, then a `torra` / `torra-server`
//!   binary next to this executable (the sidecar layout), then on `PATH`,
//!   and finally `python -m torrent_player.cli serve` when that module is
//!   importable. If a Torra server is already listening it is used as-is
//!   (and never killed by us).
//! * It waits for the UI port (default 127.0.0.1:8765) with a timeout,
//!   showing the bundled fallback page meanwhile, then navigates the
//!   window to the web UI.
//! * A supervisor thread restarts a crashed server (bounded, with
//!   backoff) and kills it cleanly on exit / tray Quit / Ctrl+C.
//! * System tray: show/hide window, restart server, quit. Closing the
//!   window minimises to the tray when configured (default on, only
//!   while a tray icon actually exists).
//! * `torra://` deep links (deep-link + single-instance plugins) focus
//!   the window and are forwarded to the web UI as `?deeplink=` query +
//!   `#deeplink=` hash and a `torra:deeplink` CustomEvent.
//!
//! The web UI itself gets no Tauri IPC (see capabilities/default.json);
//! only the bundled fallback page may call `restart_server` /
//! `server_status`.

use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tauri::menu::{IsMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{
    AppHandle, Manager, RunEvent, State, WebviewUrl, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_deep_link::DeepLinkExt;

const DEFAULT_UI_URL: &str = "http://127.0.0.1:8765/";
const DEFAULT_MAX_RESTARTS: u32 = 5;
const DEFAULT_READY_TIMEOUT_SECS: u64 = 30;
/// A server that stayed up at least this long earns a fresh restart budget.
const STABLE_AFTER: Duration = Duration::from_secs(60);

// ---------------------------------------------------------------------------
// Configuration (env > config file > defaults)
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct ShellConfig {
    ui_url: tauri::Url,
    host: String,
    port: u16,
    /// Spawn/supervise a server ourselves. Default: yes for loopback UI
    /// URLs, no for remote ones. `TORRA_MANAGE_SERVER=0` forces off
    /// (attach to an externally started server only).
    manage_server: bool,
    /// Window close hides to tray instead of quitting.
    close_to_tray: bool,
    max_restarts: u32,
    ready_timeout: Duration,
}

fn parse_bool(raw: &str) -> Option<bool> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Some(true),
        "0" | "false" | "no" | "off" => Some(false),
        _ => None,
    }
}

fn env_bool(name: &str) -> Option<bool> {
    std::env::var(name).ok().and_then(|v| parse_bool(&v))
}

fn is_loopback_host(host: &str) -> bool {
    matches!(host, "127.0.0.1" | "::1" | "localhost")
        || host
            .parse::<std::net::IpAddr>()
            .map(|ip| ip.is_loopback())
            .unwrap_or(false)
}

/// Load config. `config_file` is the app config dir's `config.json`
/// (keys: uiUrl, manageServer, closeToTray, maxRestarts,
/// serverTimeoutSecs); `TORRA_DESKTOP_CONFIG` may point at another file.
/// Environment variables always win over the file.
fn load_config(config_file: Option<PathBuf>) -> ShellConfig {
    let file_cfg: serde_json::Value = std::env::var_os("TORRA_DESKTOP_CONFIG")
        .map(PathBuf::from)
        .or(config_file)
        .and_then(|path| std::fs::read_to_string(path).ok())
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or(serde_json::Value::Null);
    let file_str = |key: &str| file_cfg.get(key).and_then(|v| v.as_str()).map(str::to_string);
    let file_bool = |key: &str| file_cfg.get(key).and_then(|v| v.as_bool());
    let file_u64 = |key: &str| file_cfg.get(key).and_then(|v| v.as_u64());

    let raw_url = std::env::var("TORRA_UI_URL")
        .ok()
        .or_else(|| file_str("uiUrl"))
        .unwrap_or_else(|| DEFAULT_UI_URL.to_string());
    let ui_url = match raw_url.parse::<tauri::Url>() {
        Ok(url) if url.host_str().is_some() => url,
        _ => {
            eprintln!("torra-desktop: invalid UI URL {raw_url:?}; using {DEFAULT_UI_URL}");
            DEFAULT_UI_URL.parse().expect("DEFAULT_UI_URL is valid")
        }
    };
    let host = ui_url.host_str().unwrap_or("127.0.0.1").to_string();
    let port = ui_url.port_or_known_default().unwrap_or(8765);

    let manage_server = env_bool("TORRA_MANAGE_SERVER")
        .or_else(|| file_bool("manageServer"))
        .unwrap_or_else(|| is_loopback_host(&host));
    let close_to_tray = env_bool("TORRA_CLOSE_TO_TRAY")
        .or_else(|| file_bool("closeToTray"))
        .unwrap_or(true);
    let max_restarts = std::env::var("TORRA_SERVER_MAX_RESTARTS")
        .ok()
        .and_then(|v| v.parse::<u32>().ok())
        .or_else(|| file_u64("maxRestarts").map(|v| v as u32))
        .unwrap_or(DEFAULT_MAX_RESTARTS);
    let ready_timeout_secs = std::env::var("TORRA_SERVER_TIMEOUT_SECS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .or_else(|| file_u64("serverTimeoutSecs"))
        .unwrap_or(DEFAULT_READY_TIMEOUT_SECS)
        .max(1);

    ShellConfig {
        ui_url,
        host,
        port,
        manage_server,
        close_to_tray,
        max_restarts,
        ready_timeout: Duration::from_secs(ready_timeout_secs),
    }
}

// ---------------------------------------------------------------------------
// Shared state
// ---------------------------------------------------------------------------

#[derive(Clone)]
enum Status {
    Starting,
    Running { external: bool },
    Restarting { attempt: u32 },
    Failed(String),
    NotManaged(String),
}

impl Status {
    fn text(&self) -> String {
        match self {
            Status::Starting => "Starting the Torra server…".to_string(),
            Status::Running { external: false } => "Torra server is running.".to_string(),
            Status::Running { external: true } => {
                "Using an already-running Torra server (not started by this app).".to_string()
            }
            Status::Restarting { attempt } => {
                format!("Torra server stopped; restarting (attempt {attempt})…")
            }
            Status::Failed(msg) => format!("Torra server is not running: {msg}"),
            Status::NotManaged(msg) => msg.clone(),
        }
    }
}

struct Shared {
    config: ShellConfig,
    status: Mutex<Status>,
    shutting_down: AtomicBool,
    restart_requested: AtomicBool,
    tray_available: AtomicBool,
    ui_loaded: AtomicBool,
    /// PID of the server we spawned (0 = none / external). Kept so exit
    /// paths can kill it synchronously even if the supervisor thread is
    /// asleep.
    child_pid: AtomicU32,
    pending_deep_link: Mutex<Option<String>>,
    last_deep_link: Mutex<Option<(String, Instant)>>,
    log_path: Mutex<Option<PathBuf>>,
}

impl Shared {
    fn new(config: ShellConfig) -> Self {
        Self {
            config,
            status: Mutex::new(Status::Starting),
            shutting_down: AtomicBool::new(false),
            restart_requested: AtomicBool::new(false),
            tray_available: AtomicBool::new(false),
            ui_loaded: AtomicBool::new(false),
            child_pid: AtomicU32::new(0),
            pending_deep_link: Mutex::new(None),
            last_deep_link: Mutex::new(None),
            log_path: Mutex::new(None),
        }
    }

    fn status_text(&self) -> String {
        self.status.lock().map(|s| s.text()).unwrap_or_default()
    }
}

/// Record a status, log it, and push it to the fallback page while the
/// real UI is not loaded yet.
fn set_status(app: &AppHandle, shared: &Shared, status: Status) {
    let text = status.text();
    eprintln!("torra-desktop: {text}");
    if let Ok(mut slot) = shared.status.lock() {
        *slot = status;
    }
    if !shared.ui_loaded.load(Ordering::SeqCst) {
        if let Some(window) = app.get_webview_window("main") {
            let payload = serde_json::to_string(&text).unwrap_or_else(|_| "\"\"".to_string());
            let _ = window.eval(format!(
                "window.__torraServerStatus && window.__torraServerStatus({payload})"
            ));
        }
    }
}

fn show_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn hide_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.hide();
    }
}

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

fn percent_encode(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for byte in raw.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(byte as char)
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

/// UI URL, optionally carrying a deep link as `?deeplink=` + `#deeplink=`
/// so the web UI can route on either.
fn ui_url_with_deep_link(config: &ShellConfig, deep_link: Option<&str>) -> tauri::Url {
    let mut url = config.ui_url.clone();
    if let Some(link) = deep_link {
        let encoded = percent_encode(link);
        let query = match url.query() {
            Some(existing) if !existing.is_empty() => format!("{existing}&deeplink={encoded}"),
            _ => format!("deeplink={encoded}"),
        };
        url.set_query(Some(&query));
        url.set_fragment(Some(&format!("deeplink={encoded}")));
    }
    url
}

/// Minimal shell-word splitter for TORRA_SERVER_CMD: whitespace separates,
/// single/double quotes group, backslash escapes the next character
/// (outside single quotes). Enough for paths with spaces when quoted.
fn split_shell_words(raw: &str) -> Vec<String> {
    let mut words = Vec::new();
    let mut current = String::new();
    let mut quote: Option<char> = None;
    let mut chars = raw.chars();
    let mut has_current = false;
    while let Some(c) = chars.next() {
        match quote {
            Some('\'') => {
                if c == '\'' {
                    quote = None;
                } else {
                    current.push(c);
                }
            }
            Some('"') => match c {
                '"' => quote = None,
                '\\' => {
                    if let Some(next) = chars.next() {
                        if next == '"' || next == '\\' {
                            current.push(next);
                        } else {
                            current.push('\\');
                            current.push(next);
                        }
                    }
                }
                _ => current.push(c),
            },
            _ => match c {
                '\'' | '"' => {
                    quote = Some(c);
                    has_current = true;
                }
                '\\' => {
                    if let Some(next) = chars.next() {
                        current.push(next);
                        has_current = true;
                    }
                }
                c if c.is_whitespace() => {
                    if has_current || !current.is_empty() {
                        words.push(std::mem::take(&mut current));
                        has_current = false;
                    }
                }
                _ => {
                    current.push(c);
                    has_current = true;
                }
            },
        }
    }
    if has_current || !current.is_empty() {
        words.push(current);
    }
    words
}

fn is_executable_file(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path)
            .map(|m| m.permissions().mode() & 0o111 != 0)
            .unwrap_or(false)
    }
    #[cfg(not(unix))]
    {
        true
    }
}

/// `which` equivalent. On Windows only `.exe` is considered spawnable
/// directly (`.bat`/`.cmd` shims would need cmd.exe; the pip console
/// script for Torra is a real .exe).
fn find_on_path(name: &str) -> Option<PathBuf> {
    let path_var = std::env::var_os("PATH")?;
    let exe_name = if cfg!(windows) && !name.to_ascii_lowercase().ends_with(".exe") {
        format!("{name}.exe")
    } else {
        name.to_string()
    };
    std::env::split_paths(&path_var)
        .map(|dir| dir.join(&exe_name))
        .find(|candidate| is_executable_file(candidate))
}

fn exe_dir() -> Option<PathBuf> {
    std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf))
}

// ---------------------------------------------------------------------------
// Probing the UI port
// ---------------------------------------------------------------------------

#[derive(Debug, PartialEq)]
enum Probe {
    /// Nothing (usable) is listening.
    Down,
    /// Something answering HTTP with Torra content: our server.
    Torra,
    /// Something else owns the port.
    Other,
}

/// One short HTTP request to tell "Torra is up" apart from "port taken by
/// another program" (spawning then would just crash-loop on bind).
fn probe_ui(config: &ShellConfig) -> Probe {
    let Ok(addrs) = (config.host.as_str(), config.port).to_socket_addrs() else {
        return Probe::Down;
    };
    for addr in addrs {
        let Ok(mut stream) =
            TcpStream::connect_timeout(&addr, Duration::from_millis(400))
        else {
            continue;
        };
        let _ = stream.set_read_timeout(Some(Duration::from_millis(800)));
        let _ = stream.set_write_timeout(Some(Duration::from_millis(400)));
        let request = format!(
            "GET / HTTP/1.0\r\nHost: {}:{}\r\nConnection: close\r\n\r\n",
            config.host, config.port
        );
        if stream.write_all(request.as_bytes()).is_err() {
            return Probe::Other;
        }
        let mut buf = Vec::with_capacity(8192);
        let mut chunk = [0u8; 4096];
        loop {
            match stream.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    buf.extend_from_slice(&chunk[..n]);
                    if buf.len() >= 16384 {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
        let text = String::from_utf8_lossy(&buf);
        if !text.starts_with("HTTP/") {
            return Probe::Other;
        }
        return if text.to_ascii_lowercase().contains("torra") {
            Probe::Torra
        } else {
            Probe::Other
        };
    }
    Probe::Down
}

// ---------------------------------------------------------------------------
// Finding a server command to spawn
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct Candidate {
    label: String,
    program: PathBuf,
    args: Vec<String>,
    envs: Vec<(String, String)>,
    cwd: Option<PathBuf>,
}

impl Candidate {
    fn serve_args(config: &ShellConfig) -> Vec<String> {
        vec![
            "serve".to_string(),
            "--host".to_string(),
            config.host.clone(),
            "--port".to_string(),
            config.port.to_string(),
        ]
    }
}

/// Candidate 1: explicit `TORRA_SERVER_CMD` override, e.g.
/// `TORRA_SERVER_CMD="python3 -m torrent_player.cli serve"`.
/// `--host/--port` are appended unless `TORRA_SERVER_CMD_EXACT=1`.
/// A bare torra/torra-server binary (or `-m torrent_player.cli`) without
/// the `serve` subcommand gets it inserted.
fn env_candidate(config: &ShellConfig) -> Option<Candidate> {
    let raw = std::env::var("TORRA_SERVER_CMD").ok()?;
    let words = split_shell_words(&raw);
    let (program, args) = words.split_first()?;
    let mut args = args.to_vec();
    let base = Path::new(program)
        .file_stem()
        .map(|s| s.to_string_lossy().to_ascii_lowercase())
        .unwrap_or_default();
    let is_torra_bin = base == "torra" || base == "torra-server";
    let is_cli_module = args
        .windows(2)
        .any(|w| w[0] == "-m" && w[1] == "torrent_player.cli");
    if (is_torra_bin || is_cli_module) && !args.iter().any(|a| a == "serve") {
        args.push("serve".to_string());
    }
    if !env_bool("TORRA_SERVER_CMD_EXACT").unwrap_or(false) {
        args.push("--host".to_string());
        args.push(config.host.clone());
        args.push("--port".to_string());
        args.push(config.port.to_string());
    }
    Some(Candidate {
        label: format!("TORRA_SERVER_CMD ({raw})"),
        program: PathBuf::from(program),
        args,
        envs: Vec::new(),
        cwd: None,
    })
}

/// Candidate 2: sidecar next to this executable (how the bundled app
/// ships: externalBin lands beside the main binary; on macOS that is
/// Torra.app/Contents/MacOS). Also checks `binaries/` and the resource
/// dir so unpackaged layouts work.
fn sibling_candidates(app: &AppHandle, config: &ShellConfig) -> Vec<Candidate> {
    let names: &[&str] = if cfg!(windows) {
        &["torra.exe", "torra-server.exe"]
    } else {
        &["torra", "torra-server"]
    };
    let mut dirs: Vec<PathBuf> = Vec::new();
    if let Some(dir) = exe_dir() {
        dirs.push(dir.join("binaries"));
        dirs.push(dir.clone());
        // macOS bundle resources sit next to Contents/MacOS.
        dirs.push(dir.join("../Resources"));
        dirs.push(dir.join("../Resources/binaries"));
    }
    if let Ok(resource_dir) = app.path().resource_dir() {
        dirs.push(resource_dir.join("binaries"));
        dirs.push(resource_dir);
    }
    let mut out = Vec::new();
    for dir in dirs {
        for name in names {
            let path = dir.join(name);
            if is_executable_file(&path) {
                out.push(Candidate {
                    label: format!("sidecar {}", path.display()),
                    program: path,
                    args: Candidate::serve_args(config),
                    envs: Vec::new(),
                    cwd: None,
                });
            }
        }
    }
    out
}

/// Candidate 3: `torra` / `torra-server` on PATH (pip-installed CLI).
fn path_candidates(config: &ShellConfig) -> Vec<Candidate> {
    ["torra", "torra-server"]
        .iter()
        .filter_map(|name| find_on_path(name))
        .map(|path| Candidate {
            label: format!("PATH {}", path.display()),
            program: path,
            args: Candidate::serve_args(config),
            envs: Vec::new(),
            cwd: None,
        })
        .collect()
}

/// Repo root containing `torrent_player/cli.py`, searched upward from the
/// executable (dev builds live under apps/desktop/src-tauri/target/…)
/// and from the working directory.
fn find_repo_root() -> Option<PathBuf> {
    let mut starts: Vec<PathBuf> = Vec::new();
    if let Some(dir) = exe_dir() {
        starts.push(dir);
    }
    if let Ok(cwd) = std::env::current_dir() {
        starts.push(cwd);
    }
    for start in starts {
        let mut dir: Option<&Path> = Some(start.as_path());
        for _ in 0..8 {
            let Some(current) = dir else { break };
            if current.join("torrent_player").join("cli.py").is_file() {
                return Some(current.to_path_buf());
            }
            dir = current.parent();
        }
    }
    None
}

/// Candidate 4 (fallback): `python -m torrent_player.cli serve`, only
/// when the module is actually importable by that interpreter (probed,
/// with the repo root on PYTHONPATH in a dev checkout).
fn python_candidate(config: &ShellConfig) -> Option<Candidate> {
    let repo_root = find_repo_root();
    let interpreters: Vec<String> = match std::env::var("TORRA_PYTHON") {
        Ok(custom) if !custom.trim().is_empty() => vec![custom],
        _ if cfg!(windows) => vec!["py".into(), "python".into(), "python3".into()],
        _ => vec!["python3".into(), "python".into()],
    };
    for interpreter in interpreters {
        let program = if interpreter.contains(['/', '\\']) {
            let path = PathBuf::from(&interpreter);
            if is_executable_file(&path) {
                Some(path)
            } else {
                None
            }
        } else {
            find_on_path(&interpreter)
        };
        let Some(program) = program else { continue };
        let is_py_launcher = program
            .file_stem()
            .map(|s| s.to_string_lossy().eq_ignore_ascii_case("py"))
            .unwrap_or(false);
        let prefix: Vec<String> = if is_py_launcher {
            vec!["-3".to_string()]
        } else {
            Vec::new()
        };
        let mut envs: Vec<(String, String)> =
            vec![("PYTHONUNBUFFERED".to_string(), "1".to_string())];
        if let Some(root) = &repo_root {
            let sep = if cfg!(windows) { ";" } else { ":" };
            let pythonpath = match std::env::var("PYTHONPATH") {
                Ok(existing) if !existing.is_empty() => {
                    format!("{}{sep}{existing}", root.display())
                }
                _ => root.display().to_string(),
            };
            envs.push(("PYTHONPATH".to_string(), pythonpath));
        }
        // Probe importability (bounded) so we never spawn a python that
        // is guaranteed to die with ModuleNotFoundError.
        let mut probe = Command::new(&program);
        probe
            .args(&prefix)
            .args([
                "-c",
                "import importlib.util,sys; \
                 sys.exit(0 if importlib.util.find_spec('torrent_player.cli') else 1)",
            ])
            .envs(envs.iter().cloned())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        if let Some(root) = &repo_root {
            probe.current_dir(root);
        }
        hide_console(&mut probe, 0);
        let importable = match probe.spawn() {
            Ok(mut child) => {
                let deadline = Instant::now() + Duration::from_secs(5);
                loop {
                    match child.try_wait() {
                        Ok(Some(status)) => break status.success(),
                        Ok(None) if Instant::now() < deadline => {
                            std::thread::sleep(Duration::from_millis(50));
                        }
                        _ => {
                            let _ = child.kill();
                            let _ = child.wait();
                            break false;
                        }
                    }
                }
            }
            Err(_) => false,
        };
        if !importable {
            continue;
        }
        let mut args = prefix;
        args.push("-m".to_string());
        args.push("torrent_player.cli".to_string());
        args.extend(Candidate::serve_args(config));
        return Some(Candidate {
            label: format!("python fallback ({} -m torrent_player.cli)", program.display()),
            program,
            args,
            envs,
            cwd: repo_root,
        });
    }
    None
}

fn discover_candidates(app: &AppHandle, config: &ShellConfig) -> Vec<Candidate> {
    let mut candidates: Vec<Candidate> = Vec::new();
    if let Some(candidate) = env_candidate(config) {
        candidates.push(candidate);
    }
    candidates.extend(sibling_candidates(app, config));
    candidates.extend(path_candidates(config));
    // The python fallback probes interpreters; only pay for it when no
    // real binary was found, or as a last resort after them. Appending
    // it last keeps a broken binary from hiding a working python setup.
    if let Some(candidate) = python_candidate(config) {
        candidates.push(candidate);
    }
    // De-duplicate identical program+args (e.g. sidecar also on PATH).
    let mut seen: Vec<String> = Vec::new();
    candidates.retain(|c| {
        let key = format!("{} {:?}", c.program.display(), c.args);
        if seen.contains(&key) {
            false
        } else {
            seen.push(key);
            true
        }
    });
    candidates
}


/// Windows: never let a spawned helper/server flash a console window.
/// The shell is a GUI app (windows_subsystem = "windows"); a console
/// child spawned without CREATE_NO_WINDOW gets its own black console
/// window. Combine with any flags the caller already needs.
#[cfg(windows)]
fn hide_console(command: &mut Command, extra_flags: u32) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    command.creation_flags(extra_flags | CREATE_NO_WINDOW);
}
#[cfg(not(windows))]
fn hide_console(_command: &mut Command, _extra_flags: u32) {}

// ---------------------------------------------------------------------------
// Spawning / stopping the server
// ---------------------------------------------------------------------------

fn open_log(shared: &Shared) -> Option<std::fs::File> {
    let path = shared.log_path.lock().ok()?.clone()?;
    std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .ok()
}

fn spawn_candidate(shared: &Shared, candidate: &Candidate) -> std::io::Result<Child> {
    let mut command = Command::new(&candidate.program);
    command
        .args(&candidate.args)
        .envs(candidate.envs.iter().cloned())
        .env("TORRA_DESKTOP_SHELL", "1")
        .stdin(Stdio::null());
    if let Some(cwd) = &candidate.cwd {
        command.current_dir(cwd);
    }
    match open_log(shared) {
        Some(log) => {
            if let Ok(log_err) = log.try_clone() {
                command.stdout(Stdio::from(log)).stderr(Stdio::from(log_err));
            } else {
                command.stdout(Stdio::from(log)).stderr(Stdio::null());
            }
        }
        // No log file: null stdio. Inheriting from this GUI shell
        // gives the child no valid console handles on Windows and
        // must never be a reason to allocate a console window.
        None => {
            command.stdout(Stdio::null()).stderr(Stdio::null());
        }
    }
    // Own process group so a clean stop can signal the whole tree
    // (e.g. a wrapper script plus its python child) without ever
    // signalling this shell.
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    #[cfg(windows)]
    {
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        hide_console(&mut command, CREATE_NEW_PROCESS_GROUP);
    }
    command.spawn()
}

/// Graceful stop: SIGTERM to the process group (Unix) / taskkill
/// without /F (Windows), wait, then force-kill. Always reaps.
fn kill_child(child: &mut Child) {
    if matches!(child.try_wait(), Ok(Some(_))) {
        return;
    }
    let pid = child.id();
    #[cfg(unix)]
    unsafe {
        // Negative pid = process group (child is group leader).
        if libc::kill(-(pid as i32), libc::SIGTERM) != 0 {
            libc::kill(pid as i32, libc::SIGTERM);
        }
    }
    #[cfg(windows)]
    {
        let mut taskkill = Command::new("taskkill");
        taskkill
            .args(["/PID", &pid.to_string(), "/T"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        hide_console(&mut taskkill, 0);
        let _ = taskkill.status();
    }
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(100));
            }
            _ => break,
        }
    }
    #[cfg(unix)]
    unsafe {
        if libc::kill(-(pid as i32), libc::SIGKILL) != 0 {
            libc::kill(pid as i32, libc::SIGKILL);
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// Synchronous kill by PID for exit paths (tray Quit, RunEvent::Exit,
/// Ctrl+C) where we cannot wait for the supervisor thread. The child
/// got SIGTERM / taskkill; the supervisor also tries to reap it.
fn kill_child_pid_sync(shared: &Shared) {
    let pid = shared.child_pid.swap(0, Ordering::SeqCst);
    if pid == 0 {
        return;
    }
    #[cfg(unix)]
    unsafe {
        if libc::kill(-(pid as i32), libc::SIGTERM) != 0 {
            libc::kill(pid as i32, libc::SIGTERM);
        }
    }
    #[cfg(windows)]
    {
        let mut taskkill = Command::new("taskkill");
        taskkill
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        hide_console(&mut taskkill, 0);
        let _ = taskkill.status();
    }
    #[cfg(not(any(unix, windows)))]
    let _ = pid;
}

// ---------------------------------------------------------------------------
// Supervisor thread
// ---------------------------------------------------------------------------

enum Wake {
    Timeout,
    Shutdown,
    Restart,
}

/// Sleep in small slices so shutdown / restart requests stay responsive.
fn wait_interruptible(shared: &Shared, duration: Duration, watch_restart: bool) -> Wake {
    let deadline = Instant::now() + duration;
    loop {
        if shared.shutting_down.load(Ordering::SeqCst) {
            return Wake::Shutdown;
        }
        if watch_restart && shared.restart_requested.swap(false, Ordering::SeqCst) {
            return Wake::Restart;
        }
        if Instant::now() >= deadline {
            return Wake::Timeout;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

/// Wait until a restart is requested (tray / fallback button) or shutdown.
fn wait_for_restart(shared: &Shared) -> Wake {
    loop {
        match wait_interruptible(shared, Duration::from_secs(3600), true) {
            Wake::Timeout => continue,
            wake => return wake,
        }
    }
}

/// Server is answering: navigate the window to the UI (first time), or
/// tell the already-loaded UI the server is back / deliver a deep link
/// that arrived while it was down.
fn on_server_ready(app: &AppHandle, shared: &Shared) {
    let pending = shared
        .pending_deep_link
        .lock()
        .ok()
        .and_then(|mut slot| slot.take());
    if shared.ui_loaded.load(Ordering::SeqCst) {
        if let Some(window) = app.get_webview_window("main") {
            let _ = window.eval(
                "window.dispatchEvent(new CustomEvent('torra:server-ready'))",
            );
        }
        if let Some(link) = pending {
            deliver_deep_link_to_ui(app, &link);
        }
        return;
    }
    if let Some(window) = app.get_webview_window("main") {
        let url = ui_url_with_deep_link(&shared.config, pending.as_deref());
        match window.navigate(url) {
            Ok(()) => shared.ui_loaded.store(true, Ordering::SeqCst),
            Err(err) => eprintln!("torra-desktop: navigate to UI failed: {err}"),
        }
    }
}

enum CandidateOutcome {
    Shutdown,
    RestartRequested,
    /// Never became ready; try the next candidate.
    NeverReady(String),
    /// Ran, then kept dying past the restart budget.
    Exhausted(String),
}

/// Spawn one candidate, wait for readiness, supervise restarts.
fn run_candidate(
    app: &AppHandle,
    shared: &Shared,
    candidate: &Candidate,
) -> CandidateOutcome {
    let config = &shared.config;
    let mut restarts_used: u32 = 0;
    loop {
        eprintln!(
            "torra-desktop: starting server via {}: {} {:?}",
            candidate.label,
            candidate.program.display(),
            candidate.args
        );
        let mut child = match spawn_candidate(shared, candidate) {
            Ok(child) => child,
            Err(err) => {
                return CandidateOutcome::NeverReady(format!(
                    "could not start {} ({err})",
                    candidate.label
                ));
            }
        };
        shared.child_pid.store(child.id(), Ordering::SeqCst);

        // Wait for the port, failing fast if the child exits first.
        let deadline = Instant::now() + config.ready_timeout;
        let mut ready = false;
        let mut early_exit: Option<String> = None;
        loop {
            if shared.shutting_down.load(Ordering::SeqCst) {
                kill_child(&mut child);
                shared.child_pid.store(0, Ordering::SeqCst);
                return CandidateOutcome::Shutdown;
            }
            if shared.restart_requested.swap(false, Ordering::SeqCst) {
                kill_child(&mut child);
                shared.child_pid.store(0, Ordering::SeqCst);
                return CandidateOutcome::RestartRequested;
            }
            match child.try_wait() {
                Ok(Some(status)) => {
                    early_exit = Some(format!(
                        "{} exited before becoming ready ({status})",
                        candidate.label
                    ));
                    break;
                }
                Ok(None) => {}
                Err(err) => {
                    early_exit = Some(format!("lost track of server process: {err}"));
                    break;
                }
            }
            if probe_ui(config) == Probe::Torra {
                ready = true;
                break;
            }
            if Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(200));
        }

        if !ready {
            let reason = early_exit.unwrap_or_else(|| {
                format!(
                    "{} did not answer on {}:{} within {}s",
                    candidate.label,
                    config.host,
                    config.port,
                    config.ready_timeout.as_secs()
                )
            });
            kill_child(&mut child);
            shared.child_pid.store(0, Ordering::SeqCst);
            // If we had already restarted this candidate successfully
            // before, a readiness failure counts against the budget
            // instead of falling through to other candidates.
            if restarts_used == 0 {
                return CandidateOutcome::NeverReady(reason);
            }
            restarts_used += 1;
            if restarts_used > config.max_restarts {
                return CandidateOutcome::Exhausted(reason);
            }
            set_status(
                app,
                shared,
                Status::Restarting {
                    attempt: restarts_used,
                },
            );
            match wait_interruptible(
                shared,
                backoff(restarts_used),
                true,
            ) {
                Wake::Shutdown => return CandidateOutcome::Shutdown,
                Wake::Restart => return CandidateOutcome::RestartRequested,
                Wake::Timeout => continue,
            }
        }

        // Running: supervise until exit / restart / shutdown.
        set_status(app, shared, Status::Running { external: false });
        on_server_ready(app, shared);
        let started = Instant::now();
        let exit_reason: String;
        loop {
            if shared.shutting_down.load(Ordering::SeqCst) {
                kill_child(&mut child);
                shared.child_pid.store(0, Ordering::SeqCst);
                return CandidateOutcome::Shutdown;
            }
            if shared.restart_requested.swap(false, Ordering::SeqCst) {
                kill_child(&mut child);
                shared.child_pid.store(0, Ordering::SeqCst);
                return CandidateOutcome::RestartRequested;
            }
            match child.try_wait() {
                Ok(Some(status)) => {
                    exit_reason = format!("server exited ({status})");
                    break;
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(300)),
                Err(err) => {
                    exit_reason = format!("lost track of server process: {err}");
                    break;
                }
            }
        }
        shared.child_pid.store(0, Ordering::SeqCst);
        if shared.shutting_down.load(Ordering::SeqCst) {
            return CandidateOutcome::Shutdown;
        }
        if started.elapsed() >= STABLE_AFTER {
            restarts_used = 0;
        }
        restarts_used += 1;
        if restarts_used > config.max_restarts {
            return CandidateOutcome::Exhausted(format!(
                "{exit_reason}; giving up after {} restarts",
                config.max_restarts
            ));
        }
        set_status(
            app,
            shared,
            Status::Restarting {
                attempt: restarts_used,
            },
        );
        match wait_interruptible(shared, backoff(restarts_used), true) {
            Wake::Shutdown => return CandidateOutcome::Shutdown,
            Wake::Restart => return CandidateOutcome::RestartRequested,
            Wake::Timeout => continue,
        }
    }
}

fn backoff(attempt: u32) -> Duration {
    // 1s, 2s, 4s, 8s, then capped at 15s.
    Duration::from_secs((1u64 << attempt.saturating_sub(1).min(4)).min(15))
}

/// A server we did not start is answering: use it, never kill it. If it
/// later dies, fall through to spawning our own. Returns false on
/// shutdown.
fn watch_external_server(app: &AppHandle, shared: &Shared) -> bool {
    set_status(app, shared, Status::Running { external: true });
    on_server_ready(app, shared);
    let mut misses = 0;
    loop {
        match wait_interruptible(shared, Duration::from_secs(2), true) {
            Wake::Shutdown => return false,
            Wake::Restart => {
                // We cannot restart a process we do not own; reload the
                // UI against it instead.
                eprintln!(
                    "torra-desktop: restart requested but the server is external; \
                     reloading the UI only"
                );
                on_server_ready(app, shared);
            }
            Wake::Timeout => {}
        }
        if probe_ui(&shared.config) == Probe::Torra {
            misses = 0;
        } else {
            misses += 1;
            if misses >= 3 {
                eprintln!(
                    "torra-desktop: external server went away; starting our own"
                );
                return true;
            }
        }
    }
}

fn supervise(app: AppHandle, shared: Arc<Shared>) {
    let config = shared.config.clone();

    if !config.manage_server {
        // Attach-only mode: never spawn, just point the window at the
        // UI when it answers; tray Restart re-checks.
        loop {
            match probe_ui(&config) {
                Probe::Torra => {
                    set_status(
                        &app,
                        &shared,
                        Status::NotManaged(format!(
                            "Connected to the Torra UI at {} (server not managed by this app).",
                            config.ui_url
                        )),
                    );
                    on_server_ready(&app, &shared);
                }
                _ => {
                    set_status(
                        &app,
                        &shared,
                        Status::NotManaged(format!(
                            "No Torra UI answering at {} and TORRA_MANAGE_SERVER is off, \
                             so this app will not start one. Start `torra serve` yourself, \
                             then use Restart server in the tray.",
                            config.ui_url
                        )),
                    );
                }
            }
            match wait_for_restart(&shared) {
                Wake::Shutdown => return,
                _ => continue,
            }
        }
    }

    loop {
        if shared.shutting_down.load(Ordering::SeqCst) {
            return;
        }
        match probe_ui(&config) {
            Probe::Torra => {
                if !watch_external_server(&app, &shared) {
                    return;
                }
                continue;
            }
            Probe::Other => {
                set_status(
                    &app,
                    &shared,
                    Status::Failed(format!(
                        "{}:{} is already used by another program (not Torra). \
                         Free the port or set TORRA_UI_URL to another port, \
                         then use Restart server in the tray.",
                        config.host, config.port
                    )),
                );
                match wait_for_restart(&shared) {
                    Wake::Shutdown => return,
                    _ => continue,
                }
            }
            Probe::Down => {}
        }

        set_status(&app, &shared, Status::Starting);
        let candidates = discover_candidates(&app, &config);
        if candidates.is_empty() {
            let log_hint = shared
                .log_path
                .lock()
                .ok()
                .and_then(|slot| slot.clone())
                .map(|path| format!(" Server log: {}", path.display()))
                .unwrap_or_default();
            set_status(
                &app,
                &shared,
                Status::Failed(format!(
                    "no Torra server found: no TORRA_SERVER_CMD, no torra/torra-server \
                     binary next to the app or on PATH, and `python -m torrent_player.cli` \
                     is not importable. Install Torra or set TORRA_SERVER_CMD, then use \
                     Restart server in the tray.{log_hint}"
                )),
            );
            match wait_for_restart(&shared) {
                Wake::Shutdown => return,
                _ => continue,
            }
        }

        let mut last_error = String::new();
        let mut restart_cycle = false;
        for candidate in &candidates {
            match run_candidate(&app, &shared, candidate) {
                CandidateOutcome::Shutdown => return,
                CandidateOutcome::RestartRequested => {
                    restart_cycle = true;
                    break;
                }
                CandidateOutcome::NeverReady(reason) => {
                    eprintln!("torra-desktop: {reason}; trying next candidate");
                    last_error = reason;
                }
                CandidateOutcome::Exhausted(reason) => {
                    last_error = reason;
                    break;
                }
            }
        }
        if restart_cycle {
            continue;
        }
        let log_hint = shared
            .log_path
            .lock()
            .ok()
            .and_then(|slot| slot.clone())
            .map(|path| format!(" Server log: {}", path.display()))
            .unwrap_or_default();
        // If the UI was loaded, it now points at a dead server; send the
        // window back to the bundled fallback page so the failure is
        // visible and the Restart button is reachable. The fallback page
        // polls server_status on load, so the status set below is picked
        // up even if it arrives before the page finishes loading.
        if shared.ui_loaded.swap(false, Ordering::SeqCst) {
            if let Some(window) = app.get_webview_window("main") {
                let fallback = if cfg!(windows) {
                    "http://tauri.localhost/index.html"
                } else {
                    "tauri://localhost/index.html"
                };
                if let Ok(url) = fallback.parse::<tauri::Url>() {
                    let _ = window.navigate(url);
                }
            }
        }
        set_status(
            &app,
            &shared,
            Status::Failed(format!(
                "{last_error}. Use Restart server in the tray to try again.{log_hint}"
            )),
        );
        match wait_for_restart(&shared) {
            Wake::Shutdown => return,
            _ => continue,
        }
    }
}

// ---------------------------------------------------------------------------
// Deep links (torra://)
// ---------------------------------------------------------------------------

/// Push a deep link into the already-loaded web UI: update query + hash
/// (so hash/query routers see it) and fire a `torra:deeplink`
/// CustomEvent with the raw URL as `detail`.
fn deliver_deep_link_to_ui(app: &AppHandle, link: &str) {
    if let Some(window) = app.get_webview_window("main") {
        let payload = serde_json::to_string(link).unwrap_or_else(|_| "\"\"".to_string());
        let script = format!(
            "(function (u) {{ \
               try {{ \
                 var url = new URL(window.location.href); \
                 url.searchParams.set('deeplink', u); \
                 url.hash = 'deeplink=' + encodeURIComponent(u); \
                 history.pushState(null, '', url); \
                 window.dispatchEvent(new HashChangeEvent('hashchange')); \
               }} catch (e) {{}} \
               window.dispatchEvent(new CustomEvent('torra:deeplink', {{ detail: u }})); \
             }})({payload})"
        );
        let _ = window.eval(script);
    }
}

/// Entry point for every deep-link source (plugin event, single-instance
/// argv, first-launch argv). Non-torra URLs are ignored; duplicates
/// within 2s (plugin + single-instance can both report one click) are
/// delivered once.
fn handle_deep_link(app: &AppHandle, shared: &Shared, raw: &str) {
    let Ok(url) = raw.parse::<tauri::Url>() else {
        return;
    };
    if url.scheme() != "torra" {
        return;
    }
    let link = url.to_string();
    if let Ok(mut last) = shared.last_deep_link.lock() {
        if let Some((previous, at)) = last.as_ref() {
            if *previous == link && at.elapsed() < Duration::from_secs(2) {
                return;
            }
        }
        *last = Some((link.clone(), Instant::now()));
    }
    eprintln!("torra-desktop: deep link {link}");
    show_window(app);
    if shared.ui_loaded.load(Ordering::SeqCst) {
        deliver_deep_link_to_ui(app, &link);
    } else if let Ok(mut slot) = shared.pending_deep_link.lock() {
        *slot = Some(link);
    }
}

// ---------------------------------------------------------------------------
// System tray
// ---------------------------------------------------------------------------

fn build_tray(app: &AppHandle, shared: &Arc<Shared>) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "Show Torra", true, None::<&str>)?;
    let hide = MenuItem::with_id(app, "hide", "Hide window", true, None::<&str>)?;
    let restart = MenuItem::with_id(app, "restart-server", "Restart server", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "Quit Torra", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(
        app,
        &[
            &show as &dyn IsMenuItem<_>,
            &hide as &dyn IsMenuItem<_>,
            &sep1 as &dyn IsMenuItem<_>,
            &restart as &dyn IsMenuItem<_>,
            &sep2 as &dyn IsMenuItem<_>,
            &quit as &dyn IsMenuItem<_>,
        ],
    )?;

    let menu_shared = Arc::clone(shared);
    let click_shared = Arc::clone(shared);
    let mut builder = TrayIconBuilder::new()
        .tooltip("Torra")
        .menu(&menu)
        // Left click toggles the window; the menu is on right click
        // (on macOS the menu still opens on left click by platform
        // convention).
        .show_menu_on_left_click(false)
        .on_menu_event(move |app, event| match event.id.as_ref() {
            "show" => show_window(app),
            "hide" => hide_window(app),
            "restart-server" => {
                menu_shared.restart_requested.store(true, Ordering::SeqCst);
                show_window(app);
            }
            "quit" => {
                menu_shared.shutting_down.store(true, Ordering::SeqCst);
                kill_child_pid_sync(&menu_shared);
                app.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(move |tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let app = tray.app_handle();
                let visible = app
                    .get_webview_window("main")
                    .and_then(|window| window.is_visible().ok())
                    .unwrap_or(false);
                // Only hide on tray click when close-to-tray is on;
                // otherwise a click always just focuses the window.
                if visible && click_shared.config.close_to_tray {
                    hide_window(app);
                } else {
                    show_window(app);
                }
            }
        });
    if let Some(icon) = app.default_window_icon().cloned() {
        builder = builder.icon(icon);
    }
    builder.build(app)?;
    shared.tray_available.store(true, Ordering::SeqCst);
    Ok(())
}

// ---------------------------------------------------------------------------
// Commands for the bundled fallback page (local origin only; the remote
// web UI has no IPC access, see capabilities/default.json)
// ---------------------------------------------------------------------------

#[tauri::command]
fn restart_server(shared: State<'_, Arc<Shared>>) {
    shared.restart_requested.store(true, Ordering::SeqCst);
}

#[tauri::command]
fn server_status(shared: State<'_, Arc<Shared>>) -> String {
    shared.status_text()
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

fn main() {
    let app = tauri::Builder::default()
        // Single-instance first: a second launch forwards its argv
        // (including any torra:// URL) to this instance and exits.
        .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            let mut handled_link = false;
            if let Some(shared) = app.try_state::<Arc<Shared>>() {
                for arg in &argv {
                    if arg.starts_with("torra://") {
                        handle_deep_link(app, &shared, arg);
                        handled_link = true;
                    }
                }
            }
            if !handled_link {
                show_window(app);
            }
        }))
        .plugin(tauri_plugin_deep_link::init())
        .invoke_handler(tauri::generate_handler![restart_server, server_status])
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() != "main" {
                    return;
                }
                let app = window.app_handle();
                if let Some(shared) = app.try_state::<Arc<Shared>>() {
                    // Minimise to tray instead of quitting, but only
                    // when configured AND a tray icon really exists
                    // (otherwise the app would become unreachable).
                    if shared.config.close_to_tray
                        && shared.tray_available.load(Ordering::SeqCst)
                        && !shared.shutting_down.load(Ordering::SeqCst)
                    {
                        api.prevent_close();
                        let _ = window.hide();
                    }
                }
            }
        })
        .setup(|app| {
            let handle = app.handle().clone();
            let config_file = handle
                .path()
                .app_config_dir()
                .ok()
                .map(|dir| dir.join("config.json"));
            let config = load_config(config_file);
            let shared = Arc::new(Shared::new(config));
            app.manage(Arc::clone(&shared));

            // Server stdout/stderr go to <app log dir>/torra-server.log
            // (truncated when it grows past ~5 MB).
            if let Ok(log_dir) = handle.path().app_log_dir() {
                let _ = std::fs::create_dir_all(&log_dir);
                let log_path = log_dir.join("torra-server.log");
                if std::fs::metadata(&log_path)
                    .map(|m| m.len() > 5 * 1024 * 1024)
                    .unwrap_or(false)
                {
                    let _ = std::fs::remove_file(&log_path);
                }
                if let Ok(mut slot) = shared.log_path.lock() {
                    *slot = Some(log_path);
                }
            }

            // Deep links: runtime registration is needed on Windows /
            // Linux (dev builds, AppImage); macOS registers the scheme
            // from the bundle (plugins.deep-link in tauri.conf.json).
            #[cfg(any(windows, target_os = "linux"))]
            {
                if let Err(err) = handle.deep_link().register_all() {
                    eprintln!("torra-desktop: deep-link registration failed: {err}");
                }
            }
            {
                let link_shared = Arc::clone(&shared);
                let link_handle = handle.clone();
                handle.deep_link().on_open_url(move |event| {
                    for url in event.urls() {
                        handle_deep_link(&link_handle, &link_shared, &url.to_string());
                    }
                });
            }
            // First-launch deep link: plugin state and/or argv.
            // get_current() returns Result<Option<Vec<Url>>> in
            // tauri-plugin-deep-link 2.x.
            if let Ok(Some(urls)) = handle.deep_link().get_current() {
                for url in &urls {
                    handle_deep_link(&handle, &shared, &url.to_string());
                }
            }
            for arg in std::env::args().skip(1) {
                if arg.starts_with("torra://") {
                    handle_deep_link(&handle, &shared, &arg);
                }
            }

            // Window: straight to the UI if a server is already up,
            // otherwise the bundled fallback page until the supervisor
            // navigates us there.
            let already_up = probe_ui(&shared.config) == Probe::Torra;
            let target = if already_up {
                let pending = shared
                    .pending_deep_link
                    .lock()
                    .ok()
                    .and_then(|mut slot| slot.take());
                shared.ui_loaded.store(true, Ordering::SeqCst);
                WebviewUrl::External(ui_url_with_deep_link(
                    &shared.config,
                    pending.as_deref(),
                ))
            } else {
                WebviewUrl::App("index.html".into())
            };
            WebviewWindowBuilder::new(app, "main", target)
                .title("Torra")
                .inner_size(1280.0, 800.0)
                .min_inner_size(900.0, 600.0)
                .build()?;

            if let Err(err) = build_tray(&handle, &shared) {
                eprintln!(
                    "torra-desktop: system tray unavailable ({err}); \
                     close-to-tray disabled for this run"
                );
            }

            // Ctrl+C / SIGTERM in a terminal: stop the server too
            // instead of orphaning it in its own process group.
            {
                let signal_shared = Arc::clone(&shared);
                let _ = ctrlc::set_handler(move || {
                    signal_shared.shutting_down.store(true, Ordering::SeqCst);
                    kill_child_pid_sync(&signal_shared);
                    std::process::exit(0);
                });
            }

            let supervisor_shared = Arc::clone(&shared);
            std::thread::spawn(move || supervise(handle, supervisor_shared));
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Torra desktop");

    app.run(|app_handle, event| {
        if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit) {
            if let Some(shared) = app_handle.try_state::<Arc<Shared>>() {
                shared.shutting_down.store(true, Ordering::SeqCst);
                kill_child_pid_sync(&shared);
            }
        }
    });
}
