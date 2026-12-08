//! The two built-in pages: the splash while the server starts, and the failure screen.
//! Inline styles only (no file loads), in the office's palette and fonts.

const STYLE: &str = r#"
:root { --ink:#1d1b2f; --ink-soft:#4b4866; --paper:#f6f1e4; --paper-2:#e9dfc8; --ground:#26283f;
  --owner:#3d6ee6; --kill:#d7303a; --term:#15161f; --term-ink:#d4d8ea; }
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body { background: var(--ground); color: var(--paper); display: grid; place-items: center;
  font: 15px/1.5 system-ui, "Segoe UI Variable Text", "Segoe UI", sans-serif; }
.card { background: var(--paper); color: var(--ink); border: 2px solid var(--ink);
  box-shadow: 4px 4px 0 #000; padding: 24px 28px; max-width: min(860px, 92vw); }
h1 { font: 600 20px/1.2 "Courier New", monospace; letter-spacing: .04em; text-transform: uppercase; margin: 0 0 8px; }
p { margin: 0 0 12px; color: var(--ink-soft); }
pre { background: var(--term); color: var(--term-ink); padding: 12px; margin: 0 0 16px; max-height: 50vh;
  overflow: auto; font: 12px/1.45 "Cascadia Mono", Consolas, monospace; white-space: pre-wrap; }
button { font: 600 14px "Courier New", monospace; padding: 8px 14px; margin-right: 8px; cursor: pointer;
  background: var(--paper-2); color: var(--ink); border: 2px solid var(--ink); box-shadow: 2px 2px 0 var(--ink); }
button.primary { background: var(--owner); color: #fff; }
button:focus-visible { outline: 3px solid var(--owner); outline-offset: 2px; }
.splash { text-align: center; min-width: 320px; padding: 28px 40px 26px; }
.splash h1 { font-size: 24px; letter-spacing: .12em; margin-bottom: 4px; }
.splash p { margin: 0; }
.building { display: grid; grid-template-columns: repeat(4, 16px); gap: 6px; width: max-content;
  margin: 0 auto 18px; padding: 12px 12px 0; background: var(--ground); border: 2px solid var(--ink);
  box-shadow: 3px 3px 0 var(--ink); }
.building i { width: 16px; height: 13px; background: #3a3d5c; animation: lit 2.4s infinite;
  animation-delay: var(--d); }
.building b { grid-column: 2 / span 2; height: 16px; margin-top: 2px; background: var(--paper-2);
  border: 2px solid var(--ink); border-bottom: 0; }
@keyframes lit { 0%, 12% { background: #3a3d5c; box-shadow: none; }
  20%, 78% { background: #f2c14e; box-shadow: 0 0 8px #f2c14e99; } 86%, 100% { background: #3a3d5c; box-shadow: none; } }
.dots i { font-style: normal; opacity: .15; animation: dot 1.2s ease-in-out infinite; }
.dots i:nth-child(2) { animation-delay: .2s; }
.dots i:nth-child(3) { animation-delay: .4s; }
@keyframes dot { 0%, 60%, 100% { opacity: .15; } 30% { opacity: 1; } }
.bar { position: relative; height: 10px; margin-top: 18px; overflow: hidden; background: var(--paper-2);
  border: 2px solid var(--ink); }
.bar span { position: absolute; top: 0; bottom: 0; left: 0; width: 35%; background: var(--owner);
  animation: slide 1.4s ease-in-out infinite; }
@keyframes slide { from { left: -35%; } to { left: 100%; } }
@media (prefers-reduced-motion: reduce) {
  .dots i, .building i, .bar span { animation: none; }
  .dots i { opacity: 1; }
  .building i { background: #f2c14e; }
  .bar span { width: 100%; opacity: .5; }
}
"#;

fn page(title: &str, body: &str) -> String {
    format!(
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{title}</title><style>{STYLE}</style></head><body>{body}</body></html>"
    )
}

/// Windows of the little office building light up in this scattered order (seconds of delay).
const WINDOW_DELAYS: [f32; 12] = [0.0, 0.9, 0.4, 1.5, 1.2, 0.2, 1.8, 0.6, 0.7, 1.4, 0.1, 1.1];

pub fn splash_html() -> String {
    let windows: String = WINDOW_DELAYS.iter().map(|d| format!("<i style=\"--d:{d}s\"></i>")).collect();
    let body = format!(
        "<div class=\"card splash\" role=\"status\">\
<div class=\"building\" aria-hidden=\"true\">{windows}<b></b></div>\
<h1>AI Corp</h1>\
<p>Starting the office<span class=\"dots\" aria-hidden=\"true\"><i>.</i><i>.</i><i>.</i></span></p>\
<div class=\"bar\" aria-hidden=\"true\"><span></span></div></div>"
    );
    page("AI Corp", &body)
}

/// The failure screen with the end of server.log. Buttons send "retry", "open-logs" or
/// "quit" to the launcher over the WebView's IPC channel.
pub fn failure_html(log_tail: &str) -> String {
    let log = escape(log_tail);
    let body = format!(
        "<div class=\"card\" role=\"alert\"><h1>AI Corp could not start</h1>\
<p>The office server stopped or did not answer. The end of its log:</p>\
<pre>{log}</pre>\
<button class=\"primary\" onclick=\"window.ipc.postMessage('retry')\">Retry</button>\
<button onclick=\"window.ipc.postMessage('open-logs')\">Open log folder</button>\
<button onclick=\"window.ipc.postMessage('quit')\">Quit</button></div>"
    );
    page("AI Corp could not start", &body)
}

pub fn escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(c),
        }
    }
    out
}

/// The last `n` lines of `text`.
pub fn tail_lines(text: &str, n: usize) -> String {
    let lines: Vec<&str> = text.lines().collect();
    lines[lines.len().saturating_sub(n)..].join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failure_html_escapes() {
        let html = failure_html("boom <script>alert(1)</script> & 'x'");
        assert!(!html.contains("<script>alert"));
        assert!(html.contains("&lt;script&gt;alert(1)&lt;/script&gt; &amp; &#39;x&#39;"));
        for msg in ["retry", "open-logs", "quit"] {
            assert!(html.contains(&format!("postMessage('{msg}')")), "{msg}");
        }
    }

    #[test]
    fn splash_is_a_page() {
        let html = splash_html();
        assert!(html.starts_with("<!DOCTYPE html>"));
        assert!(html.contains("Starting the office"));
    }

    #[test]
    fn tail_lines_keeps_last_40() {
        let text: String = (1..=100).map(|i| format!("line {i}\n")).collect();
        let t = tail_lines(&text, 40);
        let lines: Vec<&str> = t.lines().collect();
        assert_eq!(lines.len(), 40);
        assert_eq!(lines[0], "line 61");
        assert_eq!(lines[39], "line 100");
        assert_eq!(tail_lines("a\nb", 40), "a\nb");
        assert_eq!(tail_lines("", 40), "");
    }
}
