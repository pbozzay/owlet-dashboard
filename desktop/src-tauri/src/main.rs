// Owlet Dashboard desktop shell: spawns the bundled owlet-server sidecar,
// waits for it to come up on 127.0.0.1:8877, then opens a window on it.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::fs::OpenOptions;
use std::io::Write;
use std::net::TcpStream;
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use tauri::Manager;
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;

#[cfg(windows)]
mod windows_tray;
#[cfg(windows)]
mod windows_desktops;

const SERVER_ADDR: (&str, u16) = ("127.0.0.1", 8877);
const MINI_PATH: &str = "/desktop/mini/player";
const MINI_LEGACY_PATH: &str = "/desktop/mini";
const MINI_MIN_HEIGHT: f64 = 140.0;
const MINI_DEFAULT_HEIGHT: f64 = 144.0;
const MINI_DRAG_SIGNAL: &str = "owlet:desktop:mini-drag";
const MINI_CLOSE_SIGNAL: &str = "owlet:desktop:mini-close";

#[cfg(windows)]
fn is_sample_origin(page: &tauri::Url) -> bool {
    page.scheme() == "http" && page.host_str() == Some("localhost") && page.port() == Some(8878)
}

struct ServerProcess(Mutex<Option<(CommandChild, u16)>>);

struct FullWindow {
    size: tauri::PhysicalSize<u32>,
    position: tauri::PhysicalPosition<i32>,
    maximized: bool,
    decorated: bool,
    #[cfg(windows)]
    menu_visible: bool,
}

#[derive(Default)]
struct ViewMode(Mutex<Option<FullWindow>>, Mutex<Option<tauri::LogicalSize<f64>>>);

/// The Windows player follows the physical pointer only while the primary
/// button is held after a drag on its header. No navigation or IPC capability.
#[cfg(windows)]
fn start_windows_mini_drag(win: tauri::WebviewWindow) {
    use std::sync::atomic::{AtomicBool, Ordering};
    use windows::Win32::Foundation::POINT;
    use windows::Win32::UI::Input::KeyboardAndMouse::{GetAsyncKeyState, VK_LBUTTON};
    use windows::Win32::UI::WindowsAndMessaging::GetCursorPos;
    static DRAGGING: AtomicBool = AtomicBool::new(false);

    let held = || unsafe { GetAsyncKeyState(VK_LBUTTON.0 as i32) } < 0;
    let mut origin = POINT::default();
    let Ok(position) = win.outer_position() else { return };
    if !held() || unsafe { GetCursorPos(&mut origin) }.is_err()
        || DRAGGING.swap(true, Ordering::AcqRel)
    {
        return;
    }
    log_line("Windows Mini header drag started");
    std::thread::spawn(move || {
        let deadline = std::time::Instant::now() + Duration::from_secs(30);
        let mut last = origin;
        while held() && std::time::Instant::now() < deadline
            && win.state::<ViewMode>().0.lock().unwrap().is_some()
        {
            let mut cursor = POINT::default();
            if unsafe { GetCursorPos(&mut cursor) }.is_err() {
                break;
            }
            if (cursor.x, cursor.y) != (last.x, last.y) {
                let next = tauri::PhysicalPosition::new(
                    position.x.saturating_add(cursor.x.saturating_sub(origin.x)),
                    position.y.saturating_add(cursor.y.saturating_sub(origin.y)),
                );
                if win.set_position(next).is_err() {
                    break;
                }
                last = cursor;
            }
            std::thread::sleep(Duration::from_millis(16));
        }
        DRAGGING.store(false, Ordering::Release);
    });
}

