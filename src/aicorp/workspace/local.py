"""Where a run works on the owner's PC (docs/local-workspace.md).

Two ways to set a run's folder, besides the default hidden one under <home>/workspaces:

- "new":      the owner picks a PARENT folder; the run works in <parent>/<project-slug>/,
              a fresh folder created for it. The owner sees the files appear there.
- "existing": the owner gives a folder of their own code. The run never edits it: it
              works on a COPY (the folder's last commit, checked out under
              <home>/workspaces/<run_id>) and hands its work back as a branch
              `aicorp/<task>` in the owner's repo (hand_back). The owner's working tree,
              current branch and uncommitted changes are never touched. A folder that is
              not a git repo is first turned into one (git init + a snapshot commit), only
              when the owner confirmed it.

In both cases the run's own git dir stays at <home>/git/<run_id> (workspace/manager.py), so
agent code still cannot plant hooks or config that the host's git would run.

Two owner controls apply to both modes (chosen per project, defaults in Prefs):
- delete_policy "approval" (the default): deleting a committed file needs the owner's OK.
  Before every commit the workspace puts deleted files back and records a request
  (<home>/folders/<run_id>.deletes.jsonl); the owner approves (the file is deleted and
  committed) or keeps it (decide_deletes). "allow": agents delete freely.
- dry_run: nothing reaches the owner's folder until the owner applies it. A "new folder"
  project works in a staging folder under <home>/workspaces and apply() copies the
  committed work into <parent>/<project-slug>/; an "existing folder" project is not handed
  back at run end, only when the owner applies. planned() and file_diff() show what an
  apply would change.

The choice of each run is recorded in <home>/folders/<run_id>.json (FolderRecord), read by
WorkspaceManager in every process (API threads, workers, the CLI).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from aicorp.errors import AicorpError

FOLDERS_DIR = "folders"
PREFS_FILE = "workspace.json"
BRANCH_PREFIX = "aicorp/"

# Never read into agent context, never committed (the spec's ignore list).
SECRET_NAMES = re.compile(
    r"^(\.env(\..+)?|.*\.pem|.*\.key|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|\.npmrc|\.pypirc|"
    r"\.netrc|credentials(\.json)?|.*\.p12|.*\.pfx)$",
    re.IGNORECASE,
)
SECRET_ALLOWED = re.compile(r"^\.env\.(example|sample|template|dist)$", re.IGNORECASE)
# Folders too big or too internal to list or copy.
HEAVY_DIRS = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".git", ".tox",
                        ".mypy_cache", ".pytest_cache", ".ruff_cache", ".next", ".turbo"})
EXCLUDES = (
    ".env\n.env.*\n!.env.example\n!.env.sample\n!.env.template\n!.env.dist\n"
    "node_modules/\n*.pem\n*.key\nid_rsa*\nid_dsa*\nid_ecdsa*\nid_ed25519*\n"
    ".npmrc\n.pypirc\n.netrc\n*.p12\n*.pfx\n"
)

Mode = Literal["new", "existing"]
DeletePolicy = Literal["approval", "allow"]
# git's empty tree: the "before" of a project that was never applied.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class FolderError(AicorpError):
    """A folder the owner gave cannot be used (with the reason, for the owner)."""


def is_secret_name(name: str) -> bool:
    return bool(SECRET_NAMES.match(name)) and not SECRET_ALLOWED.match(name)


# ---------------------------------------------------------------- records and prefs


class FolderChoice(BaseModel):
    """What the owner chose when starting a run (API body, CLI flags, worker job args)."""

    mode: Mode
    path: str = Field(min_length=1, max_length=1000)
    # "existing" and not a git repo: the owner agreed to `git init` + a snapshot commit.
    init_git: bool = False
    # None = the owner's default (Prefs).
    delete_policy: DeletePolicy | None = None
    dry_run: bool | None = None


class FolderRecord(BaseModel):
    """The folder of one run, as set up (written once by setup_run)."""

    mode: Mode
    root: str  # where the agents work (absolute)
    source: str = ""  # existing mode: the owner's folder
    source_git_dir: str = ""  # existing mode: its git dir
    base: str = ""  # existing mode: the commit the copy started from
    base_branch: str = ""  # existing mode: the owner's branch at that time
    branch: str = ""  # existing mode: the branch the work comes back on
    handed_back: str = ""  # the sha last handed back ("" = not yet)
    delete_policy: DeletePolicy = "approval"
    dry_run: bool = False
    target: str = ""  # new mode + dry run: the owner's folder the work is applied to
    applied: str = ""  # new mode + dry run: the sha last applied ("" = not yet)


def _record_path(home: Path, run_id: str) -> Path:
    return Path(home) / FOLDERS_DIR / f"{run_id}.json"


def load_record(home: Path, run_id: str) -> FolderRecord | None:
    try:
        return FolderRecord.model_validate_json(_record_path(home, run_id).read_text("utf-8"))
    except (OSError, ValueError):
        return None


def save_record(home: Path, run_id: str, rec: FolderRecord) -> None:
    p = _record_path(home, run_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(rec.model_dump_json(indent=1), encoding="utf-8")
    os.replace(tmp, p)


class Prefs(BaseModel):
    default_parent: str = ""  # where "New folder" projects go unless the owner picks another
    delete_policy: DeletePolicy = "approval"  # for projects that work on the owner's PC
    dry_run_first: bool = False


def load_prefs(home: Path) -> Prefs:
    try:
        return Prefs.model_validate_json((Path(home) / PREFS_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return Prefs()


def save_prefs(home: Path, prefs: Prefs) -> None:
    Path(home).mkdir(parents=True, exist_ok=True)
    (Path(home) / PREFS_FILE).write_text(prefs.model_dump_json(indent=1), encoding="utf-8")


# ---------------------------------------------------------------- validating a folder


def _norm(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _under(p: Path, base: Path) -> bool:
    a, b = _norm(p), _norm(base)
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def _protected_roots() -> list[Path]:
    """System and credential folders: never a workspace, nor inside one of them."""
    home = Path.home()
    out = [home / d for d in (".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker",
                              ".password-store", ".config/gcloud", ".config/gh",
                              ".claude", ".codex", "AppData")]
    if os.name == "nt":
        for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData",
                    "ProgramW6432"):
            if v := os.environ.get(var):
                out.append(Path(v))
    else:
        out += [Path(p) for p in ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc",
                                  "/sbin", "/sys", "/usr", "/var", "/System", "/Library",
                                  "/private/etc", "/private/var")]
    return out


def resolve_folder(raw: str, *, aicorp_home: Path | None = None) -> Path:
    """The absolute folder for what the owner typed (~ and relative paths resolved), after
    the checks of the spec: it exists, is a folder, is writable, and is not a protected
    place (a drive root, the home folder itself, system or credential folders, AI Corp's
    own data folder). Raises FolderError with a reason meant for the owner."""
    text = (raw or "").strip().strip('"').strip("'")
    if not text or "\x00" in text:
        raise FolderError("give a folder path")
    p = Path(os.path.expandvars(os.path.expanduser(text)))
    if not p.is_absolute():
        p = Path.cwd() / p
    try:
        p = p.resolve()
    except OSError as exc:
        raise FolderError(f"cannot read {text!r}: {exc}") from None
    if not p.exists():
        raise FolderError(f"{p} does not exist")
    if not p.is_dir():
        raise FolderError(f"{p} is a file, not a folder")
    if p == Path(p.anchor) or p.parent == p:
        raise FolderError(f"{p} is a whole drive; pick a folder inside it")
    home = Path.home().resolve()
    if _norm(p) == _norm(home):
        raise FolderError("that is your whole home folder; pick a folder inside it")
    if _under(home, p):
        raise FolderError(f"{p} contains your home folder; pick a folder inside it")
    for prot in _protected_roots():
        if _under(p, prot):
            raise FolderError(f"{p} is a protected system or credentials folder")
    if aicorp_home is not None:
        ah = Path(aicorp_home).resolve()
        if _under(p, ah) or _under(ah, p):
            raise FolderError(f"{p} overlaps AI Corp's own data folder ({ah})")
    if not _writable(p):
        raise FolderError(f"{p} is not writable")
    return p


def _writable(p: Path) -> bool:
    try:
        fd, name = tempfile.mkstemp(prefix=".aicorp-check-", dir=p)
        os.close(fd)
        os.unlink(name)
        return True
    except OSError:
        return False


def slugify(goal: str, *, words: int = 6, limit: int = 40) -> str:
    parts = re.findall(r"[a-z0-9]+", (goal or "").lower())[:words]
    slug = "-".join(parts)[:limit].strip("-")
    return slug or "project"


def new_project_root(parent: Path, goal: str) -> Path:
    """<parent>/<slug>, with -2, -3 ... when that name is taken."""
    base = slugify(goal)
    for i in range(1, 1000):
        cand = parent / (base if i == 1 else f"{base}-{i}")
        if not cand.exists():
            return cand
    raise FolderError(f"too many projects named {base!r} in {parent}")


# ---------------------------------------------------------------- git on the owner's folder


def _hardened(*args: str, cwd: Path | None = None, git_dir: Path | None = None,
              timeout: float = 120.0) -> str:
    """git in the hardened environment of workspace/manager.py (no global/system config,
    hooks off, no fsmonitor, minimal env). Raises FolderError."""
    from aicorp.workspace.manager import _safe_dir, git_env

    hooks = (_safe_dir() / "hooks").as_posix()
    argv = ["git"]
    if git_dir is not None:
        argv += ["--git-dir", str(git_dir)]
    if cwd is not None and git_dir is None:
        argv += ["-C", str(cwd)]
    argv += ["-c", f"core.hooksPath={hooks}", "-c", "core.fsmonitor=false",
             "-c", "submodule.recurse=false", "-c", f"safe.directory={'*'}", *args]
    try:
        proc = subprocess.run(argv, capture_output=True, env=git_env(), check=False,
                              timeout=timeout, cwd=str(cwd) if cwd else None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FolderError(f"git {args[0]} could not run: {exc}") from None
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip() or out.strip()
        raise FolderError(f"git {args[0]} failed: {err[-300:]}")
    return out


def _excludes_file() -> Path:
    from aicorp.workspace.manager import _safe_dir

    p = _safe_dir() / "excludes"
    if not p.is_file():
        p.write_text(EXCLUDES, encoding="utf-8")
    return p


def git_info(folder: Path) -> dict[str, Any]:
    """{"repo": bool, "git_dir", "branch", "head", "uncommitted"} of the owner's folder.
    The repo must be rooted AT the folder (a subfolder of a bigger repo is not used)."""
    try:
        top = _hardened("rev-parse", "--show-toplevel", cwd=folder).strip()
    except FolderError:
        return {"repo": False}
    if not top or _norm(Path(top)) != _norm(folder):
        return {"repo": False, "inside": top}
    info: dict[str, Any] = {"repo": True}
    info["git_dir"] = _hardened("rev-parse", "--absolute-git-dir", cwd=folder).strip()
    try:
        info["branch"] = _hardened("symbolic-ref", "-q", "--short", "HEAD", cwd=folder).strip()
    except FolderError:
        info["branch"] = ""  # detached
    try:
        info["head"] = _hardened("rev-parse", "--verify", "-q", "HEAD^{commit}",
                                 cwd=folder).strip()
    except FolderError:
        info["head"] = ""  # no commits yet
    try:
        # The owner's own line-ending setting (system/global, not the repo's): without it
        # every CRLF file looks modified on Windows, where git usually has autocrlf=true.
        status = _hardened("-c", f"core.autocrlf={_owner_autocrlf()}", "status",
                           "--porcelain", "-z", "--untracked-files=normal", cwd=folder)
        info["uncommitted"] = len([r for r in status.split("\0") if r.strip()])
    except FolderError:
        info["uncommitted"] = None
    return info


def _owner_autocrlf() -> str:
    """core.autocrlf from the owner's system and global git config ("false" if unset).
    Read with no repository involved, so a repo's own config cannot change it."""
    try:
        proc = subprocess.run(["git", "config", "--get", "core.autocrlf"],
                              capture_output=True, text=True, timeout=10, check=False,
                              cwd=tempfile.gettempdir())
    except (OSError, subprocess.TimeoutExpired):
        return "false"
    value = proc.stdout.strip().lower()
    return value if value in ("true", "input", "false") else "false"


