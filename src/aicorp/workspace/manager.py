"""Per-run workspace. Part C 2.11. Interface FROZEN (Phase 0); S4 implements the bodies.

workspaces/<run_id>/ is a git repo shared by all agents of the run. V1 runs commands with
subprocess (not a security boundary; Docker arrives in V3).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

from aicorp.config import Settings
from aicorp.errors import NotFound, ToolDenied

# Directories never listed (git internals and tool caches).
_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Parallel agent turns share one git repo per run: commits are serialized per workspace
# root (git's index.lock is not something to race on). Guarded by _COMMIT_LOCKS_GUARD.
_COMMIT_LOCKS: dict[str, threading.Lock] = {}
_COMMIT_LOCKS_GUARD = threading.Lock()
_INDEX_LOCK_RETRY_DELAY_S = 0.5


def _commit_lock(root: Path) -> threading.Lock:
    key = os.path.normcase(str(root.resolve()))
    with _COMMIT_LOCKS_GUARD:
        lock = _COMMIT_LOCKS.get(key)
        if lock is None:
            lock = _COMMIT_LOCKS[key] = threading.Lock()
        return lock


def _git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    proc = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, env=env, check=False
    )
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[-500:]
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {detail}")
    return proc.stdout


class Workspace:
    def __init__(self, run_id: str, root: Path) -> None:
        self.run_id = run_id
        self.root = root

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
                out.append((base / name).relative_to(root).as_posix())
        return sorted(out)

    def commit(self, message: str, *, author: str) -> str | None:
        """git add -A && commit if anything changed. Returns commit hash or None.
        Serialized per workspace root; retried once if git reports a held index.lock
        (e.g. a git process outside this lock)."""
        with _commit_lock(self.root):
            try:
                return self._commit_unlocked(message, author=author)
            except RuntimeError as e:
                if "index.lock" not in str(e):
                    raise
                time.sleep(_INDEX_LOCK_RETRY_DELAY_S)
                return self._commit_unlocked(message, author=author)

    def _commit_unlocked(self, message: str, *, author: str) -> str | None:
        _git(self.root, "add", "-A")
        # Only what was staged: agents run in parallel, so a file written after `add -A`
        # shows in `status` but is not staged (the next commit picks it up).
        if not _git(self.root, "diff", "--cached", "--name-only").strip():
            return None
        slug = re.sub(r"[^A-Za-z0-9_.-]", "-", author) or "agent"
        _git(
            self.root,
            "-c", f"user.name={author}",
            "-c", f"user.email={slug}@aicorp.local",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", message,
        )
        return _git(self.root, "rev-parse", "HEAD").strip()


class WorkspaceManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _root(self, run_id: str) -> Path:
        if not _RUN_ID_RE.match(run_id):
            raise ValueError(f"invalid run id for a workspace: {run_id!r}")
        return self.settings.workspaces_dir / run_id

    def create(self, run_id: str) -> Workspace:
        """mkdir workspaces/<run_id>, git init (idempotent). Returns the Workspace."""
        root = self._root(run_id)
        root.mkdir(parents=True, exist_ok=True)
        if not (root / ".git").exists():
            _git(root, "init", "-q")
            # Local identity so commits work on any machine (no global git config needed).
            _git(root, "config", "user.name", "aicorp")
            _git(root, "config", "user.email", "aicorp@aicorp.local")
            _git(root, "config", "commit.gpgsign", "false")
        return Workspace(run_id, root)

    def get(self, run_id: str) -> Workspace:
        """Existing workspace (raises aicorp.errors.NotFound if missing)."""
        root = self._root(run_id)
        if not root.is_dir():
            raise NotFound(f"workspace for run {run_id}")
        return Workspace(run_id, root)
