"""Per-run workspace. Part C 2.11. Interface FROZEN (Phase 0); S4 implements the bodies.

workspaces/<run_id>/ is the git work tree shared by all agents of the run; commands run in
the run's Sandbox (workspace/sandbox.py).

Host git safety (V3 fix): agent code (the container, run_shell) can write anything under
the workspace, and the HOST runs git there after every turn. So:
- the git dir lives OUTSIDE the workspace, at <home>/git/<run_id> (never mounted into a
  container); every call is `git --git-dir <that> --work-tree <workspace>`, so a .git
  planted in the workspace is ignored (and never added: git skips `.git` entries);
- every call overrides code-running config on the command line: core.hooksPath (an empty
  directory), core.fsmonitor=false, submodule.recurse=false;
- system and global config are off (GIT_CONFIG_NOSYSTEM, GIT_CONFIG_GLOBAL = an empty
  file, GIT_ATTR_NOSYSTEM, HOME = a private empty dir), so filter / diff drivers named
  by a planted .gitattributes have no command to run;
- the environment is minimal (PATH and OS essentials only): no API keys or tokens.
A workspace created before this fix (.git inside it) is migrated on create()/get(): the
repo moves to <home>/git/<run_id> and its config and hooks are rebuilt from scratch.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import zipfile
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath

from pydantic import BaseModel, Field

from aicorp.config import Settings
from aicorp.errors import NotFound, ToolDenied
from aicorp.workspace.local import fill_copy, load_record

# Directories never listed (git internals and tool caches).
_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
# Never committed: what Python and the test/lint tools leave behind when agents run them.
# Written to <git_dir>/info/exclude (outside the folder, so agent code cannot edit it).
_EXCLUDE_MARKER = "# aicorp: caches are never committed"
_EXCLUDES = ("__pycache__/", "*.py[cod]", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Parallel agent turns share one git repo per run: commits are serialized per workspace
# root (git's index.lock is not something to race on). Guarded by _COMMIT_LOCKS_GUARD.
_COMMIT_LOCKS: dict[str, threading.Lock] = {}
_COMMIT_LOCKS_GUARD = threading.Lock()
_INDEX_LOCK_RETRY_DELAY_S = 0.5

# The only host variables a git subprocess sees (OS essentials; never keys or tokens).
_GIT_ENV_KEYS = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT",
                 "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")
_SAFE_DIR: Path | None = None
_SAFE_DIR_GUARD = threading.Lock()


def _commit_lock(root: Path) -> threading.Lock:
    key = os.path.normcase(str(root.resolve()))
    with _COMMIT_LOCKS_GUARD:
        lock = _COMMIT_LOCKS.get(key)
        if lock is None:
            lock = _COMMIT_LOCKS[key] = threading.Lock()
        return lock


def _safe_dir() -> Path:
    """A private per-process directory (outside every workspace) holding an empty hooks
    dir and an empty global config; it is also git's HOME."""
    global _SAFE_DIR
    with _SAFE_DIR_GUARD:
        if _SAFE_DIR is None or not (_SAFE_DIR / "hooks").is_dir():
            d = Path(tempfile.mkdtemp(prefix="aicorp-git-"))
            (d / "hooks").mkdir()
            (d / "empty.gitconfig").write_text("", encoding="utf-8")
            _SAFE_DIR = d
        return _SAFE_DIR


