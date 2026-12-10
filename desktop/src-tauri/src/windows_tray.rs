// Windows tray mode keeps the existing window and collector alive. A native
// read-only alert poll runs only while that window is deliberately hidden;
// hidden WebView timers are not relied upon.
use std::{
    fs,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Mutex,
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tauri::{
    menu::{CheckMenuItem, MenuBuilder},
    tray::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, Url, WebviewWindow,
};

use crate::{log_line, windows_toast};

const ID: &str = "owlet-tray";
const POLL: Duration = Duration::from_secs(8);
const MAX_AGE_MS: i64 = 15 * 60 * 1000;
const SETTING: &str = "tray-background";
const OPEN: &str = "tray-open";
const QUIT: &str = "tray-quit";

#[derive(Clone, Copy)]
struct Preferences {
    background: bool,
    informed: bool,
}

impl Default for Preferences {
    fn default() -> Self {
        Self { background: true, informed: false }
    }
}

fn preferences_file() -> Option<PathBuf> {
    Some(PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("owlet-dashboard/desktop-tray.json"))
}

fn read_preferences() -> Preferences {
    let data = preferences_file().and_then(|file| fs::read(file).ok());
    let json = data.and_then(|data| serde_json::from_slice::<serde_json::Value>(&data).ok());
    json.map(|json| Preferences {
        background: json["background"].as_bool().unwrap_or(true),
        informed: json["informed"].as_bool().unwrap_or(false),
    }).unwrap_or_default()
}

fn write_preferences(p: Preferences) -> std::io::Result<()> {
    let path = preferences_file().ok_or_else(|| std::io::Error::other("Local app data is unavailable"))?;
    fs::create_dir_all(path.parent().unwrap())?;
    let bytes = serde_json::to_vec(&serde_json::json!({
        "background": p.background, "informed": p.informed
    })).map_err(std::io::Error::other)?;
    let temporary = path.with_extension("tmp");
    fs::write(&temporary, bytes)?;
    fs::rename(temporary, path)
}

#[derive(Default)]
struct Session {
    page: Option<Url>,
    cookie_header: Option<String>,
    revision: u64,
}

#[derive(Default)]
pub struct TrayState {
    settings: Mutex<Preferences>,
    check: Mutex<Option<CheckMenuItem<tauri::Wry>>>,
    icon: Mutex<Option<TrayIcon<tauri::Wry>>>,
    ready: AtomicBool,
    hidden: AtomicBool,
    did_hide_once: AtomicBool,
    generation: AtomicU64,
    session: Mutex<Session>,
    // The web dashboard already deduplicates by server-origin and notice ID.
    // Merge notices seen natively before showing the old dashboard again.
    watermark: Mutex<Option<(String, u64)>>,
}

pub fn is_hidden(app: &AppHandle) -> bool {
    app.state::<TrayState>().hidden.load(Ordering::SeqCst)
}

fn own_generation(app: &AppHandle, generation: u64) -> bool {
    let state = app.state::<TrayState>();
    state.hidden.load(Ordering::SeqCst) && state.generation.load(Ordering::SeqCst) == generation
}

fn set_status(app: &AppHandle, text: &str) {
    if let Some(tray) = app.tray_by_id(ID) {
        let _ = tray.set_tooltip(Some(text));
    }
}

pub fn install(app: &AppHandle) -> tauri::Result<()> {
    let p = read_preferences();
    let state = app.state::<TrayState>();
    *state.settings.lock().unwrap() = p;
    let check = CheckMenuItem::with_id(app, SETTING, "Keep running when closed", true, p.background, None::<&str>)?;
    let menu = MenuBuilder::new(app)
        .text(OPEN, "Open Owlet Dashboard")
        .separator()
        .item(&check)
        .separator()
        .text(QUIT, "Quit Owlet Dashboard")
        .build()?;
    let mut tray = TrayIconBuilder::with_id(ID)
        .tooltip("Owlet Dashboard")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                restore(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        tray = tray.icon(icon.clone());
    }
    // Registering the icon before intercepting Close ensures a failed tray
    // setup can never strand the app invisible with no way to quit.
    *state.icon.lock().unwrap() = Some(tray.build(app)?);
    *state.check.lock().unwrap() = Some(check);
    state.ready.store(true, Ordering::SeqCst);
    log_line("Windows dashboard tray installed");
    Ok(())
}

pub fn menu(app: &AppHandle, id: &str) -> bool {
    match id {
        OPEN => restore(app),
        QUIT => app.exit(0),
        SETTING => {
            let state = app.state::<TrayState>();
            let (enabled, failed) = {
                let mut p = state.settings.lock().unwrap();
                let next = Preferences { background: !p.background, ..*p };
                match write_preferences(next) {
                    Ok(()) => { *p = next; (p.background, false) }
                    Err(err) => {
                        log_line(&format!("could not save tray setting: {err}"));
                        (p.background, true)
                    }
                }
            };
            if let Some(check) = state.check.lock().unwrap().as_ref() {
                let _ = check.set_checked(enabled);
            }
            if !enabled || failed {
                restore(app);
            }
            if failed {
                crate::alert(app, "Couldn't save the Windows tray setting. The previous choice is still active.");
            }
        }
        _ => return false,
    }
    true
}

fn dashboard(page: &Url) -> bool {
    !crate::is_sample_origin(page)
        && matches!(page.scheme(), "http" | "https")
        && page.host_str().is_some()
        && page.username().is_empty() && page.password().is_none()
        && matches!(page.path(), "/" | "/night" | "/rhythms" | "/data" | "/desktop/mini" | "/desktop/mini/player")
}

pub fn page_loaded(win: &WebviewWindow, page: &Url) {
    let app = win.app_handle().clone();
    let state = app.state::<TrayState>();
    let (revision, target) = {
        let mut session = state.session.lock().unwrap();
        session.revision += 1;
        session.page = dashboard(page).then(|| page.clone());
        session.cookie_header = None;
        (session.revision, session.page.clone())
    };
    if let Some(mut target) = target {
        log_line("background dashboard page captured");
        target.set_path("/api/accounts");
        target.set_query(None);
        target.set_fragment(None);
        capture_cookies(win, target, revision);
    }
}

fn capture_cookies(win: &WebviewWindow, target: Url, revision: u64) {
    use webview2_com::{
        take_pwstr, GetCookiesCompletedHandler,
        Microsoft::Web::WebView2::Win32::ICoreWebView2_2,
    };
    use windows::core::{Interface, HSTRING, PCWSTR, PWSTR};
    let app = win.app_handle().clone();
    if let Err(err) = win.with_webview(move |view| {
        let request = || -> windows::core::Result<()> {
            let view = unsafe { view.controller().CoreWebView2()? }.cast::<ICoreWebView2_2>()?;
            let uri = HSTRING::from(target.as_str());
            let handler = GetCookiesCompletedHandler::create(Box::new(move |result, cookies| {
                // CookieManager's completion is already asynchronous on the
                // WebView2 thread. Do not block on a Tauri cookie getter.
                result?;
                let mut entries = Vec::new();
                if let Some(cookies) = cookies {
                    unsafe {
                        let mut count = 0;
                        cookies.Count(&mut count)?;
                        for n in 0..count {
                            let cookie = cookies.GetValueAtIndex(n)?;
                            let mut name = PWSTR::null();
                            cookie.Name(&mut name)?;
                            let name = take_pwstr(name);
                            let mut value = PWSTR::null();
                            cookie.Value(&mut value)?;
                            entries.push(format!("{}={}", name, take_pwstr(value)));
                        }
                    }
                }
                let state = app.state::<TrayState>();
                let mut session = state.session.lock().unwrap();
                if session.revision == revision {
                    session.cookie_header = Some(entries.join("; "));
                    log_line("background dashboard session captured");
                }
                Ok(())
            }));
            unsafe { view.CookieManager()?.GetCookies(PCWSTR::from_raw(uri.as_ptr()), &handler) }
        };
        if let Err(err) = request() {
            log_line(&format!("background session snapshot failed: {err}"));
        }
    }) {
        log_line(&format!("could not request the background session: {err}"));
    }
}

pub fn should_hide(win: &WebviewWindow) -> bool {
    let state = win.state::<TrayState>();
    let enabled = state.settings.lock().unwrap().background;
    state.ready.load(Ordering::SeqCst) && enabled
}

pub fn close_to_tray(win: &WebviewWindow) -> bool {
    let app = win.app_handle().clone();
    let state = app.state::<TrayState>();
    if !state.ready.load(Ordering::SeqCst) || !state.settings.lock().unwrap().background {
        return false;
    }
    if state.hidden.swap(true, Ordering::SeqCst) {
        return true;
    }
    let captured = state.session.lock().unwrap().page.clone();
    let page = captured.or_else(|| {
        let page = win.url().ok().filter(dashboard)?;
        page_loaded(win, &page);
        Some(page)
    });
    let since_ms = now_ms();
    if let Err(err) = win.hide() {
        state.hidden.store(false, Ordering::SeqCst);
        log_line(&format!("could not hide to tray: {err}"));
        return false;
    }
    log_line("Windows dashboard is hidden in the tray");
    let generation = state.generation.fetch_add(1, Ordering::SeqCst) + 1;
    set_status(&app, "Owlet Dashboard is running in the background");
    if !state.did_hide_once.swap(true, Ordering::SeqCst) {
        let mut p = state.settings.lock().unwrap();
        if !p.informed {
            p.informed = true;
            if let Err(err) = write_preferences(*p) {
                log_line(&format!("could not save tray first-close notice: {err}"));
            }
            windows_toast(&app, "Owlet Dashboard is still running".into(),
                "Use the tray icon to reopen it, or choose Quit to stop it.".into(), "tray notice");
        }
    }
    if let Some(page) = page {
        log_line("background notification worker starting");
        let win = win.clone();
        tauri::async_runtime::spawn(async move {
            log_line("background notification task running");
            let mut reported_unavailable = false;
            while own_generation(&app, generation) {
                if let Err(err) = watch(win.clone(), page.clone(), since_ms, generation).await {
                    if own_generation(&app, generation) {
                        if !reported_unavailable { log_line(err); }
                        reported_unavailable = true;
                        set_status(&app, "Owlet Dashboard is running (background alerts unavailable)");
                        tokio::time::sleep(POLL).await;
                    }
                }
            }
        });
    } else {
        log_line("background notification worker has no dashboard page");
        set_status(&app, "Owlet Dashboard is running (open and sign in for alerts)");
    }
    true
}

fn restore(app: &AppHandle) {
    let Some(win) = app.get_webview_window("main") else { return };
    let state = app.state::<TrayState>();
    state.generation.fetch_add(1, Ordering::SeqCst);
    let watermark = state.watermark.lock().unwrap().take();
    if let Some((origin, id)) = watermark {
        if let Ok(origin) = serde_json::to_string(&origin) {
            let _ = win.eval(&format!(
                "if (location.origin === {origin}) try {{ localStorage.setItem('owletLastToastId', String(Math.max(Number(localStorage.getItem('owletLastToastId') || 0), {id}))); }} catch (_) {{}}"
            ));
        }
    }
    state.hidden.store(false, Ordering::SeqCst);
    let _ = win.show();
    let _ = win.unminimize();
    let _ = win.set_focus();
    log_line("Windows dashboard restored from the tray");
    set_status(app, "Owlet Dashboard");
}

fn now_ms() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as i64
}

