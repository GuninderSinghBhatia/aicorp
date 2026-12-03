# AI Corp Desktop App Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One `AI-Corp-Setup.exe` that installs AI Corp on a Windows 11 PC with no Python, uv or git, and an `AI Corp.exe` that opens the office in its own window and stops everything it started when closed.

**Architecture:** A Rust launcher (tao + wry + windows crate) owns the window and a job object and runs the bundled CPython's `python -m aicorp serve` on 127.0.0.1:8770. AI Corp gets a small "desktop mode" (`AICORP_DESKTOP=1`) for the few behaviours that differ. `packaging/build.ps1` stages pinned CPython + MinGit + the locked dependencies and packs them with Inno Setup.

**Tech Stack:** Python 3.13, FastAPI, vanilla JS office UI, Rust 1.98 (tao, wry, windows, ureq, serde_json), python-build-standalone, MinGit, Inno Setup 6, PowerShell 5.1.

**Spec:** `docs/superpowers/specs/2026-12-04-desktop-app-design.md` (read it with this plan).

## Global Constraints

- Work in worktree `d:\aicorp-wt\desktop`, branch `desktop-app`. Run Python with `uv run` (no `python` on PATH). Full suite takes ~10 min: run it in the background, one at a time.
- Without `AICORP_DESKTOP=1`, behaviour of `uv run aicorp serve` must be unchanged (every existing test still passes).
- Install dir `%LOCALAPPDATA%\Programs\AI Corp`; data dir (`AICORP_HOME`) `%LOCALAPPDATA%\AI Corp`; WebView2 data `%LOCALAPPDATA%\AI Corp\webview`; logs `%LOCALAPPDATA%\AI Corp\logs`.
- Preferred port **8770**, fallback a free port; host always `127.0.0.1`.
- Mutex name `Local\AICorpDesktop` (launcher and Inno `AppMutex`).
- Keyring service in desktop mode `aicorp-desktop`; otherwise `aicorp`.
- Server PATH order: `runtime\python`, `runtime\python\Scripts`, user PATH, `runtime\git\cmd` (last).
- Server env adds: `AICORP_HOME`, `AICORP_DESKTOP=1`, `PYTHONNOUSERSITE=1`, `AICORP_VOICE_STT=off`.
- Health wait: poll every 250 ms, up to 60 s. Failure screen shows the last 40 lines of `server.log`; keep the last 5 server logs.
- Window title "AI Corp", default 1440×900, state in `%LOCALAPPDATA%\AI Corp\window.json`.
- Close prompt text, exactly: "A project is still running. Closing AI Corp stops it. You can resume it next time from Runs. Close anyway?"
- Uninstall checkbox text, exactly: "Also delete my projects and history" (unticked by default).
- Agent prompt line, exactly: "To install packages, create a virtual environment in the project folder (`python -m venv .venv`) and use it."
- Downloads pinned with SHA-256 in `packaging/versions.json`; the build refuses a mismatch.
- No code signing, no auto-update, Windows only.
- Log each builder's call in `docs/decisions.md` as the project already does.

## Review Focus

1. **A second double-click while the server is still starting.** It must focus the first window and start no second server. Test: Task 7 step 5, "single instance while starting".
2. **Port 8770 held by something else (e.g. a dev server started with `--port 8770`).** The app must fall back and still open, not show the failure screen. Test: Task 5 `pick_port_falls_back_when_preferred_taken`.
3. **A data or user folder with spaces or non-ASCII characters (`C:\Users\Guninder Singh\…`).** Server start, git and `claude` must work. Test: Task 5 `server_command_quotes_paths_with_spaces`, and Task 9 acceptance runs on this PC, whose profile path has a space.
4. **Closing while a run is waiting for approval or a meeting seat (not busy).** No prompt, and the run is still waiting next launch, not shown as Interrupted. Test: Task 3 `test_waiting_run_is_not_interrupted`.
5. **Resume pressed twice, or on a finished, killed or waiting run.** 409, never a second graph invocation. Test: Task 3 `test_resume_refuses_wrong_states`.