_STACK_MARKERS: tuple[tuple[str, str], ...] = (
    ("pyproject.toml", "Python"), ("requirements.txt", "Python"), ("setup.py", "Python"),
    ("package.json", "Node.js"), ("tsconfig.json", "TypeScript"), ("Cargo.toml", "Rust"),
    ("go.mod", "Go"), ("pom.xml", "Java (Maven)"), ("build.gradle", "Java/Kotlin (Gradle)"),
    ("build.gradle.kts", "Kotlin (Gradle)"), ("Gemfile", "Ruby"), ("composer.json", "PHP"),
    ("pubspec.yaml", "Dart/Flutter"), ("CMakeLists.txt", "C/C++ (CMake)"),
    ("Dockerfile", "Docker"), ("index.html", "Static web"),
)


def summarize(folder: Path, *, max_files: int = 50_000) -> dict[str, Any]:
    """What the owner confirms before an existing folder is used: file count, detected stack,
    git status."""
    count = 0
    capped = False
    exts: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in HEAVY_DIRS]
        for name in filenames:
            count += 1
            ext = os.path.splitext(name)[1].lower()
            if ext:
                exts[ext] = exts.get(ext, 0) + 1
        if count >= max_files:
            capped = True
            break
    stack: list[str] = []
    for marker, label in _STACK_MARKERS:
        if (folder / marker).exists() and label not in stack:
            stack.append(label)
    if any(e in exts for e in (".csproj", ".sln")):
        stack.append(".NET")
    return {"path": str(folder), "files": count, "files_capped": capped, "stack": stack,
            "top_extensions": sorted(exts, key=lambda e: -exts[e])[:6], "git": git_info(folder)}


