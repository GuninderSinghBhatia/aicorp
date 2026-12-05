"""Local workspace folders (docs/local-workspace.md): checking a folder, "new folder" projects
that work in a folder the owner picked, "existing folder" projects that work on a copy and
hand their work back as a branch, file activity, and the folder routes. End to end on the
scripted fake company."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.workspace import local
from aicorp.workspace.local import FolderChoice, FolderError

WAIT_S = 60.0
_REAL_PROTECTED = local._protected_roots


@pytest.fixture(autouse=True)
def _tmp_is_not_protected(monkeypatch: pytest.MonkeyPatch) -> None:
    """pytest's tmp_path lives under AppData on Windows, which is protected for real use."""
    monkeypatch.setattr(local, "_protected_roots", lambda: [])


@pytest.fixture
def api(settings: Settings) -> Iterator[tuple[TestClient, ThreadRunController]]:
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c",
                           "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                          capture_output=True, text=True, check=True).stdout


def _owner_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "trunk")
    (path / "notes.md").write_text("owner notes\n", encoding="utf-8")
    (path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "owner's work")
    return path


def _run(client: TestClient, ctl: ThreadRunController, folder: dict[str, Any]) -> str:
    r = client.post("/api/runs", json={"goal": DEMO_GOAL, "folder": folder})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r.status_code == 202, r.text
    assert ctl.wait_idle(run_id, WAIT_S)
    return run_id


def _events(client: TestClient, run_id: str, kind: str) -> list[dict[str, Any]]:
    return [e for e in client.get(f"/api/runs/{run_id}/events").json() if e["type"] == kind]


# ---------------------------------------------------------------- checking a folder


def test_resolve_folder_refuses_unusable_places(tmp_path: Path, settings: Settings) -> None:
    with pytest.raises(FolderError, match="does not exist"):
        local.resolve_folder(str(tmp_path / "nope"))
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    with pytest.raises(FolderError, match="is a file"):
        local.resolve_folder(str(tmp_path / "f.txt"))
    with pytest.raises(FolderError, match="whole drive"):
        local.resolve_folder(Path(tmp_path.anchor).as_posix())
    with pytest.raises(FolderError, match="home folder"):
        local.resolve_folder("~")
    with pytest.raises(FolderError, match="data folder"):
        local.resolve_folder(str(settings.home / "workspaces"), aicorp_home=settings.home)
    with pytest.raises(FolderError, match="give a folder"):
        local.resolve_folder("  ")


def test_protected_folders_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "creds"
    (secret / "inner").mkdir(parents=True)
    monkeypatch.setattr(local, "_protected_roots", lambda: [secret])
    with pytest.raises(FolderError, match="protected"):
        local.resolve_folder(str(secret / "inner"))
    assert local.resolve_folder(str(tmp_path)) == tmp_path.resolve()


def test_real_protected_list_covers_credentials() -> None:
    roots = {p.as_posix() for p in _REAL_PROTECTED()}
    home = Path.home().as_posix()
    assert f"{home}/.ssh" in roots and f"{home}/.aws" in roots and f"{home}/AppData" in roots


def test_new_project_root_is_a_fresh_slug_folder(tmp_path: Path) -> None:
    parent = tmp_path / "projects"
    parent.mkdir()
    first = local.new_project_root(parent, "Build a Todo CLI!")
    assert first == parent / "build-a-todo-cli"
    first.mkdir()
    assert local.new_project_root(parent, "Build a Todo CLI!") == parent / "build-a-todo-cli-2"


def test_check_existing_folder_summarizes_it(tmp_path: Path, settings: Settings) -> None:
    repo = _owner_repo(tmp_path / "mine")
    (repo / "draft.py").write_text("x = 1\n", encoding="utf-8")  # uncommitted
    (repo / "node_modules" / "big").mkdir(parents=True)
    (repo / "node_modules" / "big" / "a.js").write_text("", encoding="utf-8")
    info = local.check_choice(FolderChoice(mode="existing", path=str(repo)), goal="g",
                              aicorp_home=settings.home)
    s = info["summary"]
    assert s["files"] == 3  # node_modules is not counted
    assert "Python" in s["stack"]
    assert s["git"]["repo"] and s["git"]["branch"] == "trunk"
    assert s["git"]["uncommitted"] == 2  # draft.py and the untracked node_modules/
    assert info["needs_init"] is False


