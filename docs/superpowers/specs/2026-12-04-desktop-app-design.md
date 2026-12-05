# AI Corp desktop app (Windows installer) — design

Date: 2026-12-04. Status: draft for the owner's approval. Branch: `desktop-app` (worktree
`d:\aicorp-wt\desktop`, from `github-backup` at 88314b3).

## 1. Intent

The owner wants to build projects with AI Corp on their own PC from a real desktop app:
run one `AI-Corp-Setup.exe`, get an "AI Corp" icon, double-click, and the office opens in its
own window. No terminal, no `uv run aicorp serve`, no Python, uv or git needed on the PC.

Why now: AI Corp will have a local and a cloud version. Local comes first, because it is
where the owner can use the app, find what breaks and fix it. The cloud version is built
after, on what the local one teaches. This supersedes section 6 of
`2026-12-03-workers-and-orchestration.md`, which described the desktop app as a thin
client of the cloud; that section is updated to point here (local app first, cloud later,
the desktop app may later also connect to the cloud).

## 2. Goals, non-goals, anti-goals

Goals
- One installer that sets up everything AI Corp needs to run and to build projects on a
  Windows 11 PC that has no Python, uv or git.
- A native-feeling app: own window and taskbar icon, Start-menu and desktop shortcuts, one
  copy at a time, fast start with a splash, clear error screen if something fails.
- Closing the app stops everything it started: the server, every agent command and test
  process. Nothing is left running in the background.
- All of today's office works inside the window (floor, panels, approvals, kill switch,
  Connect, Library, Metrics), with the exceptions listed in 4.6.
- Built projects are easy to find on disk.
- Reproducible build: one script on the build machine produces the installer.

Non-goals (for this version)
- Cloud mode, or connecting the desktop app to a cloud control plane.
- macOS or Linux builds.
- Code signing (the installer will trigger a SmartScreen "unknown publisher" warning; the
  owner clicks "Run anyway"). Auto-update. Both come when other people install it.
- An API-key option for other users (see 6).
- Rewriting any of AI Corp's Python in Rust. Only the launcher is Rust.
- Windows sandboxing of agent commands (a later Rust helper; separate job).

Anti-goals (would make this a failure even if it technically works)
- Orphaned `python.exe`, `claude.exe` or test processes after the window is closed or the
  launcher crashes.
- Agents changing the app's own Python (for example `pip install` into the bundled runtime),
  so the app breaks or behaves differently over time.
- The server reachable from anything other than this PC.
- Losing the owner's projects, history or settings on upgrade or uninstall.
- A desktop build that behaves differently from `uv run aicorp serve` (same code, same
  results), so bugs found in one are bugs in the other.

## 3. Constraints

- Code base: Python 3.13, FastAPI + uvicorn office server (`aicorp serve`,
  `src/aicorp/api/server.py`), one-page office UI (`src/aicorp/ui/`), SQLite store and
  checkpoints under `AICORP_HOME` (default today: `./.aicorp`).
- Agents run commands on this computer through `src/aicorp/tools/shell.py`; `python`
  resolves to the interpreter running AI Corp (its folder goes first on PATH). Git is called
  as `git` from PATH (`workspace/manager.py`, `repos/local.py`, `repos/github.py`).
- Claude plan seats need Anthropic's `claude` CLI, found with `shutil.which("claude")`
  (`claude_plan.py`). It cannot be bundled: it is Anthropic's software and each user signs in
  to their own plan. Personal use only (docs/claude-connect-plan.md, Path B).
- ChatGPT sign-in needs the office at `http://127.0.0.1:<any port>/` (loopback callback,
  `chatgpt.py` `check_redirect`).
- Build machine (this PC) has Rust 1.98, uv 0.13.1 and winget. Inno Setup is not installed
  yet (install with winget on the build machine only).
- WebView2 (the Edge engine) ships with Windows 11. It does not support the Web Speech API
  speech recognition the office's push-to-talk uses (`ui/voice/voice.js`).

## 4. Design

### 4.1 Approaches considered

