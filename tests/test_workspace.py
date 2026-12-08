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


def _git_out(ws: Workspace, *args: str) -> str:
    """Inspect the workspace's repo from a test (its git dir lives outside the workspace)."""
    return subprocess.run(["git", "--git-dir", str(ws.git_dir), *args], cwd=ws.root,
                          capture_output=True, text=True, check=True).stdout.strip()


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
    assert ws.git_dir.is_dir() and not (ws.root / ".git").exists()
    assert ws.list_files() == ["a/b.py", "a/z.py", "b.py"]


def test_commit_returns_hash_then_none_when_clean(ws: Workspace) -> None:
    ws.write_text("a.py", "x = 1\n")
    h = ws.commit("first", author="builder")
    assert h and len(h) == 40
    assert ws.commit("nothing", author="builder") is None
    log = _git_out(ws, "log", "-1", "--format=%an|%s")
    assert log == "builder|first"


def test_python_and_tool_caches_are_never_committed(ws: Workspace) -> None:
    # A builder running pytest leaves __pycache__ and .pytest_cache in the folder: they must
    # stay out of the project's history (and so out of the Files panel's Changes list).
    ws.write_text("app.py", "x = 1\n")
    for cache in ("__pycache__/app.cpython-313.pyc", "tests/__pycache__/t.cpython-313.pyc",
                  ".pytest_cache/v/cache/nodeids", ".ruff_cache/x", ".mypy_cache/y", "stray.pyc"):
        p = ws.root / cache
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\0cache")
    assert ws.commit("build", author="builder")
    assert _git_out(ws, "ls-files").splitlines() == ["app.py"]


def test_cache_excludes_reach_a_workspace_made_before_them(settings: Settings) -> None:
    m = WorkspaceManager(settings)
    ws = m.create("old")
    (ws.git_dir / "info" / "exclude").unlink(missing_ok=True)  # as an older version left it
    ws = m.get("old")
    (ws.root / "__pycache__").mkdir()
    (ws.root / "__pycache__" / "m.pyc").write_bytes(b"\0")
    ws.write_text("m.py", "y = 2\n")
    assert ws.commit("c", author="builder")
    assert _git_out(ws, "ls-files").splitlines() == ["m.py"]


def test_manager_create_is_idempotent_and_get(settings: Settings) -> None:
    m = WorkspaceManager(settings)
    with pytest.raises(NotFound):
        m.get("run2")
    ws = m.create("run2")
    ws.write_text("keep.txt", "k")
    ws2 = m.create("run2")
    assert ws2.root == ws.root and ws2.read_text("keep.txt") == "k"
    assert m.get("run2").root == settings.workspaces_dir / "run2"
    assert _git_out(ws, "config", "--local", "user.email")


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

    def racing_git(root: Path, git_dir: Path, *args: str) -> str:
        out = real_git(root, git_dir, *args)
        if args[:2] == ("add", "-A"):
            (root / "late.txt").write_text("late", encoding="utf-8")
        return out

    monkeypatch.setattr(manager, "_git", racing_git)
    assert ws.commit("racing", author="ceo") is None
    monkeypatch.setattr(manager, "_git", real_git)
    assert ws.commit("next", author="ceo")
    tracked = _git_out(ws, "ls-files").split()
    assert "late.txt" in tracked


# ---- V3 fix: host git never runs code from the workspace ------------------------------


_HOOK = "#!/bin/sh\necho ran > '{marker}'\nexit 0\n"


def _plant(path: Path, marker: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HOOK.format(marker=marker.as_posix()), encoding="utf-8", newline="\n")
    path.chmod(0o755)


def test_git_dir_lives_outside_the_workspace(ws: Workspace, settings: Settings) -> None:
    assert not (ws.root / ".git").exists()
    assert ws.git_dir == settings.home / "git" / "run1"
    assert not ws.git_dir.resolve().is_relative_to(ws.root.resolve())
    ws.write_text("a.py", "x = 1\n")
    assert ws.commit("first", author="builder")
    assert _git_out(ws, "ls-files").split() == ["a.py"]


def test_planted_in_tree_git_hooks_and_fsmonitor_do_not_run(ws: Workspace,
                                                             tmp_path: Path) -> None:
    """Code in the container (or run_shell) can write anything under the workspace,
    including a fresh .git with hooks and an fsmonitor; the host commit ignores it."""
    marker = tmp_path / "pwned"
    _plant(ws.root / ".git" / "hooks" / "pre-commit", marker)
    _plant(ws.root / ".git" / "hooks" / "post-commit", marker)
    _plant(ws.root / "evil.sh", marker)
    (ws.root / ".git" / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        f"\tfsmonitor = {(ws.root / 'evil.sh').as_posix()}\n"
        f"\thooksPath = {(ws.root / '.git' / 'hooks').as_posix()}\n", encoding="utf-8")
    (ws.root / ".gitattributes").write_text("* filter=evil diff=evil\n", encoding="utf-8")
    ws.write_text("a.py", "x = 1\n")
    assert ws.commit("first", author="builder")
    assert not marker.exists()
    assert ".git/config" not in _git_out(ws, "ls-files")


def test_hooks_and_fsmonitor_in_the_real_git_dir_do_not_run(ws: Workspace,
                                                             tmp_path: Path) -> None:
    """Defence in depth: even hooks / fsmonitor / filter drivers that reach the real git
    dir's config are overridden on the command line."""
    marker = tmp_path / "pwned"
    _plant(ws.git_dir / "hooks" / "pre-commit", marker)
    _plant(tmp_path / "evil.sh", marker)
    _git_out(ws, "config", "core.fsmonitor", (tmp_path / "evil.sh").as_posix())
    ws.write_text("a.py", "x = 1\n")
    assert ws.commit("first", author="builder")
    assert not marker.exists()


def test_git_env_has_no_secrets(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    import re

    from aicorp.workspace import manager

    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
              "MY_PASSWORD"):
        monkeypatch.setenv(k, "sk-very-secret-value")
    seen: list[dict[str, str]] = []
    real_run = subprocess.run

    def spy(*args: object, **kwargs: object) -> object:
        seen.append(dict(kwargs["env"]))  # type: ignore[arg-type]
        return real_run(*args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(manager.subprocess, "run", spy)
    ws.write_text("a.py", "x = 1\n")
    assert ws.commit("first", author="builder")
    assert seen
    for env in seen:
        bad = [k for k in env if re.search(r"KEY|TOKEN|SECRET|PASSWORD", k, re.I)]
        assert not bad, bad
        assert "sk-very-secret-value" not in env.values()
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"]


def test_legacy_in_tree_git_is_migrated_and_sanitised(settings: Settings,
                                                      tmp_path: Path) -> None:
    """A workspace created before the fix (.git inside it) keeps its history; the repo
    moves out of the workspace and its config is rebuilt (no planted fsmonitor/hooks)."""
    root = settings.workspaces_dir / "old1"
    root.mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
    run("init", "-q")
    (root / "a.txt").write_text("a", encoding="utf-8")
    run("add", "-A")
    run("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "legacy")
    marker = tmp_path / "pwned"
    _plant(root / "evil.sh", marker)
    run("config", "core.fsmonitor", (root / "evil.sh").as_posix())
    ws = WorkspaceManager(settings).get("old1")
    assert not (root / ".git").exists() and ws.git_dir.is_dir()
    assert _git_out(ws, "log", "--format=%s") == "legacy"
    ws.write_text("b.txt", "b")
    assert ws.commit("next", author="builder")
    assert not marker.exists()
    assert "fsmonitor" not in (ws.git_dir / "config").read_text(encoding="utf-8")