def test_subfolder_of_a_repo_is_refused(tmp_path: Path, settings: Settings) -> None:
    repo = _owner_repo(tmp_path / "mine")
    (repo / "sub").mkdir()
    with pytest.raises(FolderError, match="subfolder"):
        local.check_choice(FolderChoice(mode="existing", path=str(repo / "sub")), goal="g",
                           aicorp_home=settings.home)


def test_secret_names() -> None:
    for name in (".env", ".env.local", "id_rsa", "server.pem", "credentials.json"):
        assert local.is_secret_name(name), name
    for name in (".env.example", "app.py", "README.md"):
        assert not local.is_secret_name(name), name


# ---------------------------------------------------------------- "new folder" projects


def test_new_folder_project_writes_into_the_chosen_folder(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path, settings: Settings) -> None:
    client, ctl = api
    parent = tmp_path / "my projects"
    parent.mkdir()
    run_id = _run(client, ctl, {"mode": "new", "path": str(parent)})
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "finished"
    made = [p for p in parent.iterdir() if p.is_dir()]
    assert len(made) == 1
    root = made[0]
    assert (root / "todo.py").is_file()
    assert not (root / ".git").exists()  # the run's git dir stays in AI Corp's home
    assert not (settings.workspaces_dir / run_id).exists()

    files = client.get(f"/api/runs/{run_id}/files").json()
    assert files["mode"] == "new" and Path(files["root"]) == root
    assert "todo.py" in {f["path"] for f in files["files"]}

    changed = _events(client, run_id, "workspace.changed")
    assert changed, "file activity is emitted for each commit"
    created = {c["path"] for e in changed for c in e["payload"]["changes"]
               if c["action"] == "created"}
    assert "todo.py" in created
    agents = {a.id: a.name for a in ctl.services.store.list_agents(run_id)}
    by_agent = [e for e in changed if e["actor_id"] != "system"]
    assert by_agent, "commits made by an agent name that agent"
    for e in by_agent:
        assert agents[e["actor_id"]] == e["payload"]["by"]


def test_bad_folder_is_400_and_no_run_starts(api: tuple[TestClient, ThreadRunController],
                                             tmp_path: Path) -> None:
    client, _ = api
    before = client.get("/api/runs").json()
    r = client.post("/api/runs", json={"goal": "g", "folder": {
        "mode": "new", "path": str(tmp_path / "missing")}})
    assert r.status_code == 400 and "does not exist" in r.json()["detail"]
    assert client.get("/api/runs").json() == before


# ---------------------------------------------------------------- "existing folder" projects


def test_existing_folder_comes_back_as_a_branch(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path) -> None:
    client, ctl = api
    repo = _owner_repo(tmp_path / "mine")
    (repo / "draft.py").write_text("uncommitted\n", encoding="utf-8")
    owner_head = _git(repo, "rev-parse", "HEAD").strip()

    run_id = _run(client, ctl, {"mode": "existing", "path": str(repo)})
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "finished"

    # The owner's checkout is untouched: same branch, same HEAD, their draft still there.
    assert _git(repo, "symbolic-ref", "--short", "HEAD").strip() == "trunk"
    assert _git(repo, "rev-parse", "HEAD").strip() == owner_head
    assert (repo / "draft.py").read_text(encoding="utf-8") == "uncommitted\n"
    assert not (repo / "todo.py").exists()

    back = _events(client, run_id, "workspace.handed_back")
    assert len(back) == 1
    branch = back[0]["payload"]["branch"]
    assert branch.startswith("aicorp/")
    # The branch starts from the owner's commit and adds the team's work.
    assert _git(repo, "merge-base", "--is-ancestor", owner_head, branch) == ""
    listed = _git(repo, "ls-tree", "-r", "--name-only", branch).split()
    assert {"notes.md", "todo.py"} <= set(listed)

    files = client.get(f"/api/runs/{run_id}/files").json()
    assert files["mode"] == "existing" and files["branch"] == branch
    assert Path(files["source"]) == repo.resolve()

    # Handing back again with nothing new reports it unchanged.
    r = client.post(f"/api/runs/{run_id}/handback", json={})
    assert r.status_code == 200 and r.json().get("unchanged") is True