#[cfg(windows)]
fn install_windows_mini_drag(win: &tauri::WebviewWindow) {
    use webview2_com::{take_pwstr, WebMessageReceivedEventHandler};
    use windows::core::PWSTR;
    let app = win.app_handle().clone();
    let label = win.label().to_owned();
    if let Err(err) = win.with_webview(move |view| {
        let install = || -> windows::core::Result<()> {
            let webview = unsafe { view.controller().CoreWebView2()? };
            let mut token = 0;
            let handler = WebMessageReceivedEventHandler::create(Box::new(move |_, args| {
                let Some(args) = args else { return Ok(()) };
                let mut value = PWSTR::null();
                if unsafe { args.TryGetWebMessageAsString(&mut value) }.is_err() {
                    return Ok(());
                }
                let signal = take_pwstr(value);
                let desktop_pin = matches!(signal.as_str(),
                    "owlet:desktop:read-pin" | "owlet:desktop:pin" | "owlet:desktop:unpin");
                if signal != MINI_DRAG_SIGNAL && signal != MINI_CLOSE_SIGNAL
                    && signal != "owlet:desktop:tray-page-ready" && !desktop_pin
                {
                    return Ok(());
                }
                let mut source = PWSTR::null();
                unsafe { args.Source(&mut source)? };
                let Ok(url) = tauri::Url::parse(&take_pwstr(source)) else { return Ok(()) };
                let Some(win) = active_window(&app).filter(|win| win.label() == label) else { return Ok(()) };
                if signal == "owlet:desktop:tray-page-ready" {
                    windows_tray::page_loaded(&win, &url);
                    return Ok(());
                }
                if !matches!(url.path(), MINI_PATH | MINI_LEGACY_PATH) {
                    return Ok(());
                }
                if signal == MINI_CLOSE_SIGNAL {
                    if win.url().ok().as_ref() == Some(&url) {
                        close_mini_window(&win);
                    }
                    return Ok(());
                }
                let mode = win.state::<ViewMode>();
                if mode.0.lock().unwrap().is_none() || win.url().ok().as_ref() != Some(&url) {
                    return Ok(());
                }
                if desktop_pin {
                    let pin = windows_desktops::is_pinned(&win);
                    let desired = match signal.as_str() {
                        "owlet:desktop:pin" => true,
                        "owlet:desktop:unpin" => false,
                        _ => pin,
                    };
                    if desired == pin {
                        windows_desktops::report(&win, pin, false);
                    } else {
                        let app = app.clone();
                        let dispatch = app.clone();
                        let _ = dispatch.run_on_main_thread(move || {
                            // WebView2 callbacks must unwind before creating or destroying a webview.
                            if active_window(&app).is_some_and(|active| active.label() == win.label()
                                && active.url().ok().as_ref() == Some(&url))
                            {
                                windows_desktops::replace(&win, url, desired);
                            }
                        });
                    }
                } else {
                    start_windows_mini_drag(win.clone());
                }
                Ok(())
            }));
            unsafe { webview.add_WebMessageReceived(&handler, &mut token) }
        };
        if let Err(err) = install() {
            log_line(&format!("WebView2 Mini header drag unavailable: {err}"));
        }
    }) {
        log_line(&format!("could not install Mini header drag: {err}"));
    }
}

fn close_mini_window(win: &tauri::WebviewWindow) {
    let app = win.app_handle().clone();
    let label = win.label().to_owned();
    let _ = app.clone().run_on_main_thread(move || {
        let Some(win) = active_window(&app).filter(|active| active.label() == label) else { return };
        let mini = win.state::<ViewMode>().0.lock().unwrap().is_some();
        if mini && win.url().is_ok_and(|page| matches!(page.scheme(), "http" | "https")
                && matches!(page.path(), MINI_PATH | MINI_LEGACY_PATH))
        {
            // Dispatch CloseRequested just like the full dashboard frame;
            // the existing opt-out, tray notification and saved placement apply.
            if let Err(err) = win.close() {
                log_line(&format!("could not close Mini Mode: {err}"));
            }
        }
    });
}

fn mini_position_file() -> PathBuf {
    desktop_state_dir().join("mini-position.json")
}