1. **Chosen: real Python in a folder, a Rust launcher, an Inno Setup installer.** The
   installer carries a standalone CPython 3.13 with AI Corp and its locked dependencies
   installed into it, a portable git (MinGit), and `AI Corp.exe` (Rust). Same code as
   development, agents can use the same Python, clean uninstall and upgrade. About 250 MB.
2. PyInstaller-frozen exe. Rejected: LangChain and LangGraph import modules dynamically,
   which freezing breaks at runtime; agents would still need a separate Python for tests;
   every fix means hunting hidden imports and a slow rebuild.
3. Electron or Tauri shell. Rejected for now: needs 1 or 2 underneath anyway, plus a Node or
   full Tauri toolchain and a second code base. Its gains (polished installer, auto-update)
   are non-goals for this version.

Inside the window the UI is the existing office web page (owner confirmed: a native window
around the page, not a native-widget rewrite). The window itself is Rust (wry), not
pywebview, so the process manager and window are one small native exe (owner's choice to
use Rust where it fits).

### 4.2 What gets installed where

Per-user install, no admin rights needed.

```
%LOCALAPPDATA%\Programs\AI Corp\        (install dir, replaced on upgrade)
  AI Corp.exe                           Rust launcher: window + process manager
  app.ico
  runtime\python\                       python-build-standalone CPython 3.13 (pinned)
    python.exe, Lib\site-packages\aicorp + locked deps
  runtime\git\                          MinGit (pinned), cmd\git.exe
  VERSION                               app version (from pyproject.toml)

%LOCALAPPDATA%\AI Corp\                 (data dir = AICORP_HOME; kept on upgrade)
  aicorp.sqlite, checkpoints.sqlite, git\, secrets\, models.json, ...
  workspaces\<run_id>\                  every project the company builds
  logs\launcher.log, logs\server.log
```

Built projects stay where AI Corp already puts them (`<home>/workspaces/<run_id>`), so no
workspace code changes. To make them easy to find, the office gets an **Open folder** action
on a run (desktop mode only; see 4.5) and the Start-menu folder gets an "AI Corp projects"
shortcut to `%LOCALAPPDATA%\AI Corp\workspaces`. Builder's call: whether runs get a readable
folder name (slug of the goal) is out of scope; keep run ids.

The owner's existing development data in `D:\aicorp\.aicorp` is not moved or read by the
app. The desktop app starts with an empty data dir. (Builder's call; an "import from a dev
folder" is a later nicety.)

### 4.3 The launcher (`AI Corp.exe`, Rust)

Crates: `tao` + `wry` (window and WebView2), `windows` (job object, mutex, ShellExecute,
message box), plus small std-only code for ports and HTTP polling (or `ureq`). No async
runtime needed.

Start-up sequence
1. **Single instance.** Create a named mutex `Local\AICorpDesktop`. If it already exists,
   find the running window, bring it to the front, exit. (The Inno Setup installer uses the
   same mutex name as `AppMutex` so it can tell the app is running during upgrade/uninstall.)
2. **Job object** with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. The launcher puts the server
   process in it (created suspended, assigned, then resumed), so when the launcher exits for any reason (closed, crashed, killed in
   Task Manager) Windows kills the server and everything it spawned: `claude`, git,
   `python -m pytest`, agent commands. Child processes inherit the job by default; AI Corp
   code must not create processes with `CREATE_BREAKAWAY_FROM_JOB` (it does not today).
3. **Port.** A fixed preferred port, **8770** (not the dev server's 8765, so both can run
   at once). The page's settings live in `localStorage`, which is keyed by origin (port
   included), so a stable port keeps them across launches. If 8770 is taken, fall back to a
   free port (`127.0.0.1:0`) and log it; settings for that session start from defaults.
   (Builder-check answer, my call: a stable port beats moving prefs to the server for now.)
   The WebView2 user-data folder is `%LOCALAPPDATA%\AI Corp\webview`, so storage persists.