def test_existing_folder_without_git_needs_consent(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path) -> None:
    client, ctl = api
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (plain / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
    r = client.post("/api/runs", json={"goal": "g", "folder": {
        "mode": "existing", "path": str(plain)}})
    assert r.status_code == 400 and "git init" in r.json()["detail"]
    assert not (plain / ".git").exists()

    run_id = _run(client, ctl, {"mode": "existing", "path": str(plain), "init_git": True})
    assert (plain / ".git").is_dir()
    snapshot = _git(plain, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "app.py" in snapshot and ".env" not in snapshot  # secrets are never committed
    files = {f["path"] for f in client.get(f"/api/runs/{run_id}/files").json()["files"]}
    assert "app.py" in files and ".env" not in files  # nor copied to the team


def test_handback_for_a_default_project_is_skipped(
        api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    r = client.post("/api/runs", json={"goal": DEMO_GOAL})
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    body = client.post(f"/api/runs/{run_id}/handback", json={}).json()
    assert "skipped" in body
    files = client.get(f"/api/runs/{run_id}/files").json()
    assert files["mode"] == "default"


# ---------------------------------------------------------------- the workspace sandbox


def test_agent_paths_cannot_leave_the_chosen_folder(tmp_path: Path, settings: Settings) -> None:
    from aicorp.errors import ToolDenied
    from aicorp.workspace.manager import WorkspaceManager

    parent = tmp_path / "p"
    parent.mkdir()
    rec = local.FolderRecord(mode="new", root=str(parent / "proj"))
    (parent / "proj").mkdir()
    local.save_record(settings.home, "RUN1", rec)
    ws = WorkspaceManager(settings).create("RUN1")
    assert ws.root == parent / "proj"
    for bad in ("../outside.txt", "/etc/passwd", "C:/x", ".git/config"):
        with pytest.raises(ToolDenied):
            ws.resolve(bad)
    ws.write_text("ok.txt", "fine")
    assert (parent / "proj" / "ok.txt").is_file()


# ---------------------------------------------------------------- prefs and local-only routes


def test_prefs_round_trip(api: tuple[TestClient, ThreadRunController], tmp_path: Path) -> None:
    client, _ = api
    tmp_path = tmp_path / "work"
    tmp_path.mkdir()
    assert client.get("/api/folders/prefs").json() == {
        "default_parent": "", "delete_policy": "approval", "dry_run_first": False}
    r = client.put("/api/folders/prefs", json={"default_parent": str(tmp_path),
                                               "delete_policy": "allow", "dry_run_first": True})
    assert r.status_code == 200
    prefs = client.get("/api/folders/prefs").json()
    assert prefs["default_parent"] == str(tmp_path.resolve())
    assert prefs["delete_policy"] == "allow" and prefs["dry_run_first"] is True
    r = client.put("/api/folders/prefs", json={"default_parent": str(tmp_path / "nope")})
    assert r.status_code == 400


def test_check_route(api: tuple[TestClient, ThreadRunController], tmp_path: Path) -> None:
    client, _ = api
    tmp_path = tmp_path / "work"
    tmp_path.mkdir()
    r = client.post("/api/folders/check", json={"mode": "new", "path": str(tmp_path),
                                                "goal": "Make a game"})
    assert r.status_code == 200
    assert Path(r.json()["root"]) == tmp_path.resolve() / "make-a-game"
    assert not (tmp_path / "make-a-game").exists()  # checking changes nothing


def test_dialog_and_open_refused_off_loopback() -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from aicorp.api import folders

    for host, ok in (("127.0.0.1", True), ("0.0.0.0", False), ("192.168.1.5", False)):
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(bind_host=host)))
        if ok:
            folders._require_local(req)  # type: ignore[arg-type]
        else:
            with pytest.raises(HTTPException) as exc:
                folders._require_local(req)  # type: ignore[arg-type]
            assert exc.value.status_code == 403


def test_pick_route_on_loopback_uses_the_dialog(api: tuple[TestClient, ThreadRunController],
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = api
    monkeypatch.setattr(local, "pick_folder", lambda start="", **k: "D:/chosen")
    assert client.post("/api/folders/pick", json={}).json() == {"path": "D:/chosen"}


# ---------------------------------------------------------------- CLI


def test_cli_folder_choice(tmp_path: Path, settings: Settings,
                           capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from aicorp.cli import _folder_choice

    def ns(**kw: Any) -> argparse.Namespace:
        base = {"goal": "Build a thing", "folder": None, "existing": False, "init_git": False,
                "yes": True}
        return argparse.Namespace(**{**base, **kw})

    tmp_path = tmp_path / "work"
    tmp_path.mkdir()
    assert _folder_choice(ns(), settings) is None
    assert _folder_choice(ns(existing=True), settings) == "cancel"
    got = _folder_choice(ns(folder=str(tmp_path)), settings)
    assert got == {"mode": "new", "path": str(tmp_path), "init_git": False}
    assert "build-a-thing" in capsys.readouterr().out
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _folder_choice(ns(folder=str(plain), existing=True), settings) == "cancel"
    assert "--init-git" in capsys.readouterr().err
    got = _folder_choice(ns(folder=str(plain), existing=True, init_git=True), settings)
    assert got["mode"] == "existing" and got["init_git"] is True


# ---------------------------------------------------------------- deletes need the owner's OK


def _gated_ws(settings: Settings, tmp_path: Path, run_id: str, policy: str = "approval",
              held: list[tuple[str, list[str], str]] | None = None) -> Any:
    from aicorp.workspace.manager import WorkspaceManager

    root = tmp_path / f"proj-{run_id}"
    root.mkdir()
    local.save_record(settings.home, run_id, local.FolderRecord(
        mode="new", root=str(root), delete_policy=policy))  # type: ignore[arg-type]
    mgr = WorkspaceManager(settings)
    if held is not None:
        mgr.on_delete_held = lambda r, paths, author: held.append((r, paths, author))
    ws = mgr.create(run_id)
    ws.write_text("keep.py", "x = 1\n")
    ws.write_text("sub/old.py", "y = 2\n")
    assert ws.commit("first", author="Ada")
    return ws


def test_a_deleted_file_is_put_back_and_the_owner_asked(tmp_path: Path,
                                                        settings: Settings) -> None:
    held: list[tuple[str, list[str], str]] = []
    ws = _gated_ws(settings, tmp_path, "RUNDEL", held=held)
    first = ws.head_sha()
    (ws.root / "sub" / "old.py").unlink()
    ws.write_text("new.py", "z = 3\n")
    (ws.root / "new.py").unlink()  # never committed: deleting it needs nobody's OK
    assert ws.commit("Ada: turn", author="Ada") is None  # nothing left to commit
    assert (ws.root / "sub" / "old.py").read_text(encoding="utf-8") == "y = 2\n"
    assert ws.head_sha() == first
    assert held == [("RUNDEL", ["sub/old.py"], "Ada")]

    # hold_deletes (the shell tool's check) does the same between commits.
    (ws.root / "keep.py").unlink()
    assert ws.hold_deletes("Bob") == ["keep.py"]
    assert (ws.root / "keep.py").is_file()

    # The owner approves: the file goes, and only that is committed, by "owner".
    ws.write_text("wip.py", "unfinished\n")  # an agent's uncommitted work stays out of it
    sha = ws.remove_paths(["sub/old.py"], message="approved", author="owner")
    assert sha and not (ws.root / "sub" / "old.py").exists()
    from aicorp.workspace.manager import _git

    assert _git(ws.root, ws.git_dir, "show", "--name-status", "--format=%an", sha).split() == [
        "owner", "D", "sub/old.py"]
    assert ws.commit("next", author="Ada")  # wip.py now; the approved delete stays done
    assert not (ws.root / "sub" / "old.py").exists()


def test_allow_policy_and_default_folder_do_not_gate(tmp_path: Path,
                                                     settings: Settings) -> None:
    from aicorp.workspace.manager import WorkspaceManager

    ws = _gated_ws(settings, tmp_path, "RUNALLOW", policy="allow")
    (ws.root / "keep.py").unlink()
    assert ws.commit("Ada: turn", author="Ada")
    assert not (ws.root / "keep.py").exists()

    plain = WorkspaceManager(settings).create("RUNPLAIN")  # AI Corp's own folder
    plain.write_text("a.py", "1\n")
    plain.commit("first", author="Ada")
    (plain.root / "a.py").unlink()
    assert plain.commit("Ada: turn", author="Ada") and not (plain.root / "a.py").exists()


def test_gated_tree_for_a_push_keeps_the_file(tmp_path: Path, settings: Settings) -> None:
    ws = _gated_ws(settings, tmp_path, "RUNTREE")
    (ws.root / "keep.py").unlink()
    tree = ws.tree_sha()
    assert "keep.py" in {p for p, _ in ws.tree_blobs(tree)}


def test_owner_decides_deletes_end_to_end(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path) -> None:
    from aicorp.tools.base import ToolContext
    from aicorp.tools.shell import RUN_SHELL, RunShellArgs

    client, ctl = api
    parent = tmp_path / "projects"
    parent.mkdir()
    run_id = _run(client, ctl, {"mode": "new", "path": str(parent)})
    files = client.get(f"/api/runs/{run_id}/files").json()
    assert files["delete_policy"] == "approval" and files["pending_deletes"] == []
    root = Path(files["root"])

    agent = ctl.services.store.list_agents(run_id)[-1]
    ctx = ToolContext(services=ctl.services, run_id=run_id, agent=agent)
    out = RUN_SHELL.handler(ctx, RunShellArgs(cmd='python -c "import os; os.remove(\'todo.py\')"'))
    assert "not deleted" in out and "todo.py" in out
    assert (root / "todo.py").is_file()

    held = _events(client, run_id, "workspace.delete_held")
    assert held and held[-1]["payload"]["paths"] == ["todo.py"]
    assert held[-1]["actor_id"] == agent.id
    waiting = client.get(f"/api/runs/{run_id}/files").json()["pending_deletes"]
    assert [d["path"] for d in waiting] == ["todo.py"]

    r = client.post(f"/api/runs/{run_id}/deletes", json={"paths": ["todo.py"], "approve": False})
    assert r.status_code == 200 and r.json()["decision"] == "kept"
    assert (root / "todo.py").is_file()
    assert client.get(f"/api/runs/{run_id}/files").json()["pending_deletes"] == []
    r = client.post(f"/api/runs/{run_id}/deletes", json={"approve": True})
    assert r.status_code == 400  # nothing waiting

    (root / "todo.py").unlink()
    assert ctl.services.workspaces.get(run_id).commit("turn", author=agent.name) is None
    r = client.post(f"/api/runs/{run_id}/deletes", json={"approve": True})
    assert r.status_code == 200 and r.json()["paths"] == ["todo.py"]
    assert not (root / "todo.py").exists()
    decided = _events(client, run_id, "workspace.delete_decided")
    assert [e["payload"]["decision"] for e in decided] == ["kept", "approved"]
    gone = [c for e in _events(client, run_id, "workspace.changed")
            for c in e["payload"]["changes"] if c["action"] == "deleted"]
    assert {"action": "deleted", "path": "todo.py"} in gone


# ---------------------------------------------------------------- dry run


def test_dry_run_new_folder_writes_only_on_apply(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path, settings: Settings) -> None:
    client, ctl = api
    parent = tmp_path / "projects"
    parent.mkdir()
    run_id = _run(client, ctl, {"mode": "new", "path": str(parent), "dry_run": True})
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "finished"
    assert list(parent.iterdir()) == []  # nothing written to the owner's folder yet

    files = client.get(f"/api/runs/{run_id}/files").json()
    assert files["dry_run"] is True and files["applied"] == ""
    assert Path(files["root"]) == settings.workspaces_dir / run_id
    target = Path(files["target"])
    assert target.parent == parent.resolve()

    plan = client.get(f"/api/runs/{run_id}/planned").json()
    assert plan["applies"] and Path(plan["dest"]) == target
    assert {"action": "created", "path": "todo.py"} in plan["changes"]
    diff = client.get(f"/api/runs/{run_id}/files/diff", params={"path": "todo.py"}).json()
    assert diff["diff"].startswith("diff --git") and "\n+" in diff["diff"]

    r = client.post(f"/api/runs/{run_id}/apply", json={})
    assert r.status_code == 200, r.text
    assert (target / "todo.py").read_bytes() == (Path(files["root"]) / "todo.py").read_bytes()
    assert not (target / ".git").exists()
    applied = _events(client, run_id, "workspace.applied")
    assert len(applied) == 1 and applied[0]["payload"]["target"] == str(target)
    assert client.get(f"/api/runs/{run_id}/planned").json()["total"] == 0
    assert client.post(f"/api/runs/{run_id}/apply", json={}).json().get("unchanged") is True

    # An approved delete reaches the owner's folder with the next apply.
    ws = ctl.services.workspaces.get(run_id)
    ws.write_text("extra.txt", "x\n")
    ws.commit("more", author="Ada")
    client.post(f"/api/runs/{run_id}/apply", json={})
    assert (target / "extra.txt").is_file()
    (ws.root / "extra.txt").unlink()
    ws.commit("turn", author="Ada")
    client.post(f"/api/runs/{run_id}/deletes", json={"approve": True})
    plan = client.get(f"/api/runs/{run_id}/planned").json()
    assert plan["changes"] == [{"action": "deleted", "path": "extra.txt"}]
    client.post(f"/api/runs/{run_id}/apply", json={})
    assert not (target / "extra.txt").exists() and (target / "todo.py").is_file()


def test_dry_run_existing_folder_waits_for_apply(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path) -> None:
    client, ctl = api
    repo = _owner_repo(tmp_path / "mine")
    run_id = _run(client, ctl, {"mode": "existing", "path": str(repo), "dry_run": True})
    assert _events(client, run_id, "workspace.handed_back") == []
    assert "aicorp/" not in _git(repo, "branch", "--list")
    plan = client.get(f"/api/runs/{run_id}/planned").json()
    assert {"action": "created", "path": "todo.py"} in plan["changes"]
    r = client.post(f"/api/runs/{run_id}/apply", json={})
    assert r.status_code == 200 and r.json()["branch"].startswith("aicorp/")
    assert len(_events(client, run_id, "workspace.handed_back")) == 1
    assert client.get(f"/api/runs/{run_id}/planned").json()["total"] == 0


def test_prefs_set_the_defaults_of_a_new_project(
        api: tuple[TestClient, ThreadRunController], tmp_path: Path, settings: Settings) -> None:
    client, ctl = api
    parent = tmp_path / "projects"
    parent.mkdir()
    client.put("/api/folders/prefs", json={"delete_policy": "allow", "dry_run_first": True})
    run_id = _run(client, ctl, {"mode": "new", "path": str(parent)})
    rec = local.load_record(settings.home, run_id)
    assert rec is not None and rec.dry_run and rec.delete_policy == "allow"
    run_id = _run(client, ctl, {"mode": "new", "path": str(parent), "dry_run": False,
                                "delete_policy": "approval"})
    rec = local.load_record(settings.home, run_id)
    assert rec is not None and not rec.dry_run and rec.delete_policy == "approval"


def test_planned_for_a_default_project_does_not_apply(
        api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = client.post("/api/runs", json={"goal": DEMO_GOAL}).json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    assert client.get(f"/api/runs/{run_id}/planned").json()["applies"] is False
    assert "skipped" in client.post(f"/api/runs/{run_id}/apply", json={}).json()
    assert client.get(f"/api/runs/{run_id}/files/diff", params={"path": "x"}).status_code == 400


def test_cli_folder_command(tmp_path: Path, settings: Settings,
                            capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from aicorp.cli import _cmd_folder, _folder_choice
    from aicorp.cli import _offline_services as offline

    parent = tmp_path / "projects"
    parent.mkdir()
    ns = argparse.Namespace(goal="Build a thing", folder=str(parent), existing=False,
                            init_git=False, yes=True, dry_run=True, allow_deletes=True)
    assert _folder_choice(ns, settings) == {"mode": "new", "path": str(parent),
                                           "init_git": False, "dry_run": True,
                                           "delete_policy": "allow"}
    services = offline(settings)
    from aicorp.runtime.company import Company

    report = Company(services).start("Build a thing", folder={
        "mode": "new", "path": str(parent), "dry_run": True})
    run_id = report.run_id
    ws = services.workspaces.get(run_id)
    ws.write_text("a.txt", "1\n")
    ws.commit("w", author="Ada")
    capsys.readouterr()
    args = argparse.Namespace(run_id=run_id, apply=False, approve_deletes=None,
                              keep_deletes=None)
    assert _cmd_folder(args, settings) == 0
    out = capsys.readouterr().out
    assert "dry run" in out and "not yet applied" in out and "a.txt" in out
    args.apply = True
    assert _cmd_folder(args, settings) == 0
    assert "Applied " in capsys.readouterr().out and (parent / "build-a-thing" / "a.txt").is_file()
