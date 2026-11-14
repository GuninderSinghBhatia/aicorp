"""Per-run workspace. Part C 2.11. Interface FROZEN (Phase 0); S4 implements the bodies.

workspaces/<run_id>/ is a git repo shared by all agents of the run. V1 runs commands with
subprocess (not a security boundary; Docker arrives in V3).
"""

from __future__ import annotations

from pathlib import Path

from aicorp.config import Settings


class Workspace:
    def __init__(self, run_id: str, root: Path) -> None:
        self.run_id = run_id
        self.root = root

    def resolve(self, rel_path: str) -> Path:
        """Absolute path inside root. Raises aicorp.errors.ToolDenied on traversal
        (.., absolute paths, drive letters, symlinks escaping root) or on paths inside .git."""
        raise NotImplementedError("S4")

    def read_text(self, rel_path: str, *, max_chars: int = 20_000) -> str:
        raise NotImplementedError("S4")

    def write_text(self, rel_path: str, content: str) -> str:
        """Create parent dirs, write UTF-8, return sha256 hex of content."""
        raise NotImplementedError("S4")

    def list_files(self) -> list[str]:
        """Workspace-relative POSIX paths, sorted, excluding .git and caches."""
        raise NotImplementedError("S4")

    def commit(self, message: str, *, author: str) -> str | None:
        """git add -A && commit if anything changed. Returns commit hash or None."""
        raise NotImplementedError("S4")


class WorkspaceManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def create(self, run_id: str) -> Workspace:
        """mkdir workspaces/<run_id>, git init (idempotent). Returns the Workspace."""
        raise NotImplementedError("S4")

    def get(self, run_id: str) -> Workspace:
        """Existing workspace (raises aicorp.errors.NotFound if missing)."""
        raise NotImplementedError("S4")