async fn watch(win: WebviewWindow, page: Url, since_ms: i64, generation: u64) -> Result<(), &'static str> {
    let app = win.app_handle().clone();
    let origin = page.origin().ascii_serialization();
    let mut accounts = page.clone();
    accounts.set_path("/api/accounts");
    accounts.set_query(None);
    accounts.set_fragment(None);
    let scoped = page.query_pairs().find(|(key, _)| key == "account").and_then(|(_, value)| value.parse::<u64>().ok());
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    let cookie = loop {
        if !own_generation(&app, generation) {
            return Ok(());
        }
        let entry = {
            let state = app.state::<TrayState>();
            let session = state.session.lock().unwrap();
            (session.page.clone(), session.cookie_header.clone())
        };
        if entry.0.as_ref() != Some(&page) {
            return Err("background dashboard page changed");
        }
        if let Some(cookie) = entry.1 {
            break cookie;
        }
        if std::time::Instant::now() >= deadline {
            return Err("background session snapshot unavailable");
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    };
    // Cookies stay in this process. Requests use the same origin; redirects
    // are forbidden, so a different origin never receives the cookie header.
    log_line("background session ready; creating HTTP client");
    // Reqwest uses rustls-no-provider through the updater in this binary.
    // An updater check may not have installed its provider yet.
    if rustls::crypto::CryptoProvider::get_default().is_none() {
        let _ = rustls::crypto::ring::default_provider().install_default();
    }
    let mut builder = reqwest::Client::builder().timeout(Duration::from_secs(6))
        .redirect(reqwest::redirect::Policy::none());
    // Local collector traffic must never block in Windows proxy discovery or
    // be sent to a configured proxy. Keep normal proxy behavior for remotes.
    if matches!(page.host_str(), Some("127.0.0.1" | "[::1]" | "::1" | "localhost")) {
        builder = builder.no_proxy();
    }
    let client = builder.build().map_err(|_| "background HTTP unavailable")?;
    log_line("background HTTP client ready");
    let load = |url: Url| {
        let mut request = client.get(url);
        if !cookie.is_empty() {
            request = request.header(reqwest::header::COOKIE, &cookie);
        }
        async move {
            let response = request.send().await.map_err(|_| "background connection failed")?;
            if !(response.status().is_success()) {
                return Err("background dashboard session unavailable");
            }
            let data = response.bytes().await.map_err(|_| "background response unavailable")?;
            serde_json::from_slice::<serde_json::Value>(&data).map_err(|_| "background response invalid")
        }
    };
    if !own_generation(&app, generation) {
        return Ok(());
    }
    let metadata = load(accounts.clone()).await?;
    log_line("background account request completed");
    let available = metadata["accounts"].as_array().ok_or("background account list missing")?;
    let mut ids = available.iter().filter(|a| a["status"] != "disconnected")
        .filter_map(|a| a["id"].as_u64());
    let account = if let Some(account) = scoped {
        ids.any(|id| id == account).then_some(account)
    } else {
        ids.next().filter(|_| ids.next().is_none())
    }.ok_or("background requires one selected Owlet account")?;

    let mut endpoint = accounts;
    endpoint.set_path("/api/notifications");
    endpoint.query_pairs_mut().append_pair("account", &account.to_string())
        .append_pair("hours", "1").append_pair("limit", "25");
    let mut seen: u64 = 0;
    while own_generation(&app, generation) {
        // Retry transient failures while hidden. The tooltip will recover on a
        // later success; do not imply unavailable alerts are being delivered.
        if let Ok(data) = load(endpoint.clone()).await {
            if !own_generation(&app, generation) {
                break;
            }
            set_status(&app, "Owlet Dashboard is running in the background");
            if let Some(items) = data["items"].as_array() {
                let now = now_ms();
                let newest = items.iter().filter_map(|item| item["id"].as_u64()).max().unwrap_or(seen);
                let notice = items.iter().filter(|item| is_new_eligible(item, seen, since_ms, now))
                    .max_by_key(|item| item["id"].as_u64().unwrap_or(0));
                seen = seen.max(newest);
                if let Some(notice) = notice {
                    let title = notice["title"].as_str().unwrap_or("Owlet Dashboard alert");
                    let body = notice["message"].as_str().unwrap_or("Open Owlet Dashboard for details.");
                    windows_toast(&app, title.to_owned(), body.to_owned(), "background dashboard alert");
                }
                let state = app.state::<TrayState>();
                let mut mark = state.watermark.lock().unwrap();
                if own_generation(&app, generation) && seen > 0 {
                    *mark = Some((origin.clone(), seen));
                }
            }
        } else if own_generation(&app, generation) {
            set_status(&app, "Owlet Dashboard is running (background alerts unavailable)");
        }
        tokio::time::sleep(POLL).await;
    }
    Ok(())
}