---

## File Structure

```
src/aicorp/desktop.py                 NEW  is_desktop(), keyring_service(), open_folder()
src/aicorp/credentials.py             MOD  KEYRING_SERVICE -> keyring_service()
src/aicorp/github_account.py          MOD  same
src/aicorp/tools/shell.py             MOD  PIP_REQUIRE_VIRTUALENV in desktop mode
src/aicorp/roles/prompts.py           MOD  venv line in desktop mode
src/aicorp/runtime/resume.py          MOD  continue_run() split from CLI printing
src/aicorp/api/runner.py              MOD  resume(), interrupted flag
src/aicorp/api/schemas.py             MOD  RunSummary.interrupted
src/aicorp/api/app.py                 MOD  health.desktop, /resume, /open-folder
src/aicorp/ui/app.js, ui/index.html   MOD  desktop sign-in, Open folder, Resume, connect notice
tests/test_desktop.py                 NEW
tests/test_desktop_api.py             NEW
tests/ui/desktop.test.mjs             NEW
packaging/launcher/                   NEW  Cargo crate "aicorp-launcher" -> AI Corp.exe
  src/main.rs        window + event loop
  src/config.rs      paths, env, port, URL policy (pure, unit tested)
  src/server.rs      spawn in job object, health wait, log rotation
  src/instance.rs    mutex + hand-off to the running window
  src/pages.rs       splash and failure HTML
  src/winstate.rs    window.json load/save
  build.rs, app.ico, app.rc
packaging/versions.json, build.ps1, installer.iss, README.md   NEW
docs/superpowers/specs/2026-12-03-workers-and-orchestration.md MOD §6
```

---

### Task 1: Desktop mode flag, separate secrets, health

**Files:**
- Create: `src/aicorp/desktop.py`
- Modify: `src/aicorp/credentials.py:31` and every use of `KEYRING_SERVICE` (`grep -rn KEYRING_SERVICE src`, includes `github_account.py:68,82,92+`)
- Modify: `src/aicorp/api/app.py:223-225`
- Test: `tests/test_desktop.py`, `tests/test_api.py:86-88`

**Interfaces:**
- Produces: `aicorp.desktop.is_desktop(environ: Mapping[str, str] | None = None) -> bool` (true only when `AICORP_DESKTOP == "1"`); `aicorp.desktop.keyring_service() -> str` (`"aicorp-desktop"` or `"aicorp"`); `credentials.keyring_service()` re-exported for callers. `/api/health` adds `"desktop": bool`.

- [ ] **Step 1: Write failing tests** in `tests/test_desktop.py`:
  - `test_is_desktop_only_when_flag_is_1`: `is_desktop({})` False, `{"AICORP_DESKTOP": "1"}` True, `{"AICORP_DESKTOP": "true"}` False.
  - `test_keyring_service_by_mode(monkeypatch)`: unset → `"aicorp"`; set `"1"` → `"aicorp-desktop"`.
  - `test_github_token_uses_desktop_service(monkeypatch)`: with a fake keyring (pattern from `tests/test_github_account.py`) and `AICORP_DESKTOP=1`, saving a token writes service `"aicorp-desktop"` and nothing under `"aicorp"`.
  Update `tests/test_api.py::test_health` to expect `{"ok": True, "fake": True, "demo": "todo", "desktop": False}`.
- [ ] **Step 2: Run** `uv run pytest tests/test_desktop.py tests/test_api.py::test_health -q` → FAIL (module missing / key missing).
- [ ] **Step 3: Implement** `desktop.py`, replace the constant with `keyring_service()` at every call site (read the env at call time, not import time), add `"desktop": desktop.is_desktop()` to health.
- [ ] **Step 4: Run** the same tests plus `tests/test_claude_account.py tests/test_github_account.py tests/test_chatgpt_account.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(desktop): desktop mode flag, separate keyring service, health flag`.

