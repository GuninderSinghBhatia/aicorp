# AI Corp desktop app: building and testing the installer

`AI-Corp-Setup-<version>.exe` installs AI Corp for the current Windows user (no admin
rights) with its own Python and git, so the PC needs neither. `AI Corp.exe` opens the office
in its own window, starts the server it needs on `127.0.0.1:8770` (or a free port if that
one is taken), and stops everything it started when it closes. Design:
`docs/superpowers/specs/2026-12-04-desktop-app-design.md`.

| Where | What |
|---|---|
| `%LOCALAPPDATA%\Programs\AI Corp` | The app: `AI Corp.exe`, `runtime\python` (CPython + locked deps + aicorp), `runtime\git` (MinGit). Replaced on upgrade. |
| `%LOCALAPPDATA%\AI Corp` | Your data (`AICORP_HOME`): projects in `workspaces\`, history, `logs\server.log`, `window.json`, `webview\`. Kept on upgrade and on uninstall unless you tick "Also delete my projects and history". |
| Credential Manager, service `aicorp-desktop` | The app's secrets (GitHub token and so on), separate from a dev setup's `aicorp`. |

## Build

Prerequisites on the build PC: [Rust](https://rustup.rs) (stable, MSVC), [uv](https://docs.astral.sh/uv/),
and Inno Setup 6 (`winget install --id JRSoftware.InnoSetup -e`). Internet for the first build
(downloads are cached in `packaging\cache`).

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1              # -> packaging\dist\AI-Corp-Setup-<version>.exe
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -Version 0.1.1   # override pyproject's version (upgrade tests)
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -SkipInstaller   # stage + smoke test only
```

The build downloads the pinned CPython and MinGit, refuses them if their SHA-256 does not
match `versions.json`, installs exactly `uv.lock`'s dependencies (plus the `desktop` extra,
which is pytest for the tester) and the aicorp wheel, builds the launcher, then smoke tests
the stage with `PATH` cut down to `System32` (`python -m aicorp --help`, bundled `git --version`,
a `--fake` server answering `/api/health` and serving the office page) before packing it.

**Bumping the pinned versions:** pick the release, then put its URL, file name and SHA-256 in
`versions.json`. GitHub shows each asset's digest, for example
`gh api repos/astral-sh/python-build-standalone/releases/latest --jq '.assets[] | select(.name|test("3[.]13.*x86_64-pc-windows-msvc-install_only[.]tar[.]gz$")) | .name, .digest'`
(MinGit: `repos/git-for-windows/git/releases/latest`, asset `MinGit-<v>-64-bit.zip`). A
wrong hash fails the build and deletes the cached file.

Launcher only: `cargo test --manifest-path packaging/launcher/Cargo.toml`. To try a
launcher against the dev tree without installing, set `AICORP_LAUNCHER_PYTHON` to the dev
`.venv\Scripts\python.exe` (and `LOCALAPPDATA` to a scratch folder to keep test data apart),
then run `packaging\launcher\target\release\ai-corp.exe --fake`. `--devtools` turns on the
WebView's developer tools.

The app icon is drawn by `launcher\icon\make_icon.py` (`uv run python packaging/launcher/icon/make_icon.py`).

## Acceptance checklist (spec 4.8)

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

## Last acceptance run

2026-12-04, on the owner's Windows 11 PC (profile path with a space), installers 0.1.0 and 0.1.1.
Driven from a script (silent installs, window messages for the dialogs); nothing visual was
looked at by the tester, so the window's look is still for a person to check.

| # | Result | Note |
|---|---|---|
| 1 | pass | Silent install; `AI Corp.lnk` and `AI Corp projects.lnk` in the Start menu, `AI Corp.lnk` on the desktop, 388 MB installed. |
| 2 | pass | Launched with `PATH=C:\Windows\System32;C:\Windows`, `--fake`: server healthy in 2 s from the bundled Python; the todo demo finished with the tester's verdict passed (9 tests). |
| 3 | pass (process side) | Second launch exited with code 0; one launcher, one server. Whether the window came to the front was not seen. |
| 4 | pass | Close during a busy run showed the prompt with the exact text; Yes closed the app; no python/git/claude left. That run had reached a meeting seat, so it reopened as waiting (not Interrupted) and finished. |
| 5 | pass | Hard kill mid-build: nothing orphaned. Reopened: `interrupted=true`; Resume accepted, a second Resume got 409; the run finished with a passing verdict. |
| 6 | pass (0.1.4) | Real runs on the owner's Claude plan seats, $0.00 in the ledger: the todo CLI demo and a static habit tracker both finished with the tester's verdict PASSED (17 tests, rerun by hand). A third run (Pomodoro) ended `runtime_error:ClaudePlanUsageLimit` when the plan's 5-hour limit ran out; the run failed cleanly with a report. The run found three bugs, fixed in 2d09b71, 6e49054 and db8dfa6. |
| 7 | not run | Needs a person to press Connect ChatGPT and see the browser open. The URL-first code path and the launcher's hand-off to the browser are covered by unit tests only. |
| 8 | pass | Through the agents' `shell_env` with the bundled Python: `pip install requests` exits 3 ("Could not find an activated virtualenv (required)"); in a project `.venv` it installs and imports. |
| 9 | pass | 0.1.1 installed over 0.1.0 (app closed first): VERSION and Apps list show 0.1.1; 4 runs and 4 workspaces still there. |
| 10 | pass | Silent and interactive uninstall without the box: install dir and shortcuts gone, data dir kept. Interactive with the box ticked: data dir gone, test credentials `aicorp-desktop` and `tester@aicorp-desktop` deleted, a decoy `decoy@aicorp` (dev format) kept. |

Found and fixed during this run: the server could not start at all (`python -m aicorp` had no
`__main__`); closing the window stopped the server but left the window open (the event loop
reset `Exit` to `Wait`); the uninstaller asked "keep or delete" before Inno's own "Are you
sure?", so it now asks after it, once.
