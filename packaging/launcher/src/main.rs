// AI Corp.exe: opens the office in its own window and runs the server it needs.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod config;
mod pages;
mod winstate;

fn main() {
    // The window and process manager come in the next step (server.rs, instance.rs).
    let _ = config::Paths::from_env();
}
