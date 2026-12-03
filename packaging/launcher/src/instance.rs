//! One AI Corp at a time: a named mutex (also the installer's AppMutex). A second launch
//! brings the first window to the front and exits, even while the first is still starting.

use windows::core::w;
use windows::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE};
use windows::Win32::System::Threading::CreateMutexW;
use windows::Win32::UI::WindowsAndMessaging::{
    FindWindowW, IsIconic, SetForegroundWindow, ShowWindow, SW_RESTORE, SW_SHOW,
};

pub const WINDOW_TITLE: &str = "AI Corp";

pub struct InstanceGuard(HANDLE);

impl Drop for InstanceGuard {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

/// Some(guard) if this is the only AI Corp; None if another one holds the mutex.
pub fn acquire() -> Option<InstanceGuard> {
    unsafe {
        let h = CreateMutexW(None, true, w!("Local\\AICorpDesktop")).ok()?;
        if GetLastError() == ERROR_ALREADY_EXISTS {
            let _ = CloseHandle(h);
            return None;
        }
        Some(InstanceGuard(h))
    }
}

/// Bring the running AI Corp window to the front. The first instance may not have made its
/// window yet (double-click twice quickly), so keep looking for a few seconds.
pub fn focus_existing() {
    for _ in 0..40 {
        unsafe {
            if let Ok(hwnd) = FindWindowW(None, w!("AI Corp")) {
                if !hwnd.is_invalid() {
                    if IsIconic(hwnd).as_bool() {
                        let _ = ShowWindow(hwnd, SW_RESTORE);
                    } else {
                        let _ = ShowWindow(hwnd, SW_SHOW);
                    }
                    let _ = SetForegroundWindow(hwnd);
                    return;
                }
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(250));
    }
}