# ---------------------------------------------------------------- setting up a run's folder


def check_choice(choice: FolderChoice, *, goal: str, aicorp_home: Path) -> dict[str, Any]:
    """Validate a choice WITHOUT changing anything. Returns what the UI shows: the resolved
    folder ("root" is where the agents will work) and, for an existing folder, its summary
    and whether it still needs the owner's OK to become a git repo. Raises FolderError."""
    folder = resolve_folder(choice.path, aicorp_home=aicorp_home)
    if choice.mode == "new":
        return {"mode": "new", "parent": str(folder),
                "root": str(new_project_root(folder, goal or "project"))}
    summary = summarize(folder)
    git = summary["git"]
    needs_init = not git.get("repo")
    if git.get("inside"):
        raise FolderError(f"{folder} is a subfolder of the git repo at {git['inside']}; "
                          "give the repo's top folder")
    return {"mode": "existing", "source": str(folder), "summary": summary,
            "needs_init": needs_init, "empty_repo": bool(git.get("repo")) and not git.get("head")}


def setup_run(services: Any, run_id: str, goal: str, choice: FolderChoice) -> FolderRecord:
    """Make the run's folder before its workspace is created (Company.start). Re-checks the
    folder (the API checked it too, but time has passed). Raises FolderError."""
    settings = services.settings
    home = Path(settings.home)
    folder = resolve_folder(choice.path, aicorp_home=home)
    prefs = load_prefs(home)
    policy: DeletePolicy = choice.delete_policy or prefs.delete_policy
    dry = prefs.dry_run_first if choice.dry_run is None else bool(choice.dry_run)
    if choice.mode == "new":
        root = new_project_root(folder, goal)
        if dry:  # stage in AI Corp's folder; the owner's folder is made on the first apply
            rec = FolderRecord(mode="new", root=str(Path(settings.workspaces_dir) / run_id),
                               target=str(root), delete_policy=policy, dry_run=True)
        else:
            root.mkdir(parents=False, exist_ok=False)
            rec = FolderRecord(mode="new", root=str(root), delete_policy=policy)
        save_record(home, run_id, rec)
        return rec
    git = git_info(folder)
    if git.get("inside"):
        raise FolderError(f"{folder} is a subfolder of the git repo at {git['inside']}")
    if not git.get("repo"):
        if not choice.init_git:
            raise FolderError(f"{folder} is not a git repo; confirm that AI Corp may run "
                              "`git init` there and commit a snapshot first")
        _init_snapshot(folder)
        git = git_info(folder)
    elif not git.get("head"):
        if not choice.init_git:
            raise FolderError(f"the repo at {folder} has no commits yet; confirm a snapshot "
                              "commit first")
        _snapshot(folder)
        git = git_info(folder)
    root = Path(settings.workspaces_dir) / run_id
    branch = f"{BRANCH_PREFIX}{slugify(goal, words=5, limit=30)}-{run_id[-6:].lower()}"
    rec = FolderRecord(mode="existing", root=str(root), source=str(folder),
                       source_git_dir=str(git["git_dir"]), base=str(git["head"]),
                       base_branch=str(git.get("branch") or ""), branch=branch,
                       delete_policy=policy, dry_run=dry)
    save_record(home, run_id, rec)
    return rec


