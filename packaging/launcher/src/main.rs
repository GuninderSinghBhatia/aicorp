// AI Corp.exe: opens the office in its own window and runs the server it needs.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod config;
mod instance;
mod pages;
mod server;
mod winstate;

use std::sync::atomic::{AtomicU16, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use tao::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy};
use tao::platform::windows::{IconExtWindows, WindowExtWindows};
use tao::window::{Icon, WindowBuilder};
use windows::core::{HSTRING, PCWSTR};
use windows::Win32::Foundation::HWND;
use windows::Win32::UI::Shell::ShellExecuteW;
use windows::Win32::UI::WindowsAndMessaging::{MessageBoxW, IDYES, MB_ICONWARNING, MB_YESNO, SW_SHOWNORMAL};
use wry::{NewWindowResponse, PermissionKind, PermissionResponse, WebContext, WebViewBuilder};

use config::{allowed_in_window, external_ok, pick_port, Paths, PREFERRED_PORT};
use server::{Server, StartError};

const CLOSE_PROMPT: &str =
    "A project is still running. Closing AI Corp stops it. You can resume it next time from Runs. Close anyway?";
const HEALTH_TIMEOUT: Duration = Duration::from_secs(60);

#[derive(Debug)]
enum UserEvent {
    /// The server answers on this port: show the office.
    Ready(u16),
    /// The server did not start or stopped: show the failure screen with this log tail.
    Failed(String),
    /// A button on the failure screen.
    Ipc(String),
}

/// The running server, shared with the start and watcher threads.
type Slot = Arc<Mutex<Option<Arc<Server>>>>;

fn open_external(url: &str) {
    if !external_ok(url) {
        return;
    }
    unsafe {
        ShellExecuteW(None, &HSTRING::from("open"), &HSTRING::from(url), PCWSTR::null(), PCWSTR::null(), SW_SHOWNORMAL);
    }
}

fn open_folder(path: &std::path::Path) {
    let _ = std::fs::create_dir_all(path);
    unsafe {
        ShellExecuteW(None, &HSTRING::from("open"), &HSTRING::from(path.as_os_str()), PCWSTR::null(), PCWSTR::null(), SW_SHOWNORMAL);
    }
}

