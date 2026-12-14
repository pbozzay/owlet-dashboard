//! The pinned Mini is a separate, always-on-top Win32 tool window. Shell
//! desktop membership follows a new HWND; mutating the shown main window in
//! place would leave Explorer's cached desktop assignment behind.
use std::sync::{atomic::{AtomicBool, AtomicU64, Ordering}, Mutex};
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tauri::webview::PageLoadEvent;
use windows::Win32::Foundation::{GetLastError, SetLastError, HWND, LPARAM, LRESULT, WIN32_ERROR, WPARAM};
use windows::Win32::UI::Shell::{DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass};
use windows::Win32::UI::WindowsAndMessaging::{
    GetWindowLongPtrW, SetWindowLongPtrW, SetWindowPos, GWL_EXSTYLE,
    SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER,
    STYLESTRUCT, WM_NCDESTROY, WM_STYLECHANGING, WS_EX_APPWINDOW, WS_EX_TOOLWINDOW,
};

use crate::{install_windows_mini_drag, log_line, mini_initialization,
    remember_mini_position, restore_full_window, set_mini_topmost, windows_tray,
    MINI_LEGACY_PATH, MINI_PATH};

#[derive(Default)]
pub struct DesktopMini {
    active: Mutex<Option<(String, bool)>>,
    sequence: AtomicU64,
    replacing: AtomicBool,
}

pub fn active_mini(app: &AppHandle) -> Option<WebviewWindow> {
    let state = app.state::<DesktopMini>();
    let label = state.active.lock().unwrap().as_ref()?.0.clone();
    app.get_webview_window(&label)
}

pub fn is_pinned(win: &WebviewWindow) -> bool {
    let state = win.state::<DesktopMini>();
    let pinned = state.active.lock().unwrap().as_ref()
        .is_some_and(|(label, pinned)| label == win.label() && *pinned);
    pinned
}

pub fn report(win: &WebviewWindow, pinned: bool, failed: bool) {
    let _ = win.eval(&format!(
        "window.dispatchEvent(Object.assign(new CustomEvent('owlet-native-desktop-pin', {{detail: {pinned}}}), {{failed: {failed}}}));"
    ));
}

// Tao reapplies its extended styles on show/hide and other flag changes.
// Keep the tool bit in those same native style transactions, before Explorer
// sees the window. In particular, never show an ordinary HWND first and then
// try to repair its desktop membership after Explorer has seen it.
unsafe extern "system" fn keep_tool_style(
    hwnd: HWND, message: u32, wparam: WPARAM, lparam: LPARAM, id: usize, _: usize,
) -> LRESULT {
    if message == WM_NCDESTROY {
        unsafe { let _ = RemoveWindowSubclass(hwnd, Some(keep_tool_style), id); }
    }
    let result = unsafe { DefSubclassProc(hwnd, message, wparam, lparam) };
    if message == WM_STYLECHANGING && wparam.0 as i32 == GWL_EXSTYLE.0 {
        if let Some(style) = unsafe { (lparam.0 as *mut STYLESTRUCT).as_mut() } {
            style.styleNew = (style.styleNew & !WS_EX_APPWINDOW.0) | WS_EX_TOOLWINDOW.0;
        }
    }
    result
}

fn apply_style(win: &WebviewWindow, pinned: bool) -> Result<(), String> {
    let hwnd = win.hwnd().map_err(|e| e.to_string())?;
    let tool = WS_EX_TOOLWINDOW.0 as isize;
    let app = WS_EX_APPWINDOW.0 as isize;
    unsafe {
        if pinned && !SetWindowSubclass(hwnd, Some(keep_tool_style), 1, 0).as_bool() {
            return Err("could not install the Mini tool-window style guard".into());
        }
        let before = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        let style = if pinned { (before & !app) | tool } else { (before & !tool) | app };
        SetLastError(WIN32_ERROR(0));
        if SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style) == 0 && GetLastError().0 != 0 {
            return Err(windows::core::Error::from_win32().to_string());
        }
        SetWindowPos(hwnd, None, 0, 0, 0, 0,
            SWP_FRAMECHANGED | SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER)
            .map_err(|e| e.to_string())?;
        let after = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        if after & (app | tool) != style & (app | tool) {
            return Err("unexpected Windows tool-window style".into());
        }
    }
    Ok(())
}

fn is_mini(url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https") && matches!(url.path(), MINI_PATH | MINI_LEGACY_PATH)
}