4. **Server.** Spawn `runtime\python\python.exe -m aicorp serve --host 127.0.0.1 --port N`
   with `CREATE_NO_WINDOW`, stdout/stderr to `logs\server.log` (rotated: keep the last 5).
   Environment = the user's environment plus:
   - `AICORP_HOME=%LOCALAPPDATA%\AI Corp`
   - `AICORP_DESKTOP=1` (turns on the desktop-only behaviour in 4.5)
   - PATH = `runtime\python`, `runtime\python\Scripts`, then the user's own PATH, then
     `runtime\git\cmd` **last**. The bundled MinGit is only a fallback: where the user has
     Git for Windows, it wins. This matters because Claude Code on Windows finds Git Bash
     through the `git` on PATH, and MinGit has no bash; putting MinGit first could break
     every Claude plan seat. (Builder-check answer, my call. On a PC with no Git for
     Windows, agents still get git from MinGit; Claude plan seats then need the user to
     install Git for Windows, which Claude Code's own installer asks for anyway. The
     first-launch check in 4.5.4 surfaces whatever `claude auth status` reports.)
   - `PYTHONNOUSERSITE=1` (ignore any packages in the user's own Python user site)
   - `--fake` passed through when the launcher is started with `--fake` (for testing the
     installed app without model calls).
5. **Splash.** The window opens at once on a small built-in page ("Starting AI Corp…").
   Poll `GET http://127.0.0.1:N/api/health` every 250 ms, up to 60 s. On success, navigate to
   `http://127.0.0.1:N/`.
6. **Failure screen.** If the server exits or health does not answer in time: an error page
   in the window with the last 40 lines of `server.log`, and buttons **Retry**, **Open log
   folder**, **Quit**.
7. While running: if the server process exits unexpectedly, show the failure screen (do not
   silently restart; a crash loop is worse than a clear message).

Window
- Title "AI Corp", app icon, starts at 1440×900 or maximised if the screen is smaller;
  remembers size, position and maximised state in `%LOCALAPPDATA%\AI Corp\window.json`.
- Navigation is locked to `http://127.0.0.1:N/`. Any other URL, `target=_blank` link or
  `window.open` call opens in the user's default browser (ShellExecute) and is cancelled in
  the window. (wry: `with_navigation_handler`, `with_new_window_req_handler`.)
- Microphone permission requests from the page are allowed (WebView2 permission handler),
  in case voice works in a future WebView2; see 4.6.
- Dev tools: off in release builds, on with `--devtools`.
- Standard edit shortcuts (copy, paste, select all) work; browser reload (F5 / Ctrl+R)
  reloads the office, which is harmless.

Closing
- On close request, the launcher asks the server `GET /api/runs` (or an equivalent existing
  endpoint the builder confirms) whether any run is live. If one is, a native Yes/No box:
  "A project is still running. Closing AI Corp stops it. You can resume it next time from
  Runs. Close anyway?" No cancels the close.
- Then close: the launcher exits and the job object kills the process tree. SQLite (WAL) and
  the LangGraph checkpointer are crash-safe, and `aicorp resume` already continues a run from
  its checkpoint, so no graceful-shutdown endpoint is needed. (Builder's call; if testing
  shows a run cannot resume after this, add a `POST /api/shutdown` that the launcher calls
  with a 5 s timeout before exiting.)
- Resume from the office: see 4.5.7. (Without it, "close anyway" loses work.)

### 4.4 The installer (Inno Setup)

- Output: `dist\AI-Corp-Setup-<version>.exe`. Per-user (`PrivilegesRequired=lowest`),
  default dir `{localappdata}\Programs\AI Corp`.
- Shortcuts: Start menu "AI Corp" and "AI Corp projects" (folder); desktop shortcut as a
  ticked-by-default option. "Launch AI Corp" checkbox on the last page.
- `AppMutex=Local\AICorpDesktop`: upgrade and uninstall ask the user to close the app first.
- Upgrade: install over the old version; the install dir is replaced, the data dir is
  never touched.
- Uninstall: removes the install dir and shortcuts. A checkbox "Also delete my projects and
  history" (unticked by default) removes `%LOCALAPPDATA%\AI Corp` and the desktop app's
  Credential Manager entries (service `aicorp-desktop`, see 4.5.6) and nothing else.
- Shows the app version and a one-line note on first launch requirements (Claude CLI, below).

### 4.5 Changes inside AI Corp (Python and UI), all behind `AICORP_DESKTOP=1`

The dev server (`uv run aicorp serve`) keeps working exactly as today.

1. **External links and sign-in.** `connectChatGPT` in `ui/app.js` opens `about:blank` first
   and then sets the tab's location; in the app the new window goes to the browser, so it
   cannot be steered. In desktop mode: get the URL first, then `window.open(url)` (the
   launcher sends it to the browser). The existing 2 s polling of `/api/account` already
   notices when sign-in finishes; the `postMessage` from the callback page will simply not
   arrive, which is fine. Same pattern for the GitHub device-login link (it already opens a
   plain URL). The UI learns it is in the desktop app from `/api/health` (add
   `"desktop": true`).
2. **Open folder.** `POST /api/runs/{id}/open-folder` (desktop mode only, 404 otherwise)
   opens the run's workspace in Explorer (`os.startfile`). A button for it on the run's
   panel. The path is resolved by the server from the run id; the client never sends a path.
3. **Agents cannot change the bundled Python.** In desktop mode `shell_env` adds
   `PIP_REQUIRE_VIRTUALENV=1` after its allowlist filtering (set by `shell_env` itself, not
   inherited), so `pip install` into the app's interpreter fails with pip's
   own clear message, and the agents' system prompt (builder: find where tool guidance for
   the builder/fixer roles lives) gets one line: "To install packages, create a virtual
   environment in the project folder (`python -m venv .venv`) and use it." The tester's
   `run_tests` keeps using the app's Python, which has pytest. The runtime folder is not
   made read-only (that would break upgrades); the env var is the guard. (Builder's call: if `.venv` creation makes tests
   slow or flaky, report it rather than loosen the guard.)
