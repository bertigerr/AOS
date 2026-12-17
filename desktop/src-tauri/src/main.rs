#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::Mutex;

#[cfg(not(target_os = "windows"))]
use std::path::Path;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const WORKSPACE_OPS: &[&str] = &[
    "log_list",
    "log_search",
    "log_append",
    "log_update",
    "log_delete",
    "repos_list",
    "repo_connect",
    "tasks_list",
    "tasks_get",
    "tasks_create",
    "tasks_status",
    "subtask_add",
    "subtask_claim",
    "subtask_status",
    "subtask_deps",
    "decision_add",
    "ref_attach",
    "handoff_draft",
    "handoff_post",
    "comment_add",
    "task_seen",
    "task_share",
    "task_from_log",
    "tasks_sync",
];

#[cfg(target_os = "windows")]
#[derive(Default)]
struct WinBridgeConfig {
    wsl_distro: Option<String>,
    wsl_python: Option<String>,
    agentos_home: Option<String>,
    autostart_service: bool,
}

#[cfg(target_os = "windows")]
fn load_win_bridge_config() -> WinBridgeConfig {
    let mut cfg = WinBridgeConfig::default();

    // Optional local sidecar config next to esquadra.exe (never exposed to webview).
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            if let Ok(raw) = std::fs::read_to_string(dir.join("esquadra-bridge.json")) {
                if let Ok(val) = serde_json::from_str::<Value>(&raw) {
                    if let Some(s) = val.get("wsl_distro").and_then(Value::as_str) {
                        if !s.trim().is_empty() {
                            cfg.wsl_distro = Some(s.trim().to_string());
                        }
                    }
                    if let Some(s) = val.get("wsl_python").and_then(Value::as_str) {
                        if !s.trim().is_empty() {
                            cfg.wsl_python = Some(s.trim().to_string());
                        }
                    }
                    if let Some(s) = val.get("agentos_home").and_then(Value::as_str) {
                        if !s.trim().is_empty() {
                            cfg.agentos_home = Some(s.trim().to_string());
                        }
                    }
                    if let Some(b) = val.get("autostart_service").and_then(Value::as_bool) {
                        cfg.autostart_service = b;
                    }
                }
            }
        }
    }

    // Explicit env vars override sidecar values.
    if let Ok(v) = std::env::var("ESQUADRA_WSL_DISTRO") {
        if !v.trim().is_empty() {
            cfg.wsl_distro = Some(v.trim().to_string());
        }
    }
    if let Ok(v) = std::env::var("ESQUADRA_WSL_PYTHON") {
        if !v.trim().is_empty() {
            cfg.wsl_python = Some(v.trim().to_string());
        }
    }
    if let Ok(v) = std::env::var("ESQUADRA_AGENTOS_HOME") {
        if !v.trim().is_empty() {
            cfg.agentos_home = Some(v.trim().to_string());
        }
    } else if let Ok(v) = std::env::var("AGENTOS_HOME") {
        if v.trim().starts_with('/') {
            cfg.agentos_home = Some(v.trim().to_string());
        }
    }
    if let Ok(v) = std::env::var("ESQUADRA_AUTOSTART_SERVICE") {
        cfg.autostart_service = v.trim() == "1" || v.eq_ignore_ascii_case("true");
    }
    cfg
}

struct Bridge {
    child: Child,
    output: BufReader<ChildStdout>,
}

impl Bridge {
    #[cfg(not(target_os = "windows"))]
    fn open(module: &str) -> std::io::Result<Self> {
        let python = std::env::var_os("ESQUADRA_PYTHON").unwrap_or_else(|| "python3".into());
        let mut child = Command::new(python)
            .args(["-I", "-u", "-m", module])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
        let output = BufReader::new(child.stdout.take().unwrap());
        Ok(Self { child, output })
    }

    #[cfg(target_os = "windows")]
    fn open(module: &str) -> std::io::Result<Self> {
        // Direct Windows Python override (e.g., if running local Windows runtime).
        if let Ok(py) = std::env::var("ESQUADRA_PYTHON") {
            let trimmed = py.trim();
            if !trimmed.is_empty()
                && (trimmed.contains(':')
                    || trimmed.contains('\\')
                    || trimmed.to_ascii_lowercase().ends_with(".exe"))
            {
                let mut cmd = Command::new(trimmed);
                cmd.args(["-I", "-u", "-m", module])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .creation_flags(CREATE_NO_WINDOW);
                let mut child = cmd.spawn()?;
                let output = BufReader::new(child.stdout.take().unwrap());
                return Ok(Self { child, output });
            }
        }

        // Default Windows -> WSL2 bridge over shell-free wsl.exe --exec stdio pipe.
        let cfg = load_win_bridge_config();
        let mut cmd = Command::new("wsl.exe");
        if let Some(distro) = cfg.wsl_distro.as_deref() {
            cmd.args(["-d", distro]);
        }
        cmd.args(["--exec", "/usr/bin/env"]);
        if let Some(home) = cfg.agentos_home.as_deref() {
            if home.starts_with('/') && !home.contains('\n') && !home.contains('\0') {
                cmd.arg(format!("AGENTOS_HOME={home}"));
            }
        }
        if cfg.autostart_service {
            cmd.arg("ESQUADRA_AUTOSTART_SERVICE=1");
        }
        let python = cfg.wsl_python.as_deref().unwrap_or("python3");
        cmd.args([python, "-I", "-u", "-m", module])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);

        let mut child = cmd.spawn()?;
        let output = BufReader::new(child.stdout.take().unwrap());
        Ok(Self { child, output })
    }

    fn exchange(&mut self, request: Value) -> std::io::Result<Value> {
        writeln!(self.child.stdin.as_mut().unwrap(), "{request}")?;
        let mut line = String::new();
        self.output.read_line(&mut line)?;
        Ok(serde_json::from_str(&line)?)
    }
}