def _init_snapshot(folder: Path) -> None:
    _hardened("init", "-q", cwd=folder)
    _snapshot(folder)


def _snapshot(folder: Path) -> None:
    """Commit everything in the owner's folder (minus secrets and heavy folders) as the
    starting point, with AI Corp's identity."""
    excl = _excludes_file().as_posix()
    _hardened("-c", f"core.excludesFile={excl}", "add", "-A", cwd=folder, timeout=600)
    _hardened("-c", "user.name=AI Corp", "-c", "user.email=aicorp@aicorp.local",
              "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty",
              "-m", "Snapshot before AI Corp started", cwd=folder)


def fill_copy(rec: FolderRecord, root: Path, git_dir: Path) -> None:
    """Existing mode: put the owner's last commit into the run's (empty) workspace. The
    run's git dir fetches it from the owner's repo, then checks it out on `main`."""
    from aicorp.workspace.manager import _git

    _hardened("fetch", "-q", "--no-tags", rec.source_git_dir,
              f"+{rec.base}:refs/aicorp/base", git_dir=git_dir, timeout=600)
    _git(root, git_dir, "update-ref", "refs/heads/main", rec.base)
    _git(root, git_dir, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(root, git_dir, "reset", "-q", "--hard", rec.base)


def hand_back(services: Any, run_id: str, *, reason: str = "",
              auto: bool = False) -> dict[str, Any]:
    """Existing mode: put the run's current work into the owner's repo as the branch
    rec.branch (a plain fetch into the owner's repo: their files, index and checked-out
    branch are not touched). Emits workspace.handed_back. Returns {"branch", "sha", ...};
    {"skipped": why} when there is nothing to hand back. auto (the run's end): a dry run
    waits for the owner instead."""
    from aicorp.models.events import EventType

    settings = services.settings
    rec = load_record(Path(settings.home), run_id)
    if rec is None or rec.mode != "existing":
        return {"skipped": "this project does not work on one of your folders"}
    if auto and rec.dry_run:
        return {"skipped": "dry run: waiting for you to apply"}
    ws = services.workspaces.get(run_id)
    sha = ws.head_sha()
    if not sha:
        return {"skipped": "nothing committed yet"}
    if sha == rec.base:
        return {"skipped": "no changes yet"}
    if sha == rec.handed_back:
        return {"branch": rec.branch, "sha": sha, "unchanged": True}
    _hardened("fetch", "-q", "--no-tags", str(ws.git_dir), f"+{sha}:refs/heads/{rec.branch}",
              git_dir=Path(rec.source_git_dir), timeout=600)
    rec.handed_back = sha
    save_record(Path(settings.home), run_id, rec)
    payload = {"branch": rec.branch, "sha": sha, "source": rec.source,
               "base": rec.base, "reason": reason}
    services.store.events.emit(run_id, EventType.WORKSPACE_HANDED_BACK, "system",
                               payload=payload)
    return payload


# ---------------------------------------------------------------- file activity


def record_changes(services: Any, run_id: str, sha: str | None, author: str) -> None:
    """After a workspace commit: emit workspace.changed listing what that commit created,
    edited and deleted, and who made it (the commit's author: an agent's name, "tester",
    or the system). Whoever did it, write_file or a shell command, shows. Never raises."""
    if not sha:
        return
    try:
        from aicorp.models.events import EventType
        from aicorp.workspace.manager import _git

        ws = services.workspaces.get(run_id)
        out = _git(ws.root, ws.git_dir, "diff-tree", "--root", "--no-commit-id", "-r",
                   "--name-status", "-z", "--no-renames", sha)
        items = [x for x in out.split("\0") if x]
        changes: list[dict[str, str]] = []
        for i in range(0, len(items) - 1, 2):
            code, path = items[i], items[i + 1]
            action = {"A": "created", "M": "edited", "D": "deleted"}.get(code[:1], "edited")
            changes.append({"action": action, "path": path})
        if not changes:
            return
        actor = "system"
        for agent in services.store.list_agents(run_id):
            if agent.name == author:
                actor = agent.id
                break
        services.store.events.emit(run_id, EventType.WORKSPACE_CHANGED, actor, payload={
            "sha": sha, "changes": changes[:200], "total": len(changes),
            "root": str(ws.root), "by": author})
    except Exception:  # noqa: BLE001 - activity is a view; it never breaks a turn
        import logging

        logging.getLogger(__name__).warning("workspace.changed failed for run %s", run_id,
                                            exc_info=True)


def tree(root: Path, *, max_entries: int = 3000) -> dict[str, Any]:
    """The files of a run's folder for the UI (heavy folders summarized, not listed)."""
    files: list[dict[str, Any]] = []
    skipped: list[str] = []
    truncated = False
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        keep = []
        for d in sorted(dirnames):
            if d in HEAVY_DIRS:
                rel = (Path(dirpath) / d).relative_to(root).as_posix()
                if d != ".git":
                    skipped.append(rel)
            else:
                keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                size = p.stat().st_size
            except OSError:
                continue
            files.append({"path": p.relative_to(root).as_posix(), "size": size,
                          "hidden": is_secret_name(name)})
            if len(files) >= max_entries:
                truncated = True
                break
        if truncated:
            break
    return {"files": files, "skipped": skipped, "truncated": truncated}


# ---------------------------------------------------------------- opening things on the PC


def open_folder(path: Path, app: str = "files") -> str:
    """Open `path` in the file manager or in VS Code on this computer. Returns what ran."""
    path = Path(path)
    if not path.is_dir():
        raise FolderError(f"{path} does not exist any more")
    if app == "vscode":
        code = shutil.which("code") or shutil.which("code.cmd")
        if not code:
            raise FolderError("VS Code's `code` command is not on PATH")
        subprocess.Popen([code, str(path)], stdin=subprocess.DEVNULL,  # noqa: S603
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "VS Code"
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])  # noqa: S603, S607
    else:
        subprocess.Popen(["xdg-open", str(path)])  # noqa: S603, S607
    return "file manager"