fn is_new_eligible(item: &serde_json::Value, seen: u64, since: i64, now: i64) -> bool {
    if item["id"].as_u64().is_none_or(|id| id <= seen) || !item["read_at"].is_null()
        || !(item["severity"] == "critical" || item["event_type"] == "night_readiness"
            || item["event_type"] == "battery_threshold_10")
    {
        return false;
    }
    let stamp = item["recorded_at"].as_str()
        .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
        .map(|t| t.timestamp_millis());
    stamp.is_some_and(|t| t >= since && t <= now && now.saturating_sub(t) <= MAX_AGE_MS)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tray_rejects_stale_read_future_and_non_native_alerts() {
        let since = 1_800_000_000_000;
        let now = since + 9_000;
        let date = |ms| chrono::DateTime::from_timestamp_millis(ms).unwrap().to_rfc3339();
        let mut notice = serde_json::json!({
            "id": 42, "recorded_at": date(since + 1), "severity": "critical", "read_at": null
        });
        assert!(is_new_eligible(&notice, 41, since, now));
        assert!(!is_new_eligible(&notice, 42, since, now));
        let mut alter = |field: &str, value| {
            let old = std::mem::replace(&mut notice[field], value);
            assert!(!is_new_eligible(&notice, 41, since, now));
            notice[field] = old;
        };
        alter("recorded_at", date(since - 1).into());
        alter("recorded_at", date(now + 1).into());
        alter("recorded_at", "bad date".into());
        alter("read_at", date(now).into());
        alter("severity", "warning".into());
    }
}