fn remember_mini_position(win: &tauri::WebviewWindow) {
    let Ok(position) = win.outer_position() else { return };
    let file = mini_position_file();
    let Some(parent) = file.parent() else { return };
    if std::fs::create_dir_all(parent).is_ok() {
        let data = serde_json::json!([position.x, position.y]).to_string();
        let staging = file.with_extension("tmp");
        if std::fs::write(&staging, data).is_ok() {
            let _ = std::fs::rename(staging, file);
        }
    }
}

fn place_mini(win: &tauri::WebviewWindow, size: tauri::LogicalSize<f64>) {
    let saved = std::fs::read(mini_position_file()).ok()
        .and_then(|data| serde_json::from_slice::<[i32; 2]>(&data).ok());
    let saved_monitor = saved.and_then(|[x, y]| {
        // Do not use the nearest monitor: a disconnected display should not
        // leave the card parked along the wrong edge of a remaining display.
        win.available_monitors().ok()?.into_iter().find(|monitor| {
            let area = monitor.work_area();
            let (x, y) = (i64::from(x), i64::from(y));
            let (left, top) = (i64::from(area.position.x), i64::from(area.position.y));
            x >= left && x < left + i64::from(area.size.width)
                && y >= top && y < top + i64::from(area.size.height)
        })
    });
    let restore = saved_monitor.is_some();
    let target = saved_monitor
        .or_else(|| win.current_monitor().ok().flatten())
        .or_else(|| win.primary_monitor().ok().flatten());
    let Some(target) = target else { let _ = win.set_size(size); return };
    let area = target.work_area();
    let px = size.to_physical::<u32>(target.scale_factor());
    let margin = (16.0 * target.scale_factor()).round() as i64;
    let left = i64::from(area.position.x);
    let top = i64::from(area.position.y);
    // When restoring on a different DPI display, move to that display before
    // sizing so Windows accounts for its frame at the destination scale.
    if let Some([x, y]) = saved.filter(|_| restore) {
        let _ = win.set_position(tauri::PhysicalPosition::new(x, y));
    }
    let _ = win.set_size(px);
    // set_size sets the client area. Tao adds an invisible resize frame on
    // Windows, so fit the measured outer bounds instead of the client size.
    let frame = win.outer_size().unwrap_or(px);
    let right = left + i64::from(area.size.width.saturating_sub(frame.width));
    let bottom = top + i64::from(area.size.height.saturating_sub(frame.height));
    let (x, y) = if restore {
        let [x, y] = saved.unwrap();
        (i64::from(x).clamp(left, right), i64::from(y).clamp(top, bottom))
    } else {
        ((right - margin).max(left), (bottom - margin).max(top))
    };
    let _ = win.set_position(tauri::PhysicalPosition::new(x as i32, y as i32));
}

fn set_mini_topmost(win: &tauri::WebviewWindow, topmost: bool) {
    if let Err(err) = win.set_always_on_top(topmost) {
        log_line(&format!("could not change Mini always-on-top: {err}"));
    }
    #[cfg(windows)]
    {
        use windows::Win32::UI::WindowsAndMessaging::{
            SetWindowPos, HWND_NOTOPMOST, HWND_TOPMOST, SWP_NOACTIVATE, SWP_NOMOVE,
            SWP_NOOWNERZORDER, SWP_NOSIZE,
        };
        // Keep the Tauri state above, then explicitly apply it to this HWND.
        // Windows 11 client CI showed borderless Mini without TOPMOST even
        // though the runtime's setter returned Ok.
        let Ok(hwnd) = win.hwnd() else { return };
        let order = if topmost { HWND_TOPMOST } else { HWND_NOTOPMOST };
        if let Err(err) = unsafe { SetWindowPos(
            hwnd, Some(order), 0, 0, 0, 0,
            SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOOWNERZORDER,
        ) } {
            log_line(&format!("could not set native Mini always-on-top: {err}"));
        }
    }
}