4. **Claude CLI check on first launch.** Connect already shows whether `claude` is
   installed and signed in, with `INSTALL_URL` and `claude auth login`. In desktop mode, if
   no model is usable (no Claude plan, no ChatGPT), the lobby shows a short notice linking to
   Connect instead of letting the owner type a prompt that will fail. (Builder: reuse the
   existing "what is missing" field of `/api/account`.)
5. **Paths.** Nothing in AI Corp may assume it runs from the repo (for example reading
   `docs/` or `evals/` relative to the source tree at runtime). The builder greps for
   `Path(__file__)` uses that leave the package and makes them package data or optional.
   `evals/runner.py` calls `git rev-parse` on the source tree: that must fail soft.
6. **Separate secrets.** All secrets are stored today under one keyring service, `aicorp`
   (`credentials.py`, `github_account.py`), shared by every install. In desktop mode the
   service name is `aicorp-desktop`, so the app starts with no secrets (matching its empty
   data dir), and uninstalling it can never delete the dev setup's GitHub token or key.
   (Builder-check answer, my call.)
7. **Interrupted runs.** After the app is closed or killed mid-run, the run may still be
   recorded as live. On server start in desktop mode, any run that was live and has no
   process working on it is shown as **Interrupted** with a **Resume** button. The API has
   no resume endpoint today: add `POST /api/runs/{id}/resume` on the same code path as
   `aicorp resume`. The close-time "is a run live" check (4.3) uses the same notion of live.

### 4.6 What will not work in the app (accepted)

- **Push-to-talk voice.** WebView2 does not do Web Speech speech recognition. In desktop
  mode the mic button is hidden and meetings use typing, which already works. (Owner may
  want voice back later: options then are a cloud speech API or a local Whisper model; out
  of scope.)
- Anything that needs the office opened from another device (the server is loopback only).

### 4.7 Build pipeline (`packaging/` in the repo)

```
packaging/
  launcher/            Cargo project for AI Corp.exe (icon embedded with winres/embed-resource)
  installer.iss        Inno Setup script
  build.ps1            the one build command
  versions.json        pinned python-build-standalone + MinGit URLs and SHA-256 hashes
  README.md            how to build, how to test the installer
```