### Task 2: Agents cannot change the bundled Python

**Files:**
- Modify: `src/aicorp/tools/shell.py:49-65` (`shell_env`)
- Modify: `src/aicorp/roles/prompts.py:65-100` (`build_turn_messages`, the system-message lines near "Your tools:")
- Test: `tests/test_desktop.py`

**Interfaces:**
- Consumes: `desktop.is_desktop()` (Task 1).

- [ ] **Step 1: Write failing tests:**
  - `test_shell_env_requires_virtualenv_in_desktop_mode`: `shell_env({"PATH": "x", "AICORP_DESKTOP": "1"})["PIP_REQUIRE_VIRTUALENV"] == "1"`; and `"AICORP_DESKTOP"` not in the result (AICORP_* stays filtered).
  - `test_shell_env_unchanged_outside_desktop`: `"PIP_REQUIRE_VIRTUALENV" not in shell_env({"PATH": "x"})`.
  - `test_prompt_has_venv_line_only_in_desktop(monkeypatch)`: build turn messages for a builder agent (reuse the fixture style in `tests/test_roles.py`); the exact Global-Constraints line is present with `AICORP_DESKTOP=1`, absent without.
- [ ] **Step 2: Run** `uv run pytest tests/test_desktop.py -q` → the 3 new tests FAIL.
- [ ] **Step 3: Implement.** `shell_env` decides from its `environ` argument (`is_desktop(src)`) and sets the var after filtering. Prompt line appended only for agents whose tools include `shell` (or `run_tests`) — check the tool names in `roles/templates/code_company.yaml`.
- [ ] **Step 4: Run** `uv run pytest tests/test_desktop.py tests/test_tools.py tests/test_roles.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(desktop): keep agents out of the bundled Python`.

### Task 3: Interrupted runs and the resume endpoint

**Files:**
- Modify: `src/aicorp/runtime/resume.py:80-118` — split `_resume`
- Modify: `src/aicorp/api/runner.py` (`ThreadRunController.summary`, new `resume`)
- Modify: `src/aicorp/api/schemas.py:61-70`
- Modify: `src/aicorp/api/app.py` (new route next to `/kill`)
- Test: `tests/test_desktop_api.py` (use the `api` fixture pattern from `tests/test_api.py:24-60`, fake LLM)

**Interfaces:**
- Produces:
  - `resume.continue_run(company: Company, run: Run, *, fake: bool) -> bool` — the non-printing core of `_resume`: returns False when the run waits for the owner (`snap.interrupts`) and does nothing; raises `WrongState` when there is no checkpoint (`not snap.next`); otherwise clears the stale git lock, fast-forwards fake scripts, emits `RUN_RESUMED`, calls `company._invoke(None, run_id)`, returns True. `_resume` keeps its CLI output by calling it.
  - `RunSummary.interrupted: bool = False` — True iff status in `("planning", "running")`, not `killed`, not `busy`, and neither `owner_prompt_waiting` nor `meeting_seat_waiting` (both in `api/runner.py`).
  - `ThreadRunController.resume(run_id: str) -> None` — `WrongState` unless `interrupted`; reserves the slot like `approve`, launches `continue_run` with `skip_planning=False`.
  - `POST /api/runs/{run_id}/resume` → 202 `ActionAccepted(action="resume")`; 409 on `WrongState`/`Busy` (same mapping as `/approve`), 404 unknown run.

- [ ] **Step 1: Write failing tests** (fake LLM):
  - `test_interrupted_after_restart`: start + approve a todo run, wait until a `agent.turn` event exists, then build a **new** controller/app on the same `settings` (simulates restart, old thread abandoned via `ctl.kill`-free path: stop the old one by making its LLM raise, or emit nothing more — use whatever `tests/test_resume_crash.py` does to fake a crash); `GET /api/runs/{id}` → `interrupted is True`.
  - `test_resume_finishes_interrupted_run`: on that restarted app, `POST /resume` → 202, then status reaches `finished` within 60 s.
  - `test_waiting_run_is_not_interrupted`: a run at `awaiting_approval` → `interrupted is False`.
  - `test_resume_refuses_wrong_states`: `/resume` on an `awaiting_approval` run → 409; on a finished run → 409; second `/resume` while the first is busy → 409.
