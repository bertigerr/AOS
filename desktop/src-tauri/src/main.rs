#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::Mutex;

struct Bridge {
    child: Child,
    output: BufReader<ChildStdout>,
}

impl Bridge {
    fn open() -> std::io::Result<Self> {
        let python = std::env::var_os("ESQUADRA_PYTHON").unwrap_or_else(|| "python3".into());
        let mut child = Command::new(python)
            .args(["-I", "-u", "-m", "entity_adapters.desktop"])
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

async fn call(request: Value) -> Result<Value, &'static str> {
    tauri::async_runtime::spawn_blocking(move || {
        let mut session = SESSION.try_lock().map_err(|_| "busy")?;
        if session.is_none() {
            *session = Some(Bridge::open().map_err(|_| "runtime")?);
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
    call(json!({"op":"history"})).await
}

#[tauri::command]
async fn send_message(text: String, mirror: Option<bool>) -> Result<Value, &'static str> {
    if text.trim().is_empty() || text.len() > 65536 {
        return Err("invalid");
    }
    call(json!({"op":"send", "text":text, "mirror": mirror.unwrap_or(false)})).await
}

#[tauri::command]
async fn rotate_epoch() -> Result<Value, &'static str> {
    call(json!({"op":"rotate"})).await
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            history,
            send_message,
            rotate_epoch
        ])
        .run(tauri::generate_context!())
        .expect("Cannot launch Esquadra");
}