`build.ps1` (PowerShell 5.1 compatible):
1. Read the version from `pyproject.toml`.
2. Download python-build-standalone CPython 3.13 (`install_only` x86_64-pc-windows-msvc) and
   MinGit 64-bit into a cache folder; verify SHA-256 against `versions.json`; refuse on
   mismatch.
3. Unpack into `build\stage\runtime\python` and `build\stage\runtime\git`.
4. `uv export --frozen --no-dev --no-hashes` → requirements; `uv build --wheel` for aicorp;
   install both with the staged Python (`python -m pip install --no-deps -r …` then the
   wheel), so the dependency set is exactly `uv.lock`. Then install pytest (the tester needs
   it; it is a dev dependency today, so add it to a `desktop` extra or install it pinned
   from the lock). Remove `__pycache__`, `*.pyc`, and each package's `tests` folders where
   safe.
5. `cargo build --release` the launcher; copy `AI Corp.exe` and `app.ico` to the stage.
6. Smoke test the stage before packaging: run `stage\runtime\python\python.exe -m aicorp
   --help` and start the server with `--fake` on a free port and check `/api/health`,
   with PATH stripped to `C:\Windows\System32` so nothing from the build machine leaks in.
7. Run `iscc installer.iss` → `dist\AI-Corp-Setup-<version>.exe`.

The office UI files must be in the wheel (check the `uv_build` config includes
`src/aicorp/ui/**` and fonts; the dev server reads them from the source tree today).

### 4.8 Testing

- Rust unit tests: port picking, environment building (PATH order, AICORP_HOME, PYTHONNOUSERSITE),
  URL allow/deny for navigation.
- Python tests: `/api/health` reports `desktop`; open-folder endpoint 404s outside desktop
  mode and never accepts a client path; `shell_env` adds `PIP_REQUIRE_VIRTUALENV` only in
  desktop mode. UI test for the desktop sign-in path (tests/ui/ style).
- The existing full test suite still passes (run in the background, ~10 minutes).
- Manual acceptance on this PC (checklist in `packaging/README.md`):
  1. Install from the installer. Start menu and desktop shortcuts exist.
  2. Launch with PATH that has no Python, uv or git (a fresh user account, or a shortcut
     whose PATH is stripped), `--fake`: the todo demo runs to a passing tester verdict.
  3. Double-click again: the existing window comes to the front, no second server.
  4. Start a fake run, close the window, confirm: Task Manager shows no python.exe, git.exe
     or claude.exe from the app. Reopen: the run can be resumed.
  5. Kill `AI Corp.exe` in Task Manager mid-run: same, nothing orphaned.
  6. Real run with a Claude plan seat: demo project 1 (CLI to-do app) finishes; Open folder
     shows the project; the README and verified report are there.
  7. ChatGPT sign-in opens in the default browser and Connect updates.
  8. An agent's `pip install requests` into the app Python fails; one in a project `.venv`
     works.
  9. Upgrade: build with a bumped version, install over: projects and history still there.
  10. Uninstall without the box ticked: data dir remains. With it: gone.

## 5. Left to the builder

Crate versions; exact wry/tao APIs; log rotation details; the splash and error page look
(match the office's warm palette and font); how the launcher finds the running window for
the single-instance hand-off (FindWindow by class name, or a named event the first instance
waits on); exact Inno Setup wording; whether `ureq` or hand-rolled HTTP for the health
check; where the close-time "is a run live" check reads from. Each such call is logged in
`docs/decisions.md` as usual.

## 6. Open for later (not this version)

- Other people installing it: Claude plan seats are approved for the owner's personal use
  only, so other users need an API-key option in Connect (removed from the UI on 2026-12-03)
  or their own approved path. Also code signing and auto-update at that point.
- Voice in the app (cloud or local speech-to-text).
- Windows sandbox helper in Rust (job object with memory/CPU limits per agent command).
- The cloud version, and letting the desktop app connect to it.