- [ ] **Step 2: Run** `uv run pytest tests/test_desktop_api.py -q` → FAIL.
- [ ] **Step 3: Implement** the split, the flag in `summary()`, `resume()`, the route. `demo` for fake runs: `resume.demo_for(run)`.
- [ ] **Step 4: Run** `uv run pytest tests/test_desktop_api.py tests/test_resume_crash.py tests/test_api.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(api): interrupted runs and POST /api/runs/{id}/resume`.

### Task 4: Open a run's folder

**Files:**
- Modify: `src/aicorp/desktop.py`, `src/aicorp/api/app.py`
- Test: `tests/test_desktop_api.py`

**Interfaces:**
- Produces: `desktop.open_folder(path: Path) -> None` (calls `os.startfile`; tests monkeypatch it). `POST /api/runs/{run_id}/open-folder` → 200 `{"opened": true}`; 404 when not desktop mode or unknown run; 409 when the workspace folder does not exist yet. Path = `WorkspaceManager(settings)._root(run_id)` (its `ValueError` on a bad id → 404; do not duplicate the regex). No request body.

- [ ] **Step 1: Write failing tests:** `test_open_folder_404_outside_desktop`; `test_open_folder_opens_workspace(monkeypatch)` (records the path; equals `workspaces_dir / run_id`); `test_open_folder_409_before_workspace_exists`; `test_open_folder_rejects_bad_run_id` (`/api/runs/..%5C..%5Cx/open-folder` → 404 or 422, `open_folder` never called).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** `uv run pytest tests/test_desktop_api.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(api): open a run's folder in desktop mode`.

### Task 5: Office UI for desktop mode

**Files:**
- Modify: `src/aicorp/ui/api.js` (add `resume(runId)`, `openFolder(runId)`, `health()` if missing)
- Modify: `src/aicorp/ui/app.js` (`connectChatGPT` ~line 466; run panel actions; lobby)
- Modify: `src/aicorp/ui/index.html` (buttons, notice element)
- Test: `tests/ui/desktop.test.mjs` (style of `tests/ui/api.test.mjs`)

**Interfaces:**
- Consumes: `/api/health.desktop` (Task 1), `RunSummary.interrupted` + `/resume` (Task 3), `/open-folder` (Task 4), `/api/account` fields `needs_connection`, `missing` (existing, `account.py:159-160`).
- Produces: exported pure helpers in `app.js` (or a new `ui/desktop.js` if `app.js` has no exports): `runActions(summary, desktop) -> string[]` returning a subset of `["resume", "open-folder"]`; `signInOpenOrder(desktop) -> "url-first" | "blank-first"`.

- [ ] **Step 1: Write failing tests:** `runActions({interrupted:true}, true)` includes both; `runActions({interrupted:false}, false)` is `[]` (open-folder is desktop only; resume shows whenever `interrupted`, desktop or not); `signInOpenOrder(true) === "url-first"`, `(false) === "blank-first"`.
- [ ] **Step 2: Run** `node --test tests/ui/desktop.test.mjs` → FAIL.
- [ ] **Step 3: Implement.** In desktop mode `connectChatGPT` awaits `chatgptStart()` then `window.open(url, "_blank")`, keeping the existing 2 s poll. Runs list shows an "Interrupted" label for `interrupted`. Lobby shows a one-line notice linking to Connect when `account.needs_connection` is true, and the prompt bar's submit is disabled while it shows. Match existing styles; no new colours.
- [ ] **Step 4: Run** `node --test tests/ui/*.test.mjs` and `uv run pytest tests/test_ui_js.py tests/test_ui_static.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(ui): desktop sign-in, resume, open folder, connect notice`.