def git_env() -> dict[str, str]:
    """The environment of every host git call: OS essentials only, no system/global
    config, no prompts."""
    safe = _safe_dir()
    env = {k: v for k in _GIT_ENV_KEYS if (v := os.environ.get(k)) is not None}
    env.update({
        "HOME": str(safe),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(safe / "empty.gitconfig"),
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def git_argv(root: Path, git_dir: Path, *args: str) -> list[str]:
    """`git --git-dir <git_dir> --work-tree <root>` with code-running config disabled."""
    hooks = (_safe_dir() / "hooks").as_posix()
    return ["git", "--git-dir", str(git_dir), "--work-tree", str(root),
            "-c", f"core.hooksPath={hooks}",
            "-c", "core.fsmonitor=false",
            "-c", "submodule.recurse=false",
            *args]


def _git(root: Path, git_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        git_argv(root, git_dir, *args), cwd=root, capture_output=True, text=True,
        env=git_env(), check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[-500:]
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {detail}")
    return proc.stdout


class Workspace:
    def __init__(self, run_id: str, root: Path, git_dir: Path | None = None) -> None:
        self.run_id = run_id
        self.root = root
        # WorkspaceManager always passes the external git dir; None (direct construction,
        # e.g. a scratch workspace that never commits) means the in-tree .git.
        self.git_dir = git_dir if git_dir is not None else root / ".git"
        # Set by WorkspaceManager: called with (run_id, sha, author) after each new commit,
        # outside the commit lock (file activity, docs/local-workspace.md). Never raises.
        self.on_commit: Callable[[str, str, str], None] | None = None
        # Deletes need the owner's OK (docs/local-workspace.md): before each commit, files
        # deleted since the last commit are put back and on_delete_held(run_id, paths,
        # author) records the request. Set by WorkspaceManager from the run's folder record.
        self.gate_deletes = False
        self.on_delete_held: Callable[[str, list[str], str], None] | None = None

    def _hold_unlocked(self) -> list[str]:
        """Put back committed files that are missing from the work tree (caller holds the
        commit lock). Returns the paths put back."""
        if not self.gate_deletes:
            return []
        try:
            gone = [p for p in _git(self.root, self.git_dir, "ls-files", "--deleted",
                                    "-z").split("\0") if p]
        except RuntimeError:
            return []
        held: list[str] = []
        for i in range(0, len(gone), 50):
            chunk = gone[i:i + 50]
            try:
                _git(self.root, self.git_dir, "--literal-pathspecs", "checkout", "--", *chunk)
                held.extend(chunk)
            except RuntimeError:  # e.g. a folder now stands where the file was
                for path in chunk:
                    try:
                        _git(self.root, self.git_dir, "--literal-pathspecs", "checkout", "--",
                             path)
                        held.append(path)
                    except RuntimeError:
                        pass
        return held

    def _ask(self, held: list[str], author: str) -> None:
        if held and self.on_delete_held is not None:
            try:
                self.on_delete_held(self.run_id, held, author)
            except Exception:  # noqa: BLE001 - asking never breaks a commit
                pass

    def hold_deletes(self, author: str) -> list[str]:
        """Put back files deleted since the last commit and ask the owner (no-op unless
        deletes are gated). Returns the paths put back, for the agent's tool output."""
        if not self.gate_deletes:
            return []
        with _commit_lock(self.root):
            held = self._hold_unlocked()
        self._ask(held, author)
        return held

    def remove_paths(self, paths: list[str], *, message: str, author: str) -> str | None:
        """Delete these files and commit only that (the owner approved it). Returns the
        commit or None when none of them was committed."""
        with _commit_lock(self.root):
            for rel in paths:
                target = self.resolve(rel)
                if target.is_file() or target.is_symlink():
                    target.unlink()
            for i in range(0, len(paths), 50):
                _git(self.root, self.git_dir, "--literal-pathspecs", "rm", "-q", "--cached",
                     "--ignore-unmatch", "--", *paths[i:i + 50])
            sha = None
            if _git(self.root, self.git_dir, "diff", "--cached", "--name-only").strip():
                slug = re.sub(r"[^A-Za-z0-9_.-]", "-", author) or "owner"
                _git(self.root, self.git_dir, "-c", f"user.name={author}",
                     "-c", f"user.email={slug}@aicorp.local", "-c", "commit.gpgsign=false",
                     "commit", "-q", "-m", message)
                sha = _git(self.root, self.git_dir, "rev-parse", "HEAD").strip()
        return self._notify(sha, author)

    def _notify(self, sha: str | None, author: str) -> str | None:
        if sha and self.on_commit is not None:
            try:
                self.on_commit(self.run_id, sha, author)
            except Exception:  # noqa: BLE001 - activity is a view; it never breaks a commit
                pass
        return sha

    def resolve(self, rel_path: str) -> Path:
        """Absolute path inside root. Raises aicorp.errors.ToolDenied on traversal
        (.., absolute paths, drive letters, symlinks escaping root) or on paths inside .git."""
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise ToolDenied("path must be a non-empty workspace-relative path")
        if "\x00" in rel_path or ":" in rel_path:
            raise ToolDenied(f"path not allowed: {rel_path!r} (no drive letters or ':')")
        norm = rel_path.replace("\\", "/")
        if norm.startswith("/") or PurePosixPath(norm).is_absolute():
            raise ToolDenied(f"path not allowed: {rel_path!r} (absolute path)")
        win = PureWindowsPath(rel_path)
        if win.drive or win.root:
            raise ToolDenied(f"path not allowed: {rel_path!r} (absolute path)")
        parts = [p for p in norm.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ToolDenied(f"path not allowed: {rel_path!r} (no '..')")
        if any(p.lower() == ".git" for p in parts):
            raise ToolDenied(f"path not allowed: {rel_path!r} (inside .git)")
        root_real = self.root.resolve()
        target = root_real.joinpath(*parts).resolve()
        if not target.is_relative_to(root_real):
            raise ToolDenied(f"path not allowed: {rel_path!r} (escapes the workspace)")
        rel = target.relative_to(root_real)
        if rel.parts and rel.parts[0].lower() == ".git":
            raise ToolDenied(f"path not allowed: {rel_path!r} (inside .git)")
        return target

    def relpath(self, rel_path: str) -> str:
        """Normalised workspace-relative POSIX path of rel_path (validated by resolve)."""
        return self.resolve(rel_path).relative_to(self.root.resolve()).as_posix()

    def read_text(self, rel_path: str, *, max_chars: int = 20_000) -> str:
        path = self.resolve(rel_path)
        if not path.is_file():
            raise FileNotFoundError(f"no such file in workspace: {rel_path}")
        content = path.read_text(encoding="utf-8", errors="replace")
        if len(content) > max_chars:
            return content[:max_chars] + f"\n[... truncated, {len(content)} chars total]"
        return content

    def write_text(self, rel_path: str, content: str) -> str:
        """Create parent dirs, write UTF-8, return sha256 hex of content."""
        path = self.resolve(rel_path)
        if path == self.root.resolve() or path.is_dir():
            raise ToolDenied(f"path is a directory: {rel_path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        path.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def list_files(self) -> list[str]:
        """Workspace-relative POSIX paths, sorted, excluding .git and caches."""
        root = self.root.resolve()
        out: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            base = Path(dirpath)
            for name in filenames:
                if name == ".git" and base == root:  # a worktree's pointer file
                    continue
                out.append((base / name).relative_to(root).as_posix())
        return sorted(out)

    def commit(self, message: str, *, author: str) -> str | None:
        """git add -A && commit if anything changed. Returns commit hash or None.
        Serialized per workspace root; retried once if git reports a held index.lock
        (e.g. a git process outside this lock)."""
        with _commit_lock(self.root):
            held = self._hold_unlocked()
            try:
                sha = self._commit_unlocked(message, author=author)
            except RuntimeError as e:
                if "index.lock" not in str(e):
                    raise
                time.sleep(_INDEX_LOCK_RETRY_DELAY_S)
                sha = self._commit_unlocked(message, author=author)
        self._ask(held, author)
        return self._notify(sha, author)

    def _commit_unlocked(self, message: str, *, author: str) -> str | None:
        _git(self.root, self.git_dir, "add", "-A")
        # Only what was staged: agents run in parallel, so a file written after `add -A`
        # shows in `status` but is not staged (the next commit picks it up). A merge in
        # progress (a fixer resolved a conflict) is committed even with no new changes.
        merging = (self.git_dir / "MERGE_HEAD").exists()
        if not merging and not _git(self.root, self.git_dir, "diff", "--cached",
                                    "--name-only").strip():
            return None
        slug = re.sub(r"[^A-Za-z0-9_.-]", "-", author) or "agent"
        _git(
            self.root, self.git_dir,
            "-c", f"user.name={author}",
            "-c", f"user.email={slug}@aicorp.local",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", message,
        )
        return _git(self.root, self.git_dir, "rev-parse", "HEAD").strip()

    def export(self, sha: str | None, dest: Path) -> None:
        """Work modes: a copy of the tree at commit `sha` in `dest` (a fresh directory),
        so the tester can test one task's commit while builders keep writing. sha None:
        a copy of the current files (no .git)."""
        dest.mkdir(parents=True, exist_ok=True)
        if not sha:
            shutil.copytree(self.root, dest, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".git"))
            return
        archive = dest.parent / f"{dest.name}.zip"
        with _commit_lock(self.root):
            _git(self.root, self.git_dir, "archive", "--format=zip", "-o", str(archive), sha)
        try:
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    target = (dest / info.filename).resolve()
                    if not target.is_relative_to(dest.resolve()):
                        raise RuntimeError(f"unsafe path in archive: {info.filename}")
                zf.extractall(dest)
        finally:
            archive.unlink(missing_ok=True)

    # -- V7 repo helpers (additive): branch and sha plumbing for the repo tools --

    def head_sha(self) -> str | None:
        """The commit HEAD points at, or None for a repo without commits."""
        with _commit_lock(self.root):
            try:
                return _git(self.root, self.git_dir, "rev-parse", "--verify", "-q",
                            "HEAD^{commit}").strip() or None
            except RuntimeError:
                return None

    def current_branch(self) -> str | None:
        """The branch HEAD is on (also when it has no commits yet), None if detached."""
        with _commit_lock(self.root):
            try:
                name = _git(self.root, self.git_dir, "symbolic-ref", "-q", "--short",
                            "HEAD").strip()
            except RuntimeError:
                return None
            return name or None

    def branch_sha(self, branch: str) -> str | None:
        with _commit_lock(self.root):
            try:
                return _git(self.root, self.git_dir, "rev-parse", "--verify", "-q",
                            f"refs/heads/{branch}^{{commit}}").strip() or None
            except RuntimeError:
                return None

    def switch_branch(self, branch: str, *, base_sha: str | None = None) -> str | None:
        """Point HEAD at `branch` WITHOUT touching the work tree (the files on disk are the
        truth; the next commit snapshots them on the branch). An existing local branch keeps
        its tip; a new one starts at `base_sha` (or at the current HEAD when None). On a new
        branch, files the base has but the work tree lacks are restored, so a first push
        never deletes the base's files by accident. Returns the branch tip or None."""
        with _commit_lock(self.root):
            tip = self._rev(f"refs/heads/{branch}")
            new = tip is None
            if new:
                tip = base_sha or self._rev("HEAD")
                if tip:
                    _git(self.root, self.git_dir, "update-ref", f"refs/heads/{branch}", tip)
            _git(self.root, self.git_dir, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
            if tip:
                _git(self.root, self.git_dir, "reset", "-q", tip)
                if new:
                    gone = [p for p in _git(self.root, self.git_dir, "ls-files", "--deleted",
                                            "-z").split("\0") if p]
                    for i in range(0, len(gone), 50):
                        _git(self.root, self.git_dir, "checkout", "--", *gone[i:i + 50])
            return tip

    def tree_sha(self) -> str:
        """The git tree hash of the CURRENT WORK TREE contents, uncommitted files included
        (same ignore rules and hardened env as commit; a temporary index, so the real index
        and HEAD are never touched). Equal content gives an equal hash in every repo."""
        with _commit_lock(self.root):
            held = self._hold_unlocked()  # a gated delete never reaches a pushed tree
            tree = self._tree_unlocked()
        self._ask(held, "system")
        return tree

    def _tree_unlocked(self) -> str:
        fd, idx = tempfile.mkstemp(prefix="aicorp-idx-", dir=_safe_dir())
        os.close(fd)
        os.unlink(idx)  # git creates it
        try:
            env = {**git_env(), "GIT_INDEX_FILE": idx}
            for args in (("add", "-A"), ("write-tree",)):
                proc = subprocess.run(
                    git_argv(self.root, self.git_dir, *args), cwd=self.root,
                    capture_output=True, text=True, env=env, check=False)
                if proc.returncode != 0:
                    raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-300:]}")
            return proc.stdout.strip()
        finally:
            for f in (idx, idx + ".lock"):
                try:
                    os.unlink(f)
                except OSError:
                    pass

    def tree_blobs(self, tree: str, *, max_bytes: int = 200_000,
                   max_files: int = 2000) -> list[tuple[str, str]]:
        """(path, text) of the text files in `tree` (binary and oversize files skipped)."""
        with _commit_lock(self.root):
            out = _git(self.root, self.git_dir, "ls-tree", "-r", "-z", "--long", tree)
            res: list[tuple[str, str]] = []
            for rec in [r for r in out.split("\0") if r][:max_files]:
                meta, _, path = rec.partition("\t")
                parts = meta.split()
                if len(parts) < 4 or not parts[3].isdigit() or int(parts[3]) > max_bytes:
                    continue
                proc = subprocess.run(
                    git_argv(self.root, self.git_dir, "cat-file", "blob", parts[2]),
                    cwd=self.root, capture_output=True, env=git_env(), check=False)
                if proc.returncode == 0 and b"\0" not in proc.stdout:
                    res.append((path, proc.stdout.decode("utf-8", errors="replace")))
            return res

    def commit_tree(self, tree: str, message: str, *, author: str) -> str | None:
        """Commit exactly `tree` (from tree_sha) on the current branch; None if HEAD already
        has that tree. The real index is then synced to HEAD."""
        with _commit_lock(self.root):
            head = self._rev("HEAD")
            if head and _git(self.root, self.git_dir, "rev-parse", f"{head}^{{tree}}").strip() == tree:
                return None
            slug = re.sub(r"[^A-Za-z0-9_.-]", "-", author) or "agent"
            env = {**git_env(), "GIT_AUTHOR_NAME": author, "GIT_COMMITTER_NAME": author,
                   "GIT_AUTHOR_EMAIL": f"{slug}@aicorp.local",
                   "GIT_COMMITTER_EMAIL": f"{slug}@aicorp.local"}
            argv = git_argv(self.root, self.git_dir, "commit-tree", tree, "-m", message,
                            *(["-p", head] if head else []))
            proc = subprocess.run(argv, cwd=self.root, capture_output=True, text=True, env=env,
                                  check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"git commit-tree failed: {proc.stderr.strip()[-300:]}")
            sha = proc.stdout.strip()
            _git(self.root, self.git_dir, "update-ref", "HEAD", sha)
            _git(self.root, self.git_dir, "reset", "-q")
        return self._notify(sha, author)

    def _rev(self, ref: str) -> str | None:
        try:
            return _git(self.root, self.git_dir, "rev-parse", "--verify", "-q",
                        f"{ref}^{{commit}}").strip() or None
        except RuntimeError:
            return None

    # -- Software factory (docs/software-factory.md): a worktree and branch per task --

    def _common_dir(self) -> Path:
        """The repository's own git dir (a worktree's git dir points to it)."""
        common = self.git_dir / "commondir"
        if common.is_file():
            return (self.git_dir / common.read_text(encoding="utf-8").strip()).resolve()
        return self.git_dir

    def add_worktree(self, name: str, branch: str, dest: Path,
                     base: str | None = None) -> Workspace:
        """A git worktree of this repo at `dest` on `branch` (created from `base`, default
        this workspace's HEAD). Idempotent: an existing worktree is reused and an existing
        branch keeps its commits (a resume never resets a task's work)."""
        wt_git = self._common_dir() / "worktrees" / name
        with _commit_lock(self.root):
            if dest.is_dir() and wt_git.is_dir():
                return Workspace(self.run_id, dest, wt_git)
            if self._rev("HEAD") is None:  # a worktree needs a commit to start from
                _git(self.root, self.git_dir, "-c", "user.name=aicorp",
                     "-c", "user.email=aicorp@aicorp.local", "-c", "commit.gpgsign=false",
                     "commit", "-q", "--allow-empty", "-m", "start")
            _git(self.root, self.git_dir, "worktree", "prune")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if self._rev(f"refs/heads/{branch}"):
                _git(self.root, self.git_dir, "worktree", "add", "-q", "--force", str(dest),
                     branch)
            else:
                _git(self.root, self.git_dir, "worktree", "add", "-q", "-b", branch,
                     str(dest), base or self._rev("HEAD") or "HEAD")
        return Workspace(self.run_id, dest, wt_git)

    def rename_branch(self, new: str) -> None:
        """Rename the current branch (also before the first commit)."""
        with _commit_lock(self.root):
            if self._rev("HEAD") is None:
                _git(self.root, self.git_dir, "symbolic-ref", "HEAD", f"refs/heads/{new}")
            else:
                _git(self.root, self.git_dir, "branch", "-m", new)

    def remove_worktree(self, dest: Path) -> None:
        with _commit_lock(self.root):
            try:
                _git(self.root, self.git_dir, "worktree", "remove", "--force", str(dest))
            except RuntimeError:
                shutil.rmtree(dest, ignore_errors=True)
            _git(self.root, self.git_dir, "worktree", "prune")

    def _conflicts(self) -> list[str]:
        out = _git(self.root, self.git_dir, "diff", "--name-only", "--diff-filter=U", "-z")
        return sorted(p for p in out.split("\0") if p)

    def merge(self, branch: str, *, author: str, message: str) -> MergeResult:
        """Merge `branch` into this workspace's branch (--no-ff). On a conflict the merge
        is aborted (the work tree is left as it was) and the conflicting paths returned."""
        self.commit("before merge", author="system")
        slug = re.sub(r"[^A-Za-z0-9_.-]", "-", author) or "merger"
        with _commit_lock(self.root):
            proc = subprocess.run(
                git_argv(self.root, self.git_dir, "-c", f"user.name={author}",
                         "-c", f"user.email={slug}@aicorp.local", "-c", "commit.gpgsign=false",
                         "merge", "--no-ff", "--no-edit", "-m", message, branch),
                cwd=self.root, capture_output=True, text=True, env=git_env(), check=False)
            if proc.returncode != 0:
                conflicts = self._conflicts()
                try:
                    _git(self.root, self.git_dir, "merge", "--abort")
                except RuntimeError:
                    pass
                if not conflicts:
                    detail = (proc.stderr.strip() or proc.stdout.strip())[-300:]
                    raise RuntimeError(f"git merge {branch} failed: {detail}")
                return MergeResult(sha=None, conflicts=conflicts)
            sha = _git(self.root, self.git_dir, "rev-parse", "HEAD").strip()
        return MergeResult(sha=self._notify(sha, author), conflicts=[])

    def merge_into_worktree(self, branch_from: str) -> list[str]:
        """In a task worktree: merge `branch_from` (the project's main branch) into the task
        branch. A clean merge is committed; on a conflict the markers are left in the files
        for the fixer and the paths returned (the fixer's next commit concludes it)."""
        self.commit("work in progress", author="system")
        with _commit_lock(self.root):
            proc = subprocess.run(
                git_argv(self.root, self.git_dir, "-c", "user.name=merger",
                         "-c", "user.email=merger@aicorp.local", "-c", "commit.gpgsign=false",
                         "merge", "--no-ff", "--no-edit", "-m", f"merge {branch_from}",
                         branch_from),
                cwd=self.root, capture_output=True, text=True, env=git_env(), check=False)
            if proc.returncode == 0:
                return []
            conflicts = self._conflicts()
            if not conflicts:
                detail = (proc.stderr.strip() or proc.stdout.strip())[-300:]
                raise RuntimeError(f"git merge {branch_from} failed: {detail}")
            return conflicts

    def changed_files(self, base: str, head: str) -> list[str]:
        """Paths `head` changed since it left `base` (`git diff --name-only base...head`)."""
        with _commit_lock(self.root):
            out = _git(self.root, self.git_dir, "diff", "--name-only", "-z", f"{base}...{head}")
        return sorted(p for p in out.split("\0") if p)

    def diff(self, base: str, head: str, *, max_chars: int = 60_000) -> str:
        """`git diff base...head` (what head changed since it left base), truncated."""
        with _commit_lock(self.root):
            out = _git(self.root, self.git_dir, "diff", "--no-color", f"{base}...{head}")
        if len(out) > max_chars:
            return out[:max_chars] + f"\n... ({len(out) - max_chars} more chars)"
        return out


class MergeResult(BaseModel):
    sha: str | None  # the merge commit; None when it conflicted
    conflicts: list[str] = Field(default_factory=list)


class WorkspaceManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # Called with (run_id, sha, author) after every new commit of any run's workspace
        # (Services sets it to emit workspace.changed). None = nobody listens.
        self.on_commit: Callable[[str, str, str], None] | None = None
        # Called with (run_id, paths, author) when gated deletes are put back.
        self.on_delete_held: Callable[[str, list[str], str], None] | None = None

    def _root(self, run_id: str) -> Path:
        if not _RUN_ID_RE.match(run_id):
            raise ValueError(f"invalid run id for a workspace: {run_id!r}")
        return run_root(self.settings, run_id)

    def _ws(self, run_id: str, root: Path, git_dir: Path) -> Workspace:
        _ensure_excludes(git_dir)
        ws = Workspace(run_id, root, git_dir)
        ws.on_commit = self.on_commit
        ws.on_delete_held = self.on_delete_held
        # Only projects on the owner's PC gate deletes; AI Corp's own folder never did.
        rec = load_record(self.settings.home, run_id)
        ws.gate_deletes = rec is not None and rec.delete_policy == "approval"
        return ws

    def _git_dir(self, run_id: str) -> Path:
        return self.settings.home / "git" / run_id

    @staticmethod
    def worktree_root(settings: Settings, run_id: str, task_id: str) -> Path:
        """Where a factory task's worktree lives: under AI Corp's home, never inside or
        next to the project folder (which may be the owner's own)."""
        if not _RUN_ID_RE.match(run_id) or not _RUN_ID_RE.match(task_id):
            raise ValueError(f"invalid id for a worktree: {run_id!r}/{task_id!r}")
        return settings.home / "worktrees" / run_id / task_id

    def task_workspace(self, run_id: str, task_id: str) -> Workspace:
        """The task's worktree on branch task/<task_id> (created from the project's current
        branch on first use)."""
        main = self.get(run_id)
        ws = main.add_worktree(task_id, f"task/{task_id}",
                               self.worktree_root(self.settings, run_id, task_id))
        ws.on_commit = None  # the activity feed follows the project, not task branches
        return ws

    def create(self, run_id: str) -> Workspace:
        """mkdir workspaces/<run_id>, git init with the git dir at <home>/git/<run_id>
        (idempotent; migrates a legacy in-tree .git). Returns the Workspace."""
        root = self._root(run_id)
        root.mkdir(parents=True, exist_ok=True)
        git_dir = self._git_dir(run_id)
        with _commit_lock(root):
            self._migrate_legacy(root, git_dir)
            if not git_dir.exists():
                git_dir.parent.mkdir(parents=True, exist_ok=True)
                self._init(root, git_dir)
            rec = load_record(self.settings.home, run_id)
            if rec is not None and rec.mode == "existing" and not _has_head(root, git_dir):
                fill_copy(rec, root, git_dir)  # the owner's last commit, on `main`
        return self._ws(run_id, root, git_dir)

    def get(self, run_id: str) -> Workspace:
        """Existing workspace (raises aicorp.errors.NotFound if missing)."""
        root = self._root(run_id)
        if not root.is_dir():
            raise NotFound(f"workspace for run {run_id}")
        git_dir = self._git_dir(run_id)
        with _commit_lock(root):
            self._migrate_legacy(root, git_dir)
        return self._ws(run_id, root, git_dir)

    @staticmethod
    def _init(root: Path, git_dir: Path) -> None:
        """git init (also rebuilds a missing config) plus a local identity, so commits
        work on any machine without global config."""
        _git(root, git_dir, "init", "-q")
        _git(root, git_dir, "config", "user.name", "aicorp")
        _git(root, git_dir, "config", "user.email", "aicorp@aicorp.local")
        _git(root, git_dir, "config", "commit.gpgsign", "false")

    def _migrate_legacy(self, root: Path, git_dir: Path) -> None:
        """A pre-fix workspace has its repo at <root>/.git, which agent code could edit:
        move it out and rebuild its config and hooks from scratch (history is kept)."""
        legacy = root / ".git"
        if git_dir.exists() or legacy.is_symlink() or not legacy.is_dir():
            return
        git_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(legacy), str(git_dir))
        (git_dir / "config").unlink(missing_ok=True)
        shutil.rmtree(git_dir / "hooks", ignore_errors=True)
        self._init(root, git_dir)


def _ensure_excludes(git_dir: Path) -> None:
    """Add the cache patterns to the repo's info/exclude once (keeps any lines already
    there). Runs on every create/get, so workspaces made before this rule get it too."""
    if not git_dir.is_dir():
        return
    path = git_dir / "info" / "exclude"
    try:
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        if _EXCLUDE_MARKER in current:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        sep = "" if not current or current.endswith("\n") else "\n"
        path.write_text(current + sep + "\n".join((_EXCLUDE_MARKER, *_EXCLUDES)) + "\n",
                        encoding="utf-8")
    except OSError:
        logging.getLogger(__name__).warning("could not write %s", path, exc_info=True)


def run_root(settings: Settings, run_id: str) -> Path:
    """Where run_id's agents work: the folder the owner chose for a "new folder" project
    (<home>/folders/<run_id>.json, docs/local-workspace.md), else <workspaces>/<run_id>
    (also for "existing folder" projects, which work on a copy there)."""
    rec = load_record(settings.home, run_id)
    if rec is not None and rec.mode == "new" and rec.root:
        return Path(rec.root)
    return Path(settings.workspaces_dir) / run_id


def _has_head(root: Path, git_dir: Path) -> bool:
    try:
        _git(root, git_dir, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        return True
    except RuntimeError:
        return False