_PICKER = r"""
import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)
start = sys.argv[1] if len(sys.argv) > 1 else ""
path = filedialog.askdirectory(parent=root, initialdir=start or None, mustexist=True,
                               title=sys.argv[2] if len(sys.argv) > 2 else "Select folder")
root.destroy()
sys.stdout.write(path or "")
"""


def pick_folder(start: str = "", title: str = "Select folder", timeout: float = 600) -> str:
    """The native "Select folder" dialog on this computer (in a child process, so Tk never
    runs in a server thread). "" when cancelled. Raises FolderError when there is none."""
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _PICKER, start, title],  # noqa: S603
                              capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return ""
    except OSError as exc:
        raise FolderError(f"no folder dialog: {exc}") from None
    if proc.returncode != 0:
        raise FolderError("no folder dialog on this computer; paste the path instead")
    return proc.stdout.strip()


def iter_records(home: Path) -> Iterable[tuple[str, FolderRecord]]:
    d = Path(home) / FOLDERS_DIR
    if not d.is_dir():
        return
    for f in sorted(d.glob("*.json")):
        rec = load_record(home, f.stem)
        if rec is not None:
            yield f.stem, rec


# ---------------------------------------------------------------- deletes need the owner's OK


def _deletes_path(home: Path, run_id: str) -> Path:
    return Path(home) / FOLDERS_DIR / f"{run_id}.deletes.jsonl"