pub fn replace(old: &WebviewWindow, url: Url, pinned: bool) {
    if !is_mini(&url) {
        return;
    }
    let app = old.app_handle().clone();
    let state = app.state::<DesktopMini>();
    if state.replacing.swap(true, Ordering::AcqRel) {
        return;
    }
    let label = format!("mini-scope-{}", state.sequence.fetch_add(1, Ordering::Relaxed));
    let old = old.clone();
    // A new WebView2 window must be created off the UI thread to avoid
    // deadlocking inside a Windows WebView navigation or message event.
    tauri::async_runtime::spawn_blocking(move || {
        let built = build_window(&app, label.clone(), url.clone());
        let dispatch = app.clone();
        let _ = dispatch.run_on_main_thread(move || {
            let state = app.state::<DesktopMini>();
            state.replacing.store(false, Ordering::Release);
            match built {
                Ok(next) => {
                    if !crate::active_window(&app).is_some_and(|win| win.label() == old.label()
                        && win.url().ok().as_ref() == Some(&url)
                        && win.is_visible().unwrap_or(false))
                    {
                        let _ = next.destroy(); // changed routes or closed during creation
                        return;
                    }
                    if let Err(err) = finish_replace(&old, &next, label, pinned) {
                        let _ = next.destroy();
                        log_line(&format!("could not change Mini desktop scope: {err}"));
                        report(&old, is_pinned(&old), true);
                    }
                }
                Err(err) => {
                    log_line(&format!("could not build a new Mini window: {err}"));
                    report(&old, is_pinned(&old), true);
                }
            }
        });
    });
}

fn build_window(app: &AppHandle, label: String, url: Url) -> tauri::Result<WebviewWindow> {
    let nav_app = app.clone();
    let nav_label = label.clone();
    WebviewWindowBuilder::new(app, label.clone(), WebviewUrl::External(url))
        .title("Owlet Dashboard")
        .visible(false)
        .focused(false)
        .decorations(false)
        .resizable(true)
        .always_on_top(true)
        .min_inner_size(270.0, crate::MINI_MIN_HEIGHT)
        .max_inner_size(720.0, 480.0)
        .initialization_script(format!(
            "window.__OWLET_MINI_SCOPE_WINDOW__ = true;\n{}", mini_initialization(app)
        ))
        .on_navigation(move |url| {
            if is_mini(url) || !matches!(url.scheme(), "http" | "https") {
                return true;
            }
            let Some(win) = active_mini(&nav_app).filter(|win| win.label() == nav_label) else {
                return true;
            };
            let url = url.clone();
            let _ = nav_app.run_on_main_thread(move || restore_main(&win, url));
            false
        })
        .on_page_load(|win, payload| {
            if payload.event() != PageLoadEvent::Finished
                || !active_mini(win.app_handle()).is_some_and(|current| current.label() == win.label())
            {
                return;
            }
            if is_mini(payload.url()) {
                windows_tray::page_loaded(&win, payload.url());
            } else if matches!(payload.url().scheme(), "https" | "http") {
                let app = win.app_handle().clone();
                let url = payload.url().clone();
                let dispatch = app.clone();
                let _ = dispatch.run_on_main_thread(move || restore_main(&win, url));
            }
        })
        .build()
}

fn finish_replace(
    old: &WebviewWindow, next: &WebviewWindow, label: String, pinned: bool,
) -> Result<(), String> {
    let position = old.outer_position().map_err(|e| e.to_string())?;
    let size = old.inner_size().map_err(|e| e.to_string())?;
    let had_focus = old.is_focused().unwrap_or(false);
    let state = old.state::<DesktopMini>();
    if next.url().is_ok_and(|page| matches!(page.scheme(), "https" | "http") && !is_mini(&page)) {
        return Err("the Mini page redirected before the new window was ready".into());
    }
    next.hide_menu().map_err(|e| e.to_string())?;
    apply_style(next, pinned)?;
    next.set_position(position).map_err(|e| e.to_string())?;
    next.set_size(size).map_err(|e| e.to_string())?;
    set_mini_topmost(next, true);
    install_windows_mini_drag(next);
    old.hide().map_err(|e| e.to_string())?;
    if let Err(err) = next.show() {
        let _ = old.show();
        return Err(err.to_string());
    }
    *state.active.lock().unwrap() = Some((label, pinned));
    let clone = next.clone();
    next.on_window_event(move |event| {
        if let tauri::WindowEvent::CloseRequested { api, .. } = event {
            if !active_mini(clone.app_handle()).is_some_and(|win| win.label() == clone.label()) {
                return;
            }
            remember_mini_position(&clone);
            api.prevent_close();
            if !windows_tray::should_hide(&clone) || !windows_tray::close_to_tray(&clone) {
                clone.app_handle().exit(0);
            }
        }
    });
    if had_focus {
        let _ = next.set_focus();
    }
    if old.label() != "main" {
        let _ = old.destroy();
    }
    log_line(if pinned { "Mini scope: all desktops (tool window)" }
        else { "Mini scope: current desktop" });
    Ok(())
}

fn restore_main(mini: &WebviewWindow, url: Url) {
    let app = mini.app_handle();
    if !active_mini(app).is_some_and(|current| current.label() == mini.label()) {
        return;
    }
    let Some(main) = app.get_webview_window("main") else { return };
    if let Err(err) = main.navigate(url) {
        log_line(&format!("could not restore full dashboard: {err}"));
        return;
    }
    *app.state::<DesktopMini>().active.lock().unwrap() = None;
    restore_full_window(&main, mini);
    let _ = mini.destroy();
    let _ = main.show();
    let _ = main.set_focus();
}
