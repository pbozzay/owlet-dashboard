// Use the Explorer pin for just our own HWND, not every window of the app.
// No keystrokes, desktop switching, or persistent system setting.
use std::sync::OnceLock;
use tauri::WebviewWindow;
use windows_vd::Win32::Foundation::HWND;

fn supported() -> bool {
    static COMPATIBLE: OnceLock<bool> = OnceLock::new();
    *COMPATIBLE.get_or_init(|| {
        use winreg::{enums::{HKEY_LOCAL_MACHINE, KEY_READ, KEY_WOW64_64KEY}, RegKey};
        let Ok(version) = RegKey::predef(HKEY_LOCAL_MACHINE).open_subkey_with_flags(
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
            KEY_READ | KEY_WOW64_64KEY,
        ) else { return false };
        let build = version.get_value::<String, _>("CurrentBuildNumber").ok()
            .and_then(|number| number.parse::<u32>().ok()).unwrap_or(0);
        let revision = version.get_value::<u32, _>("UBR").unwrap_or(0);
        let client_edition = version.get_value::<String, _>("InstallationType").ok();
        // v0.0.49 documents 24H2 26100.2605 as the minimum. Limit use to the
        // known 24H2/25H2 Explorer builds; future builds must be revalidated.
        client_edition.as_deref() == Some("Client")
            && ((build == 26100 && revision >= 2605) || build == 26200)
    })
}

fn handle(win: &WebviewWindow) -> Option<HWND> {
    supported().then(|| win.hwnd().ok().map(|hwnd| HWND(hwnd.0))).flatten()
}

pub fn set_pin(win: &WebviewWindow, pin: bool) -> Option<bool> {
    let hwnd = handle(win)?;
    let current = winvd::is_pinned_window(hwnd).ok()?;
    if pin != current {
        if pin { winvd::pin_window(hwnd).ok()?; }
        else { winvd::unpin_window(hwnd).ok()?; }
    }
    winvd::is_pinned_window(hwnd).ok()
}

pub fn query_pin(win: &WebviewWindow) -> Option<bool> {
    winvd::is_pinned_window(handle(win)?).ok()
}

pub fn report(win: &WebviewWindow, value: Option<bool>) {
    // Only a fixed compatibility category crosses the bridge, not OS data or COM errors.
    let unavailable = if supported() { "explorer" } else { "unsupported" };
    let value = match value {
        Some(true) => "true",
        Some(false) => "false",
        None => "null",
    };
    let _ = win.eval(&format!(
        "window.dispatchEvent(Object.assign(new CustomEvent('owlet-native-desktop-pin', {{detail: {value}}}), {{unavailable: '{unavailable}'}}));"
    ));
}
