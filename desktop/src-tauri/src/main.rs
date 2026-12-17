#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::Mutex;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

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

async fn call_session(request: Value) -> Result<Value, &'static str> {
// A second IPC call waits for the first one instead of reporting a false "another terminal" busy.
    tauri::async_runtime::spawn_blocking(move || {
        let mut session = SESSION.lock().map_err(|_| "runtime")?;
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
async fn probe_llm() -> Result<Value, &'static str> {
    call_session(json!({"op":"probe_llm"})).await
}

#[tauri::command]
async fn setup_state() -> Result<Value, &'static str> {
    call_session(json!({"op":"setup_state"})).await
}

#[tauri::command]
async fn setup_models(provider: String, base_url: String, api_key: String) -> Result<Value, &'static str> {
    if api_key.len() > 4096 || provider.len() > 32 {
        return Err("invalid");
    }
    call_session(json!({"op":"setup_models", "provider":provider, "base_url":base_url, "api_key":api_key})).await
}

#[tauri::command]
async fn setup_save(
    provider: String,
    model: String,
    base_url: String,
    api_key: String,
) -> Result<Value, &'static str> {
    if model.len() > 200 || api_key.len() > 4096 || provider.len() > 32 {
        return Err("invalid");
    }
    call_session(json!({
        "op":"setup_save", "provider":provider, "model":model, "base_url":base_url, "api_key":api_key
    }))
    .await
}

#[tauri::command]
async fn setup_authorize(proof: String) -> Result<Value, &'static str> {
    call_session(json!({"op":"setup_authorize", "proof":proof})).await
}

#[tauri::command]
async fn setup_chatgpt_start() -> Result<Value, &'static str> {
    call_session(json!({"op":"setup_chatgpt_start"})).await
}

#[tauri::command]
async fn setup_chatgpt_poll() -> Result<Value, &'static str> {
    call_session(json!({"op":"setup_chatgpt_poll"})).await
}

#[tauri::command]
async fn setup_chatgpt_finish(model: String) -> Result<Value, &'static str> {
    if model.len() > 200 {
        return Err("invalid");
    }
    call_session(json!({"op":"setup_chatgpt_finish", "model":model})).await
}

#[tauri::command]
async fn setup_intro_state() -> Result<Value, &'static str> {
    call_session(json!({"op":"setup_intro_state"})).await
}

#[tauri::command]
async fn setup_intro_save(identity: Value, profile: Value, crash: Option<bool>) -> Result<Value, &'static str> {
    if identity.to_string().len() > 512 || profile.to_string().len() > 1024 {
        return Err("invalid");
    }
    call_session(json!({
        "op":"setup_intro_save", "identity":identity, "profile":profile, "crash":crash
    }))
    .await
}

#[tauri::command]
async fn setup_intro_skip() -> Result<Value, &'static str> {
    call_session(json!({"op":"setup_intro_skip"})).await
}

/// Open the one-time local ChatGPT sign-in launch URL in the system browser.
#[tauri::command]
fn open_url(url: String) -> Result<(), &'static str> {
    if !url.starts_with("http://127.0.0.1:") || url.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err("invalid");
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("cmd")
            .args(["/C", "start", "", &url])
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|_| "runtime")?;
    }
    #[cfg(not(target_os = "windows"))]
    {
        Command::new("xdg-open").arg(&url).spawn().map_err(|_| "runtime")?;
    }
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            history,
            send_message,
            rotate_epoch,
            probe_llm,
            setup_state,
            setup_models,
            setup_save,
            setup_authorize,
            setup_chatgpt_start,
            setup_chatgpt_poll,
            setup_chatgpt_finish,
            setup_intro_state,
            setup_intro_save,
            setup_intro_skip,
            open_url
        ])
        .run(tauri::generate_context!())
        .expect("Cannot launch Esquadra");
}
