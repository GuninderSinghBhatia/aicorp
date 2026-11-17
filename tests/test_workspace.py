"""S4 workspace tests: traversal blocking, read/write/list, git commits, manager."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.errors import NotFound, ToolDenied
from aicorp.workspace.manager import Workspace, WorkspaceManager


@pytest.fixture
def ws(settings: Settings) -> Workspace:
    return WorkspaceManager(settings).create("run1")


@pytest.mark.parametrize("path", [
    "", "  ", "..", "../x.txt", "..\\x.txt", "a/../../x.txt", "a/b/../../../x",
    "/etc/passwd", "\\Windows\\win.ini", "C:/Windows/win.ini", "C:x.txt", "c:\\x",
    "\\\\server\\share\\x", "//server/share/x", ".git/config", ".git", "sub/.git/HEAD",
    ".GIT/config", "file.txt:stream", "a\x00b",
])
def test_resolve_blocks_traversal(ws: Workspace, path: str) -> None:
    with pytest.raises(ToolDenied):
        ws.resolve(path)


def test_resolve_allows_normal_paths(ws: Workspace) -> None:
    root = ws.root.resolve()
    assert ws.resolve("src/app.py") == root / "src" / "app.py"
    assert ws.resolve("src\\app.py") == root / "src" / "app.py"
    assert ws.resolve("./a/./b.txt") == root / "a" / "b.txt"
    assert ws.relpath("src\\pkg\\m.py") == "src/pkg/m.py"
    assert ws.resolve("a/..b/c") == root / "a" / "..b" / "c"  # '..b' is a normal name


def _link_dir(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("cannot create symlinks here")
        # Directory junction: no admin rights needed on Windows.
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, check=False)
        if r.returncode != 0:
            pytest.skip("cannot create symlinks or junctions here")


def test_resolve_blocks_symlink_escape(ws: Workspace, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    _link_dir(ws.root / "link", outside)
    with pytest.raises(ToolDenied):
        ws.resolve("link/secret.txt")
    with pytest.raises(ToolDenied):
        ws.read_text("link/secret.txt")
    with pytest.raises(ToolDenied):
        ws.write_text("link/new.txt", "x")
    assert not (outside / "new.txt").exists()


def test_write_read_roundtrip_and_sha(ws: Workspace) -> None:
    content = "print('hé')\nline2\n"
    sha = ws.write_text("pkg/mod.py", content)
    assert sha == hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert ws.read_text("pkg/mod.py") == content
    assert (ws.root / "pkg" / "mod.py").read_bytes() == content.encode("utf-8")


def test_read_text_is_capped(ws: Workspace) -> None:
    ws.write_text("big.txt", "x" * 1000)
    out = ws.read_text("big.txt", max_chars=100)
    assert out.startswith("x" * 100) and "truncated" in out and len(out) < 200


def test_read_missing_and_write_directory(ws: Workspace) -> None:
    with pytest.raises(FileNotFoundError):
        ws.read_text("nope.txt")
    ws.write_text("d/f.txt", "x")
    with pytest.raises(ToolDenied):
        ws.write_text("d", "x")


def test_list_files_sorted_posix_without_caches(ws: Workspace) -> None:
    ws.write_text("b.py", "")
    ws.write_text("a/z.py", "")
    ws.write_text("a/b.py", "")
    for junk in ["__pycache__/m.pyc", ".pytest_cache/v", "a/__pycache__/x.pyc"]:
        p = ws.root / junk
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("junk")
    assert (ws.root / ".git").is_dir()
    assert ws.list_files() == ["a/b.py", "a/z.py", "b.py"]


def test_commit_returns_hash_then_none_when_clean(ws: Workspace) -> None:
    ws.write_text("a.py", "x = 1\n")
    h = ws.commit("first", author="builder")
    assert h and len(h) == 40
    assert ws.commit("nothing", author="builder") is None
    log = subprocess.run(["git", "log", "-1", "--format=%an|%s"], cwd=ws.root,
                         capture_output=True, text=True, check=True).stdout.strip()
    assert log == "builder|first"


def test_manager_create_is_idempotent_and_get(settings: Settings) -> None:
    m = WorkspaceManager(settings)
    with pytest.raises(NotFound):
        m.get("run2")
    ws = m.create("run2")
    ws.write_text("keep.txt", "k")
    ws2 = m.create("run2")
    assert ws2.root == ws.root and ws2.read_text("keep.txt") == "k"
    assert m.get("run2").root == settings.workspaces_dir / "run2"
    cfg = subprocess.run(["git", "config", "--local", "user.email"], cwd=ws.root,
                         capture_output=True, text=True, check=True).stdout.strip()
    assert cfg


def test_manager_rejects_bad_run_id(settings: Settings) -> None:
    with pytest.raises(ValueError):
        WorkspaceManager(settings).create("../evil")


def test_commit_ignores_a_file_written_after_add(ws: Workspace,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """Agents run in parallel: a file written between `git add -A` and the check is not
    staged, so this commit is a no-op (not an error) and the next one picks it up."""
    from aicorp.workspace import manager

    ws.write_text("a.txt", "a")
    assert ws.commit("first", author="builder")
    real_git = manager._git

    def racing_git(root: Path, *args: str) -> str:
        out = real_git(root, *args)
        if args[:2] == ("add", "-A"):
            (root / "late.txt").write_text("late", encoding="utf-8")
        return out

    monkeypatch.setattr(manager, "_git", racing_git)
    assert ws.commit("racing", author="ceo") is None
    monkeypatch.setattr(manager, "_git", real_git)
    assert ws.commit("next", author="ceo")
    tracked = subprocess.run(["git", "ls-files"], cwd=ws.root, capture_output=True,
                             text=True, check=True).stdout.split()
    assert "late.txt" in tracked