/// The WebView keeps its origin and session. Only native code can resize/pin
/// the window, so a remote dashboard never needs extra IPC permissions.
fn sync_view_mode(win: &tauri::WebviewWindow, mini: bool) {
    let mode = win.state::<ViewMode>();
    if mini {
        {
            let mut previous = mode.0.lock().unwrap();
            if previous.is_some() {
                return;
            }
            let (Ok(size), Ok(position)) = (win.inner_size(), win.outer_position()) else {
                return;
            };
            *previous = Some(FullWindow {
                size,
                position,
                maximized: win.is_maximized().unwrap_or(false),
                decorated: win.is_decorated().unwrap_or(true),
                #[cfg(windows)]
                menu_visible: win.is_menu_visible().unwrap_or(true),
            });
        }
        let _ = win.unmaximize();
        #[cfg(windows)]
        let _ = win.hide_menu();
        if let Err(err) = win.set_decorations(false) {
            log_line(&format!("could not hide Mini Mode decorations: {err}"));
        }
        let _ = win.set_min_size(Some(tauri::LogicalSize::new(270.0, MINI_MIN_HEIGHT)));
        let _ = win.set_max_size(Some(tauri::LogicalSize::new(720.0, 480.0)));
        let initial_size = mode.1.lock().unwrap().unwrap_or(tauri::LogicalSize::new(350.0, MINI_DEFAULT_HEIGHT));
        place_mini(win, initial_size);
        set_mini_topmost(win, true);
    } else {
        restore_full_window(win, win);
    }
}

fn restore_full_window(win: &tauri::WebviewWindow, mini: &tauri::WebviewWindow) {
    let mode = win.state::<ViewMode>();
    let previous = mode.0.lock().unwrap().take();
    if let Some(previous) = previous {
        remember_mini_position(mini);
        if let (Ok(size), Ok(scale)) = (mini.inner_size(), mini.scale_factor()) {
            let logical = size.to_logical::<f64>(scale);
            *mode.1.lock().unwrap() = Some(tauri::LogicalSize::new(
                logical.width.clamp(270.0, 720.0), logical.height.clamp(MINI_MIN_HEIGHT, 480.0),
            ));
        }
        let _ = win.set_min_size(None::<tauri::Size>);
        let _ = win.set_max_size(None::<tauri::Size>);
        set_mini_topmost(win, false);
        let _ = win.set_decorations(previous.decorated);
        #[cfg(windows)]
        if previous.menu_visible {
            let _ = win.show_menu();
        }
        if previous.maximized {
            let _ = win.maximize();
        } else {
            let _ = win.set_position(previous.position);
            let _ = win.set_size(previous.size);
        }
    }
}


fn desktop_state_dir() -> PathBuf {
    #[cfg(target_os = "macos")]
    let dir = std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join("Library/Application Support/Owlet Dashboard");
    #[cfg(not(target_os = "macos"))]
    let dir = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join("owlet-dashboard");
    dir
}

/// Breadcrumbs for "it ran but nothing appeared" reports — a windowed-subsystem
/// exe has no console, so failures are invisible without this.
fn log_line(msg: &str) {
    let dir = desktop_state_dir();
    let _ = std::fs::create_dir_all(&dir);
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(dir.join("desktop.log")) {
        let ts = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
        let _ = writeln!(file, "[{ts}] {msg}");
    }
}

