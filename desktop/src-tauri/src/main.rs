#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::Mutex;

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

struct Bridge {
    child: Child,
    output: BufReader<ChildStdout>,
}

impl Bridge {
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

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            history,
            send_message,
            rotate_epoch,
            workspace_op
        ])
        .run(tauri::generate_context!())
        .expect("Cannot launch Esquadra");
}