### Task 6: Launcher core (pure, unit tested)

**Files:**
- Create: `packaging/launcher/Cargo.toml` (package `aicorp-launcher`, `[[bin]] name = "AI Corp"`, release `opt-level="z"`, `lto=true`, `windows_subsystem = "windows"` in main.rs), `src/config.rs`, `src/winstate.rs`, `src/pages.rs`
- Test: `#[cfg(test)]` modules in those files

**Interfaces:**
- Produces:
  - `struct Paths { install: PathBuf, data: PathBuf, logs: PathBuf, webview: PathBuf, python: PathBuf, git_cmd: PathBuf }`, `Paths::from_env(exe: &Path, local_app_data: &Path) -> Paths` (install = exe's folder).
  - `fn server_env(p: &Paths, user_path: &str) -> Vec<(String, String)>` — the Global-Constraints env and PATH order.
  - `fn server_args(port: u16, fake: bool) -> Vec<String>` → `["-m","aicorp","serve","--host","127.0.0.1","--port",N]` + `["--fake"]`.
  - `fn pick_port(preferred: u16) -> u16` — try binding `127.0.0.1:preferred`, else bind `:0`.
  - `fn allowed_in_window(url: &str, port: u16) -> bool` — true only for `http://127.0.0.1:{port}/…` and the internal splash/failure pages; everything else goes to the browser.
  - `struct WinState { x: i32, y: i32, w: u32, h: u32, maximized: bool }`, `load(path) -> Option<WinState>`, `save(path, &WinState)`; default 1440×900.
  - `fn splash_html() -> String`, `fn failure_html(log_tail: &str) -> String` (HTML-escape the log; buttons post `retry` / `open-logs` / `quit` via `window.ipc.postMessage`).
  - `fn tail_lines(text: &str, n: usize) -> String`.

- [ ] **Step 1: Write failing tests:** `server_env_path_order` (python, Scripts, user PATH, git\cmd last); `server_env_sets_flags` (AICORP_HOME, AICORP_DESKTOP=1, PYTHONNOUSERSITE=1, AICORP_VOICE_STT=off); `server_command_quotes_paths_with_spaces` (a `Paths` under `C:\Users\A B\…` survives into the `Command` unchanged — assert on `Command::get_program`/`get_args`, no manual quoting); `pick_port_falls_back_when_preferred_taken` (hold a listener on a port, `pick_port(that)` returns a different bindable port); `pick_port_uses_preferred_when_free`; `allowed_in_window` cases (`http://127.0.0.1:8770/x` true; `http://127.0.0.1:9999/` false; `https://auth.openai.com/…` false; `http://localhost:8770/` false); `winstate_roundtrip`, `winstate_missing_file_is_none`, `winstate_garbage_is_none`; `failure_html_escapes` (`<script>` in the log is escaped); `tail_lines_keeps_last_40`.
- [ ] **Step 2: Run** `cargo test --manifest-path packaging/launcher/Cargo.toml` → FAIL (compile errors).
- [ ] **Step 3: Implement.** Splash and failure pages use the office font stack and warm palette from `src/aicorp/ui/styles.css`, inline (no file loads).
- [ ] **Step 4: Run** the same → PASS.
- [ ] **Step 5: Commit** `feat(launcher): config, port, URL policy, window state, pages`.

### Task 7: Launcher process manager and window

**Files:**
- Create: `packaging/launcher/src/server.rs`, `src/instance.rs`, `src/main.rs`, `build.rs`, `app.rc`, `app.ico` (an original simple icon; generate a 256/48/32/16 .ico from a drawn SVG — no third-party art)

**Interfaces:**
- Consumes: Task 6 functions.
- Produces:
  - `instance::acquire() -> Option<InstanceGuard>` (named mutex `Local\AICorpDesktop`); `instance::focus_existing()` — find the window by its class name and `SetForegroundWindow` (restore if minimised).
  - `server::Server::start(p: &Paths, port: u16, fake: bool) -> io::Result<Server>` — creates the job object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), spawns `python.exe` with `CREATE_SUSPENDED | CREATE_NO_WINDOW`, assigns it, resumes it; stdout+stderr to `logs\server.log` after rotating to `server.1.log`…`server.4.log`.
  - `Server::wait_healthy(&self, timeout: Duration) -> Result<(), StartError>` (GET `/api/health`, 250 ms period; `StartError::Exited` if the process ended).
  - `Server::live_runs(&self) -> bool` — GET `/api/runs`, true if any summary has `busy == true`; false on any error.
  - `Server::exited(&self) -> bool`.