fn kill_sidecar(app: &tauri::AppHandle) {
    let Some((mut child, port)) = app.state::<ServerProcess>().0.lock().unwrap().take() else {
        return; // Never stop an already-running server we reused.
    };
    log_line("stopping owned sidecar");
    if child.write(b"shutdown\n").is_ok() {
        // Give Uvicorn a chance to finish and the PyInstaller one-file
        // parent a chance to clean its temp directory before forcing exit.
        for _ in 0..25 {
            if TcpStream::connect_timeout(&std::net::SocketAddr::from(([127, 0, 0, 1], port)), Duration::from_millis(100)).is_err() {
                log_line("owned sidecar stopped listening");
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // The existing child object still owns a handle to this exact PID.
        // PyInstaller onefile starts a second process; killing only the
        // bootloader is not enough. No by-name termination and no port kill.
        if let Some(root) = std::env::var_os("SystemRoot") {
            let tool = PathBuf::from(root).join("System32").join("taskkill.exe");
            if std::process::Command::new(tool)
                .args(["/PID", &child.pid().to_string(), "/T", "/F"])
                .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
                .output()
                .is_ok_and(|result| result.status.success())
            {
                log_line("stopped owned Windows sidecar process tree");
                return;
            }
        }
    }
    if let Err(err) = child.kill() {
        log_line(&format!("could not stop the owned sidecar: {err}"));
    }
}

fn launcher_url() -> String {
    format!("http://{}:{}/desktop", SERVER_ADDR.0, SERVER_ADDR.1)
}

/// Declare our AppUserModelID so Windows accepts toast notifications from this
/// process. The installer's Start Menu shortcut carries the same id; without
/// this call the process id doesn't match and Windows silently drops toasts.
#[cfg(windows)]
fn set_app_user_model_id(identifier: &str) {
    use windows::core::PCWSTR;
    use windows::Win32::UI::Shell::SetCurrentProcessExplicitAppUserModelID;
    let wide: Vec<u16> = identifier.encode_utf16().chain(std::iter::once(0)).collect();
    unsafe {
        if let Err(err) = SetCurrentProcessExplicitAppUserModelID(PCWSTR(wide.as_ptr())) {
            log_line(&format!("SetCurrentProcessExplicitAppUserModelID failed: {err}"));
        }
    }
}

/// Raise a native Windows toast. Called from the dashboard JS for critical
/// alerts. We build the toast directly (no activation handlers) so it matches
/// the code path that actually displays, and fire it off the command thread.
#[tauri::command]
fn show_native_toast(app: tauri::AppHandle, title: String, body: String) {
    #[cfg(windows)]
    if !windows_tray::is_hidden(&app)
        && active_window(&app).and_then(|win| win.url().ok())
            .is_some_and(|page| !is_sample_origin(&page))
    {
        windows_toast(&app, title, body, "dashboard alert");
    }
    #[cfg(not(windows))]
    let _ = (app, title, body);
}

#[cfg(windows)]
fn windows_toast(app: &tauri::AppHandle, title: String, body: String, reason: &'static str) {
    let app_id = app.config().identifier.clone();
    std::thread::spawn(move || {
        use tauri_winrt_notification::{Duration, Toast};
        // The first-close notice and a fresh reading can arrive together.
        // Keep one writer per app identity so the Windows notification store
        // does not race inserting two toasts (observed SQLITE_CONSTRAINT_UNIQUE).
        static NATIVE_TOAST: Mutex<()> = Mutex::new(());
        let _guard = NATIVE_TOAST.lock().unwrap_or_else(|err| err.into_inner());
        let send = || Toast::new(&app_id).title(&title).text1(&body).duration(Duration::Short).show();
        let mut result = send();
        if result.as_ref().is_err_and(|err| format!("{err:?}").contains("SQLITE_CONSTRAINT_UNIQUE")) {
            std::thread::sleep(std::time::Duration::from_millis(350));
            result = send();
        }
        match result {
            Ok(()) => log_line(&format!("Windows toast delivered to the OS: {reason}")),
            Err(err) => log_line(&format!("Windows toast failed ({reason}): {err:?}")),
        }
    });
}

/// Show a short message in the window without a dialog plugin — a plain alert
/// on whatever page is loaded (works in local and remote mode alike).
fn alert(app: &tauri::AppHandle, message: &str) {
    if let Some(win) = active_window(app) {
        // JSON-encode so quotes/newlines in the message can't break the eval.
        let json = serde_json::to_string(message).unwrap_or_else(|_| "\"\"".into());
        let _ = win.eval(&format!("window.alert({json})"));
    }
}

/// Check for a newer release and, if one exists, download + verify + install it,
/// then relaunch. `silent` is used for the automatic on-launch check: it stays
/// quiet when already current or the check fails, so a flaky network or a
/// missing manifest never nags. The menu's "Check for updates…" passes false so
/// the user always gets a result.
async fn run_update(app: tauri::AppHandle, silent: bool) {
    use tauri_plugin_updater::UpdaterExt;

    let updater = match app.updater() {
        Ok(updater) => updater,
        Err(err) => {
            log_line(&format!("updater unavailable: {err}"));
            if !silent {
                alert(&app, "Updates aren't available in this build.");
            }
            return;
        }
    };

    let current = app.package_info().version.to_string();
    match updater.check().await {
        Ok(Some(update)) => {
            log_line(&format!("update available: {} (on {current})", update.version));
            alert(
                &app,
                &format!(
                    "Owlet Dashboard {} is available (you're on {current}). \
                     Installing now — the app will restart.",
                    update.version
                ),
            );
            // Stop the sidecar first. The updater terminates the shell to swap
            // its exe, but that abrupt kill skips our Exit handler, so the
            // sidecar is left running — and the installer then blocks on a
            // "close the running application" prompt trying to replace it.
            kill_sidecar(&app);
            match update.download_and_install(|_, _| {}, || {}).await {
                Ok(_) => {
                    log_line("update installed; restarting");
                    app.restart();
                }
                Err(err) => {
                    log_line(&format!("update install failed: {err}"));
                    alert(&app, "Could not install the update. Please try again later.");
                }
            }
        }
        Ok(None) => {
            log_line("no update available");
            if !silent {
                alert(&app, &format!("You're on the latest version ({current})."));
            }
        }
        Err(err) => {
            log_line(&format!("update check failed: {err}"));
            if !silent {
                alert(&app, "Couldn't reach the update server. Please try again later.");
            }
        }
    }
}

// Pinning creates a new native Mini handle. Route menus/tray to the active
// surface without ever changing the main window's desktop membership.
fn active_window(app: &tauri::AppHandle) -> Option<tauri::WebviewWindow> {
    #[cfg(windows)]
    if let Some(win) = windows_desktops::active_mini(app) {
        return Some(win);
    }
    app.get_webview_window("main")
}

fn mini_initialization(app: &tauri::AppHandle) -> String {
    let version = app.package_info().version.to_string();
    format!(
        "window.__OWLET_APP_VERSION__ = {}; window.__OWLET_MINI_MODE__ = true;\n{}\ninstallOwletMiniEntry({}, function () {{ {} }}, {});",
        serde_json::to_string(&version).unwrap_or_else(|_| "\"\"".into()),
        concat!(include_str!("mini-controls.js"), "\n", include_str!("mini-entry.js")),
        serde_json::to_string(include_str!("../../../app/static/mini.css"))
            .unwrap_or_else(|_| "\"\"".into()),
        include_str!("../../../app/static/mini.js"),
        cfg!(windows)
    )
}

fn main() {
    log_line("--- app start ---");
    let sample_only = std::env::args_os().skip(1).any(|arg| arg == "--sample-data" || arg == "--test");
    let builder = tauri::Builder::default();
    #[cfg(windows)]
    let builder = builder.manage(windows_tray::TrayState::default())
        .manage(windows_desktops::DesktopMini::default());
    let app = builder
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![show_native_toast])
        .manage(ServerProcess(Mutex::new(None)))
        .manage(ViewMode::default())
        .menu(move |handle| {
            use tauri::menu::{MenuBuilder, SubmenuBuilder};
            // The escape hatch from a remote instance: the remote page is
            // sandboxed from our IPC, so switching backends lives in a native
            // menu that can always navigate the window home to the launcher.
            let instance = SubmenuBuilder::new(handle, "Instance");
            let instance = if sample_only { instance } else { instance.text("switch", "Switch server\u{2026}") };
            let instance = instance.text("reload", "Reload");
            #[cfg(windows)]
            let instance = if sample_only { instance }
                else { instance.separator().text("check-updates", "Check for updates\u{2026}") };
            let instance = instance.build()?;
            let view = SubmenuBuilder::new(handle, "View")
                .text("mini-mode", "Toggle Mini Mode")
                .build()?;
            MenuBuilder::new(handle).item(&instance).item(&view).build()
        })
        .on_menu_event(|app, event| {
            let id = event.id().as_ref();
            #[cfg(windows)]
            if windows_tray::menu(app, id) {
                return;
            }
            if id == "check-updates" {
                let app = app.clone();
                tauri::async_runtime::spawn(run_update(app, false));
                return;
            }
            if let Some(win) = active_window(app) {
                if id == "switch" {
                    if let Ok(url) = launcher_url().parse::<tauri::Url>() {
                        let _ = win.navigate(url);
                    }
                } else if id == "mini-mode" {
                    // Click the same toolbar/restore control as the user.
                    let _ = win.eval("window.owletDesktopToggleMini?.()");
                } else if id == "reload" {
                    let _ = win.eval("location.reload()");
                }
            }
        })
        .setup(move |app| {
            #[cfg(windows)]
            set_app_user_model_id(&app.config().identifier);
            let url = if sample_only {
                let (mut events, child) = app.shell().sidecar("owlet-server")?
                    .arg("--sample-data").env("OWLET_DESKTOP_MANAGED", "1").spawn()?;
                app.state::<ServerProcess>().0.lock().unwrap().replace((child, 8878));
                let deadline = std::time::Instant::now() + Duration::from_secs(45);
                let ready = 'wait: loop {
                    while let Ok(event) = events.try_recv() {
                        match event {
                            CommandEvent::Stdout(line) if String::from_utf8_lossy(&line).trim() == "OWLET_SAMPLE_READY" => break 'wait true,
                            CommandEvent::Terminated(_) | CommandEvent::Error(_) => break 'wait false,
                            _ => {}
                        }
                    }
                    if std::time::Instant::now() >= deadline { break false; }
                    std::thread::sleep(Duration::from_millis(50));
                };
                if !ready {
                    kill_sidecar(app.handle());
                    return Err(std::io::Error::other("Sample dashboard did not start. Check whether port 8878 is occupied.").into());
                }
                "http://localhost:8878/".to_string()
            } else {
                // Reuse an already-running server (e.g. dev instance); otherwise spawn the sidecar.
                if TcpStream::connect(SERVER_ADDR).is_err() {
                    log_line("spawning sidecar");
                    let sidecar = app.shell().sidecar("owlet-server")?;
                    let (_rx, child) = sidecar.env("OWLET_DESKTOP_MANAGED", "1").spawn()?;
                    app.state::<ServerProcess>().0.lock().unwrap().replace((child, SERVER_ADDR.1));
                    // A cold onefile exe self-extracts before booting — allow up to 45s.
                    for _ in 0..300 {
                        if TcpStream::connect(SERVER_ADDR).is_ok() {
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(150));
                    }
                } else {
                    log_line("reusing already-running server on 8877");
                }
                let reachable = TcpStream::connect(SERVER_ADDR).is_ok();
                log_line(&format!("server reachable: {reachable}; creating window"));
                format!("http://{}:{}/", SERVER_ADDR.0, SERVER_ADDR.1)
            };
            // Hand the web UI our own version so it can show which desktop build
            // is running — this is the value the updater compares, so it's the
            // one that proves an update actually landed. Runs before page scripts.
            let inject = mini_initialization(app.handle());
            let window = tauri::WebviewWindowBuilder::new(
                app,
                "main",
                tauri::WebviewUrl::External(url.parse().unwrap()),
            )
            .title("Owlet Dashboard")
            .inner_size(1280.0, 860.0)
            .center()
            .focused(true)
            .initialization_script(&inject)
            .on_document_title_changed(|win, title| {
                // A title signal stays inside the WebView: no network navigation,
                // no remote IPC capability, and nothing beyond moving Mini Mode.
                if cfg!(windows) {
                    return;
                }
                if title == MINI_CLOSE_SIGNAL {
                    close_mini_window(&win);
                    return;
                }
                if title != MINI_DRAG_SIGNAL {
                    return;
                }
                let app = win.app_handle().clone();
                let _ = app.run_on_main_thread(move || {
                    let is_mini = win.state::<ViewMode>().0.lock().unwrap().is_some();
                    if is_mini && win.url().is_ok_and(|page| {
                        matches!(page.path(), MINI_PATH | MINI_LEGACY_PATH) && matches!(page.scheme(), "http" | "https")
                    }) {
                        if let Err(err) = win.start_dragging() {
                            log_line(&format!("could not drag Mini Mode: {err}"));
                        }
                    }
                });
            })
            .on_page_load(|win, payload| {
                use tauri::webview::PageLoadEvent;
                if payload.event() == PageLoadEvent::Finished {
                    #[cfg(windows)]
                    if windows_desktops::active_mini(win.app_handle()).is_some() {
                        return; // the hidden original may finish an earlier navigation
                    }
                    sync_view_mode(&win, matches!(payload.url().path(), MINI_PATH | MINI_LEGACY_PATH));
                    #[cfg(windows)]
                    windows_tray::page_loaded(&win, payload.url());
                }
            })
            .build();
            match window {
                Ok(win) => {
                    log_line("window created");
                    #[cfg(windows)]
                    {
                        install_windows_mini_drag(&win);
                        if !sample_only {
                            if let Err(err) = windows_tray::install(app.handle()) {
                                log_line(&format!("Windows tray unavailable; close will quit: {err}"));
                            }
                        }
                    }
                    let close_window = win.clone();
                    win.on_window_event(move |event| {
                        if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                            if sample_only {
                                api.prevent_close();
                                close_window.app_handle().exit(0);
                                return;
                            }
                            if close_window.state::<ViewMode>().0.lock().unwrap().is_some() {
                                remember_mini_position(&close_window);
                            }
                            #[cfg(windows)]
                            if windows_tray::should_hide(&close_window) {
                                api.prevent_close();
                                windows_tray::close_to_tray(&close_window);
                            }
                            #[cfg(not(windows))]
                            let _ = api;
                        }
                    });
                    let _ = win.set_focus();
                    // Quiet self-update: check shortly after launch so a new
                    // release installs without the user hunting for it. Silent —
                    // no news is no interruption; failures just log.
                    #[cfg(windows)]
                    if !sample_only { tauri::async_runtime::spawn(run_update(app.handle().clone(), true)); }
                    Ok(())
                }
                Err(err) => {
                    // The dashboard still works without our window — hand the
                    // user their browser rather than vanishing silently.
                    log_line(&format!("window creation FAILED: {err}"));
                    if !sample_only {
                        #[cfg(windows)]
                        let _ = std::process::Command::new("cmd")
                            .args(["/C", "start", "", &url])
                            .spawn();
                        #[cfg(target_os = "macos")]
                        let _ = std::process::Command::new("open").arg(&url).spawn();
                    }
                    kill_sidecar(app.handle());
                    Err(err.into())
                }
            }
        })
        .build(tauri::generate_context!());

    match app {
        Ok(app) => app.run(|app_handle, event| {
            if let tauri::RunEvent::Exit = event {
                // Covers every shutdown path — a setup failure or crash must
                // not leave an orphaned owlet-server running headless.
                kill_sidecar(app_handle);
                log_line("app exit");
            }
        }),
        Err(err) => {
            log_line(&format!("app failed to build: {err}"));
            std::process::exit(1);
        }
    }
}
