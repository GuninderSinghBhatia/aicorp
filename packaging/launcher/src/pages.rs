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
.dots::after { content: ""; animation: dots 1.2s steps(4) infinite; }
@keyframes dots { 0% { content: ""; } 25% { content: "."; } 50% { content: ".."; } 75% { content: "..."; } }
@media (prefers-reduced-motion: reduce) { .dots::after { animation: none; content: "..."; } }
"#;

fn page(title: &str, body: &str) -> String {
    format!(
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{title}</title><style>{STYLE}</style></head><body>{body}</body></html>"
    )
}

pub fn splash_html() -> String {
    page(
        "AI Corp",
        "<div class=\"card\" role=\"status\"><h1>AI Corp</h1><p class=\"dots\">Starting the office</p></div>",
    )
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