impl Drop for Bridge {
    fn drop(&mut self) {
        self.child.stdin.take();
        let _ = self.child.wait();
    }
}

static SESSION: Mutex<Option<Bridge>> = Mutex::new(None);
static WORKSPACE: Mutex<Option<Bridge>> = Mutex::new(None);

async fn call_session(request: Value) -> Result<Value, &'static str> {
    tauri::async_runtime::spawn_blocking(move || {
        let mut session = SESSION.try_lock().map_err(|_| "busy")?;
        if session.is_none() {
            *session = Some(Bridge::open("entity_adapters.desktop").map_err(|_| "runtime")?);
        }
        match session.as_mut().unwrap().exchange(request) {
            Ok(value) => Ok(value),
            Err(_) => {
                *session = None;
                Err("runtime")
            }
        }
    })
    .await
    .map_err(|_| "runtime")?
}

async fn call_workspace(request: Value) -> Result<Value, &'static str> {
    tauri::async_runtime::spawn_blocking(move || {
        let mut ws = WORKSPACE.lock().map_err(|_| "runtime")?;
        if ws.is_none() {
            *ws = Some(Bridge::open("entity_adapters.workspace_bridge").map_err(|_| "runtime")?);
        }
        match ws.as_mut().unwrap().exchange(request) {
            Ok(value) => Ok(value),
            Err(_) => {
                *ws = None;
                Err("runtime")
            }
        }
    })
    .await
    .map_err(|_| "runtime")?
}

#[tauri::command]
async fn history() -> Result<Value, &'static str> {
    call_session(json!({"op":"history"})).await
}

#[tauri::command]
async fn send_message(text: String, mirror: Option<bool>) -> Result<Value, &'static str> {
    if text.trim().is_empty() || text.len() > 65536 {
        return Err("invalid");
    }
    call_session(json!({"op":"send", "text":text, "mirror": mirror.unwrap_or(false)})).await
}

#[tauri::command]
async fn rotate_epoch() -> Result<Value, &'static str> {
    call_session(json!({"op":"rotate"})).await
}

#[tauri::command]
async fn log_telemetry(event: Value) -> Result<Value, &'static str> {
    call_session(json!({"op":"telemetry", "event": event})).await
}

#[tauri::command]
async fn probe_llm() -> Result<Value, &'static str> {
    call_session(json!({"op":"probe_llm"})).await
}

#[tauri::command]
async fn workspace_op(payload: Value) -> Result<Value, &'static str> {
    let op = payload
        .as_object()
        .and_then(|obj| obj.get("op"))
        .and_then(Value::as_str)
        .ok_or("invalid")?;
    if !WORKSPACE_OPS.contains(&op) {
        return Err("invalid");
    }
    let encoded = serde_json::to_string(&payload).map_err(|_| "invalid")?;
    if encoded.len() > 131_072 {
        return Err("invalid");
    }
    call_workspace(payload).await
}

fn spawn_first(candidates: &[(&str, &[&str])]) -> bool {
    for (program, args) in candidates {
        let mut cmd = Command::new(program);
        cmd.args(*args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(target_os = "windows")]
        if program.eq_ignore_ascii_case("cmd.exe") {
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        if cmd.spawn().is_ok() {
            return true;
        }
    }
    false
}

#[tauri::command]
async fn launch_tool(tool: String) -> Result<Value, &'static str> {
    // Strictly allowlisted host launchers only; never accept commands or paths from the webview.
    #[cfg(target_os = "windows")]
    let ok = match tool.as_str() {
        "browser" => spawn_first(&[
            ("cmd.exe", &["/C", "start", "", "https://duckduckgo.com"]),
            ("explorer.exe", &["https://duckduckgo.com"]),
        ]),
        "terminal" => spawn_first(&[
            ("wt.exe", &[]),
            ("cmd.exe", &["/C", "start", "", "wsl.exe"]),
        ]),
        _ => return Err("invalid"),
    };

    #[cfg(not(target_os = "windows"))]
    let ok = {
        let wsl = Path::new("/proc/sys/fs/binfmt_misc/WSLInterop").exists();
        match tool.as_str() {
            "browser" => {
                if wsl {
                    spawn_first(&[
                        ("wslview", &["https://duckduckgo.com"]),
                        ("/mnt/c/Windows/explorer.exe", &["https://duckduckgo.com"]),
                        ("xdg-open", &["https://duckduckgo.com"]),
                    ])
                } else {
                    spawn_first(&[("xdg-open", &["https://duckduckgo.com"])])
                }
            }
            "terminal" => {
                if wsl {
                    spawn_first(&[
                        ("wt.exe", &[]),
                        (
                            "/mnt/c/Windows/System32/cmd.exe",
                            &["/C", "start", "", "wsl.exe"],
                        ),
                        ("x-terminal-emulator", &[]),
                        ("xterm", &[]),
                    ])
                } else {
                    spawn_first(&[
                        ("x-terminal-emulator", &[]),
                        ("gnome-terminal", &[]),
                        ("konsole", &[]),
                        ("xterm", &[]),
                    ])
                }
            }
            _ => return Err("invalid"),
        }
    };

    if ok {
        Ok(json!({"ok": true, "tool": tool}))
    } else {
        Err("unavailable")
    }
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            history,
            send_message,
            rotate_epoch,
            log_telemetry,
            probe_llm,
            workspace_op,
            launch_tool
        ])
        .run(tauri::generate_context!())
        .expect("Cannot launch Esquadra");
}
