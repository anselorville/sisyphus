use std::{
    fs::{self, OpenOptions},
    net::{SocketAddr, TcpStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

use serde::Serialize;
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Emitter, Manager, RunEvent, State, WindowEvent,
};

const BACKEND_PORT: u16 = 7860;
const SIDECAR_PORT: u16 = 7861;
const GATEWAY_PORT: u16 = 7862;

const SIDECAR_LOG: &str = "/tmp/sisyphus-sidecar.log";
const GATEWAY_LOG: &str = "/tmp/sisyphus-gateway.log";
const BACKEND_LOG: &str = "/tmp/sisyphus-backend.log";

#[derive(Default)]
struct ManagedStack {
    children: Mutex<Vec<Child>>,
}

impl ManagedStack {
    fn push(&self, child: Child) {
        if let Ok(mut guard) = self.children.lock() {
            guard.push(child);
        }
    }

    fn stop_managed(&self) {
        if let Ok(mut guard) = self.children.lock() {
            for mut child in guard.drain(..) {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct BackendStackStatus {
    pub workspace_root: String,
    pub sidecar_up: bool,
    pub gateway_up: bool,
    pub backend_up: bool,
}

fn is_port_open(port: u16) -> bool {
    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    TcpStream::connect_timeout(&addr, Duration::from_millis(180)).is_ok()
}

fn wait_port_state(port: u16, want_open: bool, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if is_port_open(port) == want_open {
            return true;
        }
        thread::sleep(Duration::from_millis(120));
    }
    is_port_open(port) == want_open
}

fn is_valid_workspace(dir: &Path) -> bool {
    dir.join("app").join("server.py").is_file() && dir.join("agent-runtime").is_dir()
}

fn resolve_workspace_root() -> Option<PathBuf> {
    // 1. Explicit env override
    if let Ok(raw) = std::env::var("SISYPHUS_ROOT") {
        let p = PathBuf::from(raw.trim());
        if is_valid_workspace(&p) {
            return Some(p);
        }
    }

    // 2. User config file ~/.config/sisyphus/root
    if let Ok(home) = std::env::var("HOME") {
        let cfg = PathBuf::from(home).join(".config/sisyphus/root");
        if let Ok(text) = fs::read_to_string(cfg) {
            let p = PathBuf::from(text.trim());
            if is_valid_workspace(&p) {
                return Some(p);
            }
        }
    }

    // 3. Compile-time workspace root baked by build.rs (works when .app is moved to /Applications)
    if let Some(baked) = option_env!("SISYPHUS_WORKSPACE_ROOT") {
        let p = PathBuf::from(baked);
        if is_valid_workspace(&p) {
            return Some(p);
        }
    }

    // 4. Ancestor scan from current working dir or executable path
    if let Ok(cwd) = std::env::current_dir() {
        for anc in cwd.ancestors() {
            if is_valid_workspace(anc) {
                return Some(anc.to_path_buf());
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        for anc in exe.ancestors() {
            if is_valid_workspace(anc) {
                return Some(anc.to_path_buf());
            }
        }
    }

    None
}

fn find_executable(name: &str, extra_dirs: &[PathBuf]) -> PathBuf {
    let mut dirs: Vec<PathBuf> = extra_dirs.to_vec();
    if let Ok(path_var) = std::env::var("PATH") {
        dirs.extend(std::env::split_paths(&path_var));
    }
    if let Ok(home) = std::env::var("HOME") {
        dirs.push(PathBuf::from(&home).join(".local/bin"));
        dirs.push(PathBuf::from(&home).join(".nvm/current/bin"));
    }
    dirs.push(PathBuf::from("/opt/homebrew/bin"));
    dirs.push(PathBuf::from("/usr/local/bin"));

    // Scan /data/nvm/versions/node/*/bin if present on this Mac
    if let Ok(entries) = fs::read_dir("/data/nvm/versions/node") {
        let mut versions: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path().join("bin"))
            .filter(|p| p.is_dir())
            .collect();
        versions.sort();
        versions.reverse();
        dirs.extend(versions);
    }

    for dir in dirs {
        let candidate = dir.join(name);
        if candidate.is_file() {
            return candidate;
        }
    }
    PathBuf::from(name)
}

fn spawn_with_log(
    program: &Path,
    args: &[&str],
    cwd: &Path,
    log_path: &str,
) -> Result<Child, String> {
    let log_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_path)
        .map_err(|e| format!("open log {log_path}: {e}"))?;
    let log_err = log_file
        .try_clone()
        .map_err(|e| format!("clone log fd {log_path}: {e}"))?;

    // macOS GUI apps inherit a minimal PATH (/usr/bin:/bin); enrich PATH so child tools find node/uv/python.
    let mut path_parts: Vec<String> = vec![
        "/opt/homebrew/bin".into(),
        "/usr/local/bin".into(),
        "/usr/bin".into(),
        "/bin".into(),
    ];
    if let Ok(home) = std::env::var("HOME") {
        path_parts.insert(0, format!("{home}/.local/bin"));
    }
    if let Ok(cur) = std::env::var("PATH") {
        if !cur.is_empty() {
            path_parts.push(cur);
        }
    }

    Command::new(program)
        .args(args)
        .current_dir(cwd)
        .env("PATH", path_parts.join(":"))
        .stdin(Stdio::null())
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_err))
        .spawn()
        .map_err(|e| format!("spawn {} failed: {e}", program.display()))
}

fn stop_listening_pid_if_owned(port: u16, root: &Path) {
    let Ok(out) = Command::new("lsof")
        .args(["-tiTCP", &format!(":{port}"), "-sTCP:LISTEN"])
        .output()
    else {
        return;
    };
    let root_str = root.to_string_lossy();
    let pids = String::from_utf8_lossy(&out.stdout);
    for pid in pids.split_whitespace() {
        let Ok(ps_out) = Command::new("ps")
            .args(["-o", "command=", "-p", pid])
            .output()
        else {
            continue;
        };
        let cmd = String::from_utf8_lossy(&ps_out.stdout);
        let owned = cmd.contains(root_str.as_ref())
            || cmd.contains("sisyphus-model-gateway")
            || cmd.contains("app.server")
            || cmd.contains("agent-runtime/dist/index.js");
        if owned {
            let _ = Command::new("kill").args(["-TERM", pid]).status();
        }
    }
}

fn ensure_backend_stack_inner(stack: &ManagedStack) -> Result<BackendStackStatus, String> {
    let root = resolve_workspace_root()
        .ok_or_else(|| "未找到 Sisyphus 工程目录（可通过 SISYPHUS_ROOT 或 ~/.config/sisyphus/root 指定）".to_string())?;

    // 1. Agent-runtime sidecar (:7861)
    if !is_port_open(SIDECAR_PORT) {
        let entry = root.join("agent-runtime/dist/index.js");
        if entry.is_file() {
            let node = find_executable("node", &[]);
            if let Ok(child) = spawn_with_log(
                &node,
                &[entry.to_string_lossy().as_ref()],
                &root,
                SIDECAR_LOG,
            ) {
                stack.push(child);
                let _ = wait_port_state(SIDECAR_PORT, true, Duration::from_secs(6));
            }
        }
    }

    // 2. Rust model-gateway (:7862)
    if !is_port_open(GATEWAY_PORT) {
        let bin = root.join("model-gateway/target/release/sisyphus-model-gateway");
        if bin.is_file() {
            if let Ok(child) = spawn_with_log(&bin, &[], &root, GATEWAY_LOG) {
                stack.push(child);
                let _ = wait_port_state(GATEWAY_PORT, true, Duration::from_secs(5));
            }
        }
    }

    // 3. Python media-plane backend (:7860)
    if !is_port_open(BACKEND_PORT) {
        let venv_py = root.join(".venv/bin/python3");
        let python = if venv_py.is_file() {
            venv_py
        } else {
            find_executable("python3", &[])
        };
        let child = spawn_with_log(&python, &["-m", "app.server"], &root, BACKEND_LOG)?;
        stack.push(child);
        let _ = wait_port_state(BACKEND_PORT, true, Duration::from_secs(10));
    }

    Ok(BackendStackStatus {
        workspace_root: root.to_string_lossy().to_string(),
        sidecar_up: is_port_open(SIDECAR_PORT),
        gateway_up: is_port_open(GATEWAY_PORT),
        backend_up: is_port_open(BACKEND_PORT),
    })
}

fn restart_backend_stack_inner(stack: &ManagedStack) -> Result<String, String> {
    let root = resolve_workspace_root()
        .ok_or_else(|| "未找到 Sisyphus 工程目录".to_string())?;

    stack.stop_managed();
    for port in [BACKEND_PORT, GATEWAY_PORT, SIDECAR_PORT] {
        stop_listening_pid_if_owned(port, &root);
        let _ = wait_port_state(port, false, Duration::from_secs(4));
    }

    let status = ensure_backend_stack_inner(stack)?;
    Ok(format!(
        "本地服务已重启（媒体平面:{} · 语音网关:{} · 大脑:{}）",
        if status.backend_up { "在线" } else { "启动中" },
        if status.gateway_up { "在线" } else { "未启用" },
        if status.sidecar_up { "在线" } else { "未启用" },
    ))
}

#[tauri::command]
fn get_backend_stack_status() -> BackendStackStatus {
    let root = resolve_workspace_root()
        .map(|p| p.to_string_lossy().to_string())
        .unwrap_or_default();
    BackendStackStatus {
        workspace_root: root,
        sidecar_up: is_port_open(SIDECAR_PORT),
        gateway_up: is_port_open(GATEWAY_PORT),
        backend_up: is_port_open(BACKEND_PORT),
    }
}

#[tauri::command]
async fn restart_backend_stack(stack: State<'_, Arc<ManagedStack>>) -> Result<String, String> {
    let stack = Arc::clone(stack.inner());
    tauri::async_runtime::spawn_blocking(move || restart_backend_stack_inner(&stack))
        .await
        .map_err(|e| format!("重启任务异常: {e}"))?
}

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

fn setup_tray(app: &AppHandle, stack: Arc<ManagedStack>) -> tauri::Result<()> {
    let show_item = MenuItem::with_id(app, "show", "显示 Sisyphus 主窗口", true, None::<&str>)?;
    let settings_item = MenuItem::with_id(app, "settings", "配置中心（密钥 / 硬件接入）", true, None::<&str>)?;
    let restart_item = MenuItem::with_id(app, "restart", "重启本地服务（大脑 / 网关 / 媒体）", true, None::<&str>)?;
    let logs_item = MenuItem::with_id(app, "logs", "查看后端日志 (/tmp)", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit_keep = MenuItem::with_id(app, "quit_keep_serve", "退出窗口（保留后台 Serve）", true, None::<&str>)?;
    let quit_all = MenuItem::with_id(app, "quit_stop_all", "完全退出并停止本地服务", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &show_item,
            &settings_item,
            &restart_item,
            &logs_item,
            &sep,
            &quit_keep,
            &quit_all,
        ],
    )?;

    let mut builder = TrayIconBuilder::with_id("sisyphus-tray")
        .menu(&menu)
        .tooltip("Sisyphus · Marcus 语音助手 / 硬件 Serve")
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        })
        .on_menu_event(move |app, event| match event.id.as_ref() {
            "show" => show_main_window(app),
            "settings" => {
                show_main_window(app);
                let _ = app.emit("sisyphus://open-settings", ());
            }
            "restart" => {
                let s = Arc::clone(&stack);
                thread::spawn(move || {
                    let _ = restart_backend_stack_inner(&s);
                });
            }
            "logs" => {
                let _ = Command::new("open").arg(BACKEND_LOG).spawn();
            }
            "quit_keep_serve" => {
                // Intentionally leave backend processes running for ESP32 hardware Serve.
                app.exit(0);
            }
            "quit_stop_all" => {
                if let Some(root) = resolve_workspace_root() {
                    stack.stop_managed();
                    for port in [BACKEND_PORT, GATEWAY_PORT, SIDECAR_PORT] {
                        stop_listening_pid_if_owned(port, &root);
                    }
                } else {
                    stack.stop_managed();
                }
                app.exit(0);
            }
            _ => {}
        });

    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let stack = Arc::new(ManagedStack::default());
    let setup_stack = Arc::clone(&stack);

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .manage(Arc::clone(&stack))
        .invoke_handler(tauri::generate_handler![
            get_backend_stack_status,
            restart_backend_stack
        ])
        .setup(move |app| {
            setup_tray(app.handle(), Arc::clone(&setup_stack))?;

            // Auto-start local Sisyphus services in the background if not already running.
            let boot_stack = Arc::clone(&setup_stack);
            thread::spawn(move || {
                let _ = ensure_backend_stack_inner(&boot_stack);
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            // Close button hides to menu bar tray so ESP32 hardware Serve stays uninterrupted.
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building Sisyphus desktop application");

    app.run(|app_handle, event| {
        #[cfg(target_os = "macos")]
        if let RunEvent::Reopen {
            has_visible_windows,
            ..
        } = event
        {
            if !has_visible_windows {
                show_main_window(app_handle);
            }
        }
        #[cfg(not(target_os = "macos"))]
        let _ = (app_handle, event);
    });
}