- [ ] **Step 1: Unit tests** in `server.rs` that can run on CI-less Windows: `rotate_logs_keeps_five` (temp dir, 6 rotations → files `server.log` + `server.1..4.log`); `live_runs_parses_busy` (feed the JSON parser a sample `/api/runs` body; factor the parse into `fn any_busy(json: &str) -> bool`).
- [ ] **Step 2: Run** `cargo test …` → FAIL. **Step 3: Implement** `server.rs`, `instance.rs`, then `main.rs`:
  1. `--devtools`, `--fake` args. If `acquire()` is None → `focus_existing()`, exit 0.
  2. Window (tao) with title, icon, saved state; WebView (wry) with data dir `webview`, `with_navigation_handler` → `allowed_in_window` else `ShellExecuteW("open", url)` and cancel; `with_new_window_req_handler` → browser, deny; permission handler allows microphone; devtools per flag; IPC handler for failure-page buttons.
  3. Show `splash_html()`; start server on a background thread with `pick_port(8770)`; on healthy → load `http://127.0.0.1:{port}/` via `EventLoopProxy`; on error → `failure_html(tail_lines(server.log, 40))`. Retry re-runs this step (new job object). A watcher thread checks `exited()` every 1 s and shows the failure page if the server dies.
  4. On `CloseRequested`: if `live_runs()` → `MessageBoxW` Yes/No with the exact Global-Constraints text; No → keep running. Then save `WinState` and exit (dropping the job kills the tree).
  If server bind fails at the chosen port (process exits within 2 s and the log contains "address already in use" / WinError 10048), retry once with `pick_port(0)`.