def _log_deletes(home: Path, run_id: str, op: str, paths: Iterable[str], by: str) -> None:
    """Append one line per path (append-only, so API threads and workers never lose one)."""
    import json
    import time

    p = _deletes_path(home, run_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lines = "".join(json.dumps({"op": op, "path": path, "by": by, "ts": ts}) + "\n"
                    for path in paths)
    with open(p, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(lines)


def pending_deletes(home: Path, run_id: str) -> list[dict[str, str]]:
    """The deletes waiting for the owner: [{path, by, ts}], oldest first."""
    import json

    pending: dict[str, dict[str, str]] = {}
    try:
        text = _deletes_path(home, run_id).read_text("utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        path = str(row.get("path") or "")
        if row.get("op") == "held" and path not in pending:
            pending[path] = {"path": path, "by": str(row.get("by") or ""),
                             "ts": str(row.get("ts") or "")}
        elif row.get("op") in ("approved", "kept"):
            pending.pop(path, None)
    return list(pending.values())


def record_held(services: Any, run_id: str, paths: list[str], author: str) -> None:
    """The workspace put back files an agent deleted: ask the owner (log + event). A path
    that is already waiting is not asked again. Never raises."""
    try:
        from aicorp.models.events import EventType

        home = Path(services.settings.home)
        waiting = {d["path"] for d in pending_deletes(home, run_id)}
        new = [p for p in paths if p not in waiting]
        if not new:
            return
        _log_deletes(home, run_id, "held", new, author)
        actor = _actor(services, run_id, author)
        services.store.events.emit(run_id, EventType.WORKSPACE_DELETE_HELD, actor, payload={
            "paths": new[:200], "total": len(new), "by": author})
    except Exception:  # noqa: BLE001 - asking is a view; it never breaks a commit
        import logging

        logging.getLogger(__name__).warning("delete request failed for run %s", run_id,
                                            exc_info=True)


def decide_deletes(services: Any, run_id: str, paths: list[str] | None, *,
                   approve: bool) -> dict[str, Any]:
    """The owner's answer to waiting deletes (paths None = all of them). approve: the files
    are deleted and the deletion committed (author "owner"); else they stay. Emits
    workspace.delete_decided. Returns {"decision", "paths"}."""
    from aicorp.models.events import EventType

    home = Path(services.settings.home)
    waiting = [d["path"] for d in pending_deletes(home, run_id)]
    chosen = waiting if paths is None else [p for p in waiting if p in set(paths)]
    if not chosen:
        raise FolderError("no such delete is waiting for you")
    sha = None
    if approve:
        sha = services.workspaces.get(run_id).remove_paths(
            chosen, message=f"owner approved deleting {len(chosen)} file(s)", author="owner")
    _log_deletes(home, run_id, "approved" if approve else "kept", chosen, "owner")
    decision = "approved" if approve else "kept"
    services.store.events.emit(run_id, EventType.WORKSPACE_DELETE_DECIDED, "owner", payload={
        "decision": decision, "paths": chosen[:200], "total": len(chosen), "sha": sha or ""})
    return {"decision": decision, "paths": chosen, "sha": sha or ""}


def _actor(services: Any, run_id: str, author: str) -> str:
    for agent in services.store.list_agents(run_id):
        if agent.name == author:
            return str(agent.id)
    return "system"


# ---------------------------------------------------------------- planned changes and apply


def _diff_base(rec: FolderRecord) -> str | None:
    """What an apply compares against: the last applied / handed-back state."""
    if rec.mode == "existing":
        return rec.handed_back or rec.base
    if rec.dry_run:
        return rec.applied or EMPTY_TREE
    return None


def _raw_diff(ws: Any, base: str, head: str) -> list[dict[str, str]]:
    """[{action, path, mode, blob}] between two tree-ishes of the run's repo."""
    from aicorp.workspace.manager import _git

    out = _git(ws.root, ws.git_dir, "diff-tree", "-r", "-z", "--no-renames", base, head)
    items = out.split("\0")
    res: list[dict[str, str]] = []
    i = 0
    while i < len(items) - 1:
        meta, path = items[i], items[i + 1]
        i += 2
        if not meta.startswith(":"):
            continue
        _old_mode, new_mode, _old_blob, new_blob, status = meta[1:].split()[:5]
        action = {"A": "created", "D": "deleted"}.get(status[:1], "edited")
        res.append({"action": action, "path": path, "mode": new_mode, "blob": new_blob})
    return res


def planned(services: Any, run_id: str) -> dict[str, Any]:
    """What applying now would change in the owner's folder (dry runs) or on the hand-back
    branch (existing folders): {"applies", "dest", "changes": [{action, path}], ...}."""
    rec = load_record(Path(services.settings.home), run_id)
    if rec is None or _diff_base(rec) is None:
        return {"applies": False, "changes": [], "total": 0}
    dest = rec.source if rec.mode == "existing" else rec.target
    base = _diff_base(rec) or EMPTY_TREE
    head = services.workspaces.get(run_id).head_sha()
    changes = [] if not head else _raw_diff(services.workspaces.get(run_id), base, head)
    return {"applies": True, "mode": rec.mode, "dry_run": rec.dry_run, "dest": dest,
            "branch": rec.branch, "head": head or "", "base": base,
            "changes": [{"action": c["action"], "path": c["path"]} for c in changes[:500]],
            "total": len(changes)}


def file_diff(services: Any, run_id: str, path: str, *, cap: int = 60_000) -> str:
    """The unified diff of one file between the last applied state and the run's HEAD."""
    from aicorp.workspace.manager import _git

    rec = load_record(Path(services.settings.home), run_id)
    base = _diff_base(rec) if rec is not None else None
    if base is None:
        raise FolderError("this project has nothing to apply")
    ws = services.workspaces.get(run_id)
    head = ws.head_sha()
    if not head:
        return ""
    text = _git(ws.root, ws.git_dir, "--literal-pathspecs", "diff", "--no-color",
                "--no-ext-diff", "--no-textconv", base, head, "--", path)
    return text if len(text) <= cap else text[:cap] + "\n… (diff cut short)\n"


def apply(services: Any, run_id: str) -> dict[str, Any]:
    """The owner's OK to write: an existing folder is handed back as its branch; a "new
    folder" dry run copies the committed work into the owner's folder (made on the first
    apply). Emits workspace.applied (new folder) or workspace.handed_back."""
    home = Path(services.settings.home)
    rec = load_record(home, run_id)
    if rec is None:
        return {"skipped": "this project does not work on one of your folders"}
    if rec.mode == "existing":
        return hand_back(services, run_id, reason="owner applied")
    if not rec.dry_run:
        return {"skipped": "the team already writes straight into your folder"}
    return _apply_new(services, run_id, rec)


def _apply_new(services: Any, run_id: str, rec: FolderRecord) -> dict[str, Any]:
    from aicorp.models.events import EventType

    home = Path(services.settings.home)
    ws = services.workspaces.get(run_id)
    head = ws.head_sha()
    if not head:
        return {"skipped": "nothing committed yet"}
    if head == rec.applied:
        return {"target": rec.target, "sha": head, "unchanged": True}
    target = Path(rec.target)
    if not rec.applied:  # first apply: re-check the parent and make the folder
        parent = resolve_folder(str(target.parent), aicorp_home=home)
        if target.exists():
            target = new_project_root(parent, target.name)
        target.mkdir(parents=False, exist_ok=False)
        rec.target = str(target)
    elif not target.is_dir():
        raise FolderError(f"{target} does not exist any more")
    real = target.resolve()
    changes = _raw_diff(ws, rec.applied or EMPTY_TREE, head)
    written: list[dict[str, str]] = []
    for c in changes:
        dest = (target / c["path"])
        if ".." in Path(c["path"]).parts or not _under(dest.parent.resolve(), real):
            continue  # never outside the owner's folder
        if c["action"] == "deleted":
            if dest.is_file() and not dest.is_symlink():
                dest.unlink()
                written.append({"action": "deleted", "path": c["path"]})
            continue
        if c["mode"] not in ("100644", "100755"):
            continue  # symlinks and submodules are not copied
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink():
            dest.unlink()
        dest.write_bytes(_blob(ws, c["blob"]))
        if c["mode"] == "100755" and os.name != "nt":
            dest.chmod(dest.stat().st_mode | 0o111)
        written.append({"action": c["action"], "path": c["path"]})
    rec.applied = head
    save_record(home, run_id, rec)
    payload = {"target": rec.target, "sha": head, "changes": written[:200],
               "total": len(written)}
    services.store.events.emit(run_id, EventType.WORKSPACE_APPLIED, "owner", payload=payload)
    return payload


def _blob(ws: Any, sha: str) -> bytes:
    from aicorp.workspace.manager import git_argv, git_env

    proc = subprocess.run(git_argv(ws.root, ws.git_dir, "cat-file", "blob", sha),
                          cwd=ws.root, capture_output=True, env=git_env(), check=False)
    if proc.returncode != 0:
        raise FolderError(f"could not read {sha[:10]} from the run's repo")
    return proc.stdout