/// Start the server on a background thread; report Ready or Failed through the proxy, then
/// watch it and report Failed if it dies. `generation` retires watchers of older starts.
fn start_server(paths: Arc<Paths>, fake: bool, slot: Slot, port_now: Arc<AtomicU16>, generation: Arc<AtomicU64>, proxy: EventLoopProxy<UserEvent>) {
    let my_gen = generation.fetch_add(1, Ordering::SeqCst) + 1;
    std::thread::spawn(move || {
        let fail = |proxy: &EventLoopProxy<UserEvent>, extra: &str| {
            let mut tail = server::log_tail(&paths, 40);
            if !extra.is_empty() {
                tail = format!("{tail}\n{extra}");
            }
            let _ = proxy.send_event(UserEvent::Failed(tail));
        };
        let mut port = pick_port(PREFERRED_PORT);
        let mut retried = false;
        let srv = loop {
            let s = match Server::start(&paths, port, fake) {
                Ok(s) => Arc::new(s),
                Err(e) => return fail(&proxy, &format!("[launcher] could not start {}: {e}", paths.python.display())),
            };
            match s.wait_healthy(HEALTH_TIMEOUT) {
                Ok(()) => break s,
                // Something else took the port between our check and the bind: once more on a free one.
                Err(StartError::Exited) if !retried && server::port_in_use(&paths) => {
                    retried = true;
                    port = pick_port(0);
                }
                Err(StartError::Exited) => return fail(&proxy, "[launcher] the server stopped while starting."),
                Err(StartError::TimedOut) => {
                    drop(s); // kills it
                    return fail(&proxy, "[launcher] the server did not answer within 60 seconds.");
                }
            }
        };
        if generation.load(Ordering::SeqCst) != my_gen {
            return; // a newer start replaced this one
        }
        port_now.store(port, Ordering::SeqCst);
        *slot.lock().unwrap() = Some(srv.clone());
        let _ = proxy.send_event(UserEvent::Ready(port));
        loop {
            std::thread::sleep(Duration::from_secs(1));
            if generation.load(Ordering::SeqCst) != my_gen {
                return;
            }
            if srv.exited() {
                return fail(&proxy, "[launcher] the server stopped.");
            }
        }
    });
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let fake = args.iter().any(|a| a == "--fake");
    let devtools = args.iter().any(|a| a == "--devtools");

    let Some(_guard) = instance::acquire() else {
        instance::focus_existing();
        return;
    };
    let paths = match Paths::from_env() {
        Ok(p) => Arc::new(p),
        Err(_) => return,
    };
    let _ = std::fs::create_dir_all(&paths.logs);

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    let saved = winstate::load(&paths.window_state());
    let mut wb = WindowBuilder::new()
        .with_title(instance::WINDOW_TITLE)
        .with_window_icon(Icon::from_resource(1, None).ok());
    wb = match saved {
        Some(s) => wb
            .with_inner_size(PhysicalSize::new(s.w, s.h))
            .with_position(PhysicalPosition::new(s.x, s.y))
            .with_maximized(s.maximized),
        None => wb.with_inner_size(LogicalSize::new(winstate::DEFAULT_W, winstate::DEFAULT_H)),
    };
    let window = wb.build(&event_loop).expect("could not create the window");
    if saved.is_none() {
        if let Some(m) = window.current_monitor() {
            let fits = LogicalSize::new(winstate::DEFAULT_W as f64 + 40.0, winstate::DEFAULT_H as f64 + 80.0)
                .to_physical::<u32>(m.scale_factor());
            if m.size().width < fits.width || m.size().height < fits.height {
                window.set_maximized(true);
            }
        }
    }

    let port_now = Arc::new(AtomicU16::new(0));
    let mut web_context = WebContext::new(Some(paths.webview.clone()));
    let nav_port = port_now.clone();
    let ipc_proxy = proxy.clone();
    let webview = WebViewBuilder::new_with_web_context(&mut web_context)
        .with_html(pages::splash_html())
        .with_devtools(devtools)
        .with_navigation_handler(move |url| {
            if allowed_in_window(&url, nav_port.load(Ordering::SeqCst)) {
                true
            } else {
                open_external(&url);
                false
            }
        })
        .with_new_window_req_handler(|url, _features| {
            open_external(&url);
            NewWindowResponse::Deny
        })
        .with_permission_handler(|kind| match kind {
            PermissionKind::Microphone => PermissionResponse::Allow,
            _ => PermissionResponse::Default,
        })
        .with_ipc_handler(move |req| {
            let _ = ipc_proxy.send_event(UserEvent::Ipc(req.body().clone()));
        })
        .build(&window)
        .expect("could not create the WebView (is Microsoft Edge WebView2 installed?)");

    let slot: Slot = Arc::new(Mutex::new(None));
    let generation = Arc::new(AtomicU64::new(0));
    start_server(paths.clone(), fake, slot.clone(), port_now.clone(), generation.clone(), proxy.clone());

    // The last size and position while not maximised, so un-maximising next time works.
    let mut normal = saved.unwrap_or(winstate::WinState {
        x: 100,
        y: 60,
        w: window.inner_size().width,
        h: window.inner_size().height,
        maximized: false,
    });

    event_loop.run(move |event, _target, control_flow| {
        // Exit must stick: later events in the same loop turn would otherwise undo it.
        if *control_flow != ControlFlow::Exit {
            *control_flow = ControlFlow::Wait;
        }
        let _keep_alive = &web_context;
        match event {
            Event::UserEvent(UserEvent::Ready(port)) => {
                let _ = webview.load_url(&format!("http://127.0.0.1:{port}/"));
            }
            Event::UserEvent(UserEvent::Failed(tail)) => {
                port_now.store(0, Ordering::SeqCst);
                slot.lock().unwrap().take();
                let _ = webview.load_html(&pages::failure_html(&tail));
            }
            Event::UserEvent(UserEvent::Ipc(msg)) => match msg.as_str() {
                "retry" => {
                    slot.lock().unwrap().take();
                    let _ = webview.load_html(&pages::splash_html());
                    start_server(paths.clone(), fake, slot.clone(), port_now.clone(), generation.clone(), proxy.clone());
                }
                "open-logs" => open_folder(&paths.logs),
                "quit" => *control_flow = ControlFlow::Exit,
                _ => {}
            },
            Event::WindowEvent { event: WindowEvent::Moved(_) | WindowEvent::Resized(_), .. } => {
                if !window.is_maximized() && !window.is_minimized() {
                    if let Ok(pos) = window.outer_position() {
                        let size = window.inner_size();
                        normal = winstate::WinState { x: pos.x, y: pos.y, w: size.width, h: size.height, maximized: false };
                    }
                }
            }
            Event::WindowEvent { event: WindowEvent::CloseRequested, .. } => {
                let busy = slot.lock().unwrap().as_ref().is_some_and(|s| s.live_runs());
                if busy {
                    let answer = unsafe {
                        MessageBoxW(
                            Some(HWND(window.hwnd() as *mut _)),
                            &HSTRING::from(CLOSE_PROMPT),
                            &HSTRING::from(instance::WINDOW_TITLE),
                            MB_YESNO | MB_ICONWARNING,
                        )
                    };
                    if answer != IDYES {
                        return;
                    }
                }
                let state = winstate::WinState { maximized: window.is_maximized(), ..normal };
                let _ = winstate::save(&paths.window_state(), &state);
                generation.fetch_add(1, Ordering::SeqCst); // the watcher must not report this stop
                slot.lock().unwrap().take(); // dropping the job kills the server tree
                *control_flow = ControlFlow::Exit;
            }
            _ => {}
        }
    });
}