- [ ] **Step 4: Run** `cargo test` → PASS; `cargo build --release` → `target\release\AI Corp.exe`.
- [ ] **Step 5: Manual check against the dev tree** (no installer yet): run with env `AICORP_LAUNCHER_PYTHON=d:\aicorp-wt\desktop\.venv\Scripts\python.exe` (a dev-only override in `Paths::from_env`, ignored when empty; add a test `python_override_used_when_set` to Task 6's config tests). Check: window opens on 8770 with `--fake`; second double-click focuses it ("single instance while starting": double-click again within 1 s of the first, Task Manager shows one python.exe); external link opens in browser; close during a fake run shows the prompt; after close, no `python.exe` with the app's command line (`Get-CimInstance Win32_Process | ? CommandLine -like '*aicorp serve*'` empty).
- [ ] **Step 6: Commit** `feat(launcher): job object, single instance, splash, failure page, close prompt`.

### Task 8: Build script and installer

**Files:**
- Create: `packaging/versions.json`, `packaging/build.ps1`, `packaging/installer.iss`, `packaging/README.md`
- Modify: `pyproject.toml` — add optional extra `desktop = ["pytest>=9.2.0"]` (the tester needs pytest at runtime); run `uv lock`
- Modify: `.gitignore` — `packaging/build/`, `packaging/dist/`, `packaging/cache/`, `packaging/launcher/target/`

**Interfaces:**
- `versions.json`: `{"python": {"version": "3.13.x", "url": "…cpython-3.13.x+YYYYMMDD-x86_64-pc-windows-msvc-install_only.tar.gz", "sha256": "…"}, "mingit": {"version": "…", "url": "…MinGit-…-64-bit.zip", "sha256": "…"}}` — pick the newest releases at build time, record real hashes (download once, `Get-FileHash`).
- `build.ps1 [-SkipInstaller]` → `packaging\dist\AI-Corp-Setup-<version>.exe`; exit code non-zero on any failure (`$ErrorActionPreference = 'Stop'`).

- [ ] **Step 1: Write `build.ps1`** with the spec's steps 4.7.1–7. Dependency install: `uv export --frozen --no-dev --extra desktop --no-hashes --no-emit-project -o build\requirements.txt`, `uv build --wheel -o build\wheel`, then `stage\runtime\python\python.exe -m pip install --no-deps --no-compile -r build\requirements.txt build\wheel\aicorp-*.whl`. Verify the wheel contains `aicorp/ui/index.html`, `aicorp/ui/fonts/`, `aicorp/bus/schema.sql`, `aicorp/roles/templates/*.yaml` (fail the build if not). Strip `__pycache__`.
- [ ] **Step 2: Stage smoke test inside `build.ps1`:** with `$env:PATH = "C:\Windows\System32"`, run `python.exe -m aicorp --help` (exit 0) and start `python.exe -m aicorp serve --fake --port <free>` with `AICORP_HOME` in a temp dir, poll `/api/health` up to 60 s, assert `ok`, stop it. Also run `runtime\git\cmd\git.exe --version`.
- [ ] **Step 3: Write `installer.iss`:** `AppName=AI Corp`, `AppVersion` from `/DAppVersion=`, `PrivilegesRequired=lowest`, `DefaultDirName={localappdata}\Programs\AI Corp`, `AppMutex=Local\AICorpDesktop`, `OutputBaseFilename=AI-Corp-Setup-{#AppVersion}`, `SetupIconFile`, `Compression=lzma2/ultra64`, `SolidCompression=yes`. Icons: `{autoprograms}\AI Corp`, `{autoprograms}\AI Corp projects` → `{localappdata}\AI Corp\workspaces`, `{autodesktop}\AI Corp` (task, checked). `[Run]` postinstall launch. `[Code]`: uninstall page checkbox with the exact text; if ticked, delete `{localappdata}\AI Corp` and run `cmdkey /list` → delete every target whose name contains `aicorp-desktop` (keyring's Windows backend stores entries as `<user>@<service>`; confirm the format and log it in decisions.md).
- [ ] **Step 4: Install Inno Setup** on the build machine: `winget install --id JRSoftware.InnoSetup -e`. Run `powershell -File packaging\build.ps1` → installer produced, smoke test passed.
- [ ] **Step 5: Write `packaging/README.md`:** build prerequisites (Rust, uv, Inno Setup), the one command, bumping the pinned versions, and the acceptance checklist from spec 4.8 verbatim.
- [ ] **Step 6: Commit** `build: desktop installer pipeline`.

### Task 9: Acceptance, docs, wrap-up

**Files:**
- Modify: `docs/superpowers/specs/2026-12-03-workers-and-orchestration.md` §6 (local app first, cloud later; link the desktop spec)
- Modify: `README.md` (Quick start: "Desktop app" subsection: run the installer, or build it with `packaging\build.ps1`), `CHANGELOG.md`
- Modify: `docs/decisions.md` (builder's calls)

- [ ] **Step 1:** Run the full suite in the background: `uv run pytest -q` → all pass. `cargo test` → pass.
- [ ] **Step 2:** Walk the 10-item acceptance checklist (spec 4.8) on this PC with the built installer. For item 2 (no Python/git), launch from a PowerShell where `$env:PATH` is `C:\Windows\System32;C:\Windows` and start `AI Corp.exe --fake` from there. Item 6 (real Claude plan run) needs the owner's go-ahead because it uses their plan: ask before running it. Record each item's result (pass/fail + note) in `packaging/README.md` under "Last acceptance run".
- [ ] **Step 3:** Fix anything that failed (each fix with a test where one can be written), rerun the affected items.
- [ ] **Step 4:** Update the docs above. Commit `docs: desktop app`.
