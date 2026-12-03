//! The window's size, position and maximised state, kept in window.json between launches.

use serde::{Deserialize, Serialize};
use std::path::Path;

pub const DEFAULT_W: u32 = 1440;
pub const DEFAULT_H: u32 = 900;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct WinState {
    pub x: i32,
    pub y: i32,
    pub w: u32,
    pub h: u32,
    pub maximized: bool,
}

/// The saved state, or None when there is none or it cannot be read (then use defaults).
pub fn load(path: &Path) -> Option<WinState> {
    let text = std::fs::read_to_string(path).ok()?;
    let s: WinState = serde_json::from_str(&text).ok()?;
    (s.w >= 200 && s.h >= 150).then_some(s)
}

pub fn save(path: &Path, s: &WinState) -> std::io::Result<()> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    let text = serde_json::to_string_pretty(s).map_err(std::io::Error::other)?;
    std::fs::write(path, text)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn winstate_roundtrip() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("sub").join("window.json");
        let s = WinState { x: -8, y: 40, w: 1280, h: 800, maximized: true };
        save(&path, &s).unwrap();
        assert_eq!(load(&path), Some(s));
    }

    #[test]
    fn winstate_missing_file_is_none() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(load(&dir.path().join("nope.json")), None);
    }

    #[test]
    fn winstate_garbage_is_none() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("window.json");
        std::fs::write(&path, "{not json").unwrap();
        assert_eq!(load(&path), None);
        std::fs::write(&path, r#"{"x":0,"y":0,"w":0,"h":0,"maximized":false}"#).unwrap();
        assert_eq!(load(&path), None, "a zero-size window is not restored");
    }
}
