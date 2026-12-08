"""Files attached to a new project's prompt (aicorp/attachments.py, api/attachments.py)."""

from __future__ import annotations

import base64
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aicorp import attachments as att
from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.workspace.manager import run_root

WAIT_S = 60.0


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture
def api(settings: Settings) -> Iterator[tuple[TestClient, ThreadRunController]]:
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl


# ---------------------------------------------------------------- the module


@pytest.mark.parametrize(("raw", "clean"), [
    ("notes.txt", "notes.txt"),
    ("C:\\Users\\me\\Desktop\\spec.md", "spec.md"),
    ("../../etc/passwd", "passwd"),
    ('a<b>:c"d|e?f*.csv', "a_b__c_d_e_f_.csv"),
    ("CON.txt", "_CON.txt"),
    ("  trailing. ", "trailing"),
])
def test_safe_name(raw: str, clean: str) -> None:
    assert att.safe_name(raw) == clean


@pytest.mark.parametrize("raw", ["", "/", "..", " . "])
def test_safe_name_refuses_empty(raw: str) -> None:
    with pytest.raises(att.AttachmentError):
        att.safe_name(raw)


def test_save_place_and_note(tmp_path: Path) -> None:
    home = tmp_path / "home"
    a = att.save(home, "spec.md", b"# spec")
    b = att.save(home, "spec.md", b"# second spec")  # same name: both kept
    c = att.save(home, "logo.png", b"\x89PNG\x00\x01")
    root = tmp_path / "project"
    (root / "attachments").mkdir(parents=True)
    (root / "attachments" / "logo.png").write_bytes(b"already there")
    paths = att.place(home, [a["id"], b["id"], c["id"]], root)
    assert paths == ["attachments/spec.md", "attachments/spec (2).md",
                     "attachments/logo (2).png"]
    assert (root / "attachments" / "spec (2).md").read_bytes() == b"# second spec"
    assert (root / "attachments" / "logo.png").read_bytes() == b"already there"
    assert not any((home / att.DIR).iterdir())  # the waiting copies are gone
    note = att.goal_note(paths)
    assert "attachments/spec.md" in note and "attachments/logo (2).png" in note
    assert att.goal_note([]) == ""


def test_refuses_secrets_and_big_files(tmp_path: Path) -> None:
    with pytest.raises(att.AttachmentError, match="secrets file"):
        att.save(tmp_path, ".env", b"A=1")
    with pytest.raises(att.AttachmentError, match="secrets file"):
        att.save(tmp_path, "id_rsa", b"x")
    with pytest.raises(att.AttachmentError, match="secret"):
        att.save(tmp_path, "notes.txt", b"key: sk-ant-api03-" + b"a" * 90)
    with pytest.raises(att.AttachmentError, match="over"):
        att.save(tmp_path, "big.bin", b"\x00" * (att.MAX_BYTES + 1))
    assert att.save(tmp_path, ".env.example", b"A=")["name"] == ".env.example"


def test_unknown_ids_and_discard(tmp_path: Path) -> None:
    with pytest.raises(att.AttachmentError):
        att.validate(tmp_path, ["../../x"])
    with pytest.raises(att.AttachmentError, match="gone"):
        att.validate(tmp_path, ["01JABCDEFGHJKMNPQRSTVWXYZ0"])
    with pytest.raises(att.AttachmentError, match="at most"):
        att.validate(tmp_path, ["x"] * (att.MAX_FILES + 1))
    saved = att.save(tmp_path, "a.txt", b"a")
    assert att.discard(tmp_path, str(saved["id"])) is True
    assert att.discard(tmp_path, str(saved["id"])) is False


def test_prune_removes_stale(tmp_path: Path) -> None:
    saved = att.save(tmp_path, "old.txt", b"x")
    d = tmp_path / att.DIR / str(saved["id"])
    old = d.stat().st_mtime - att.STALE_S - 10
    os.utime(d, (old, old))
    att.prune(tmp_path)
    assert not d.exists()


# ---------------------------------------------------------------- the API


def test_upload_and_remove_routes(api: tuple[TestClient, ThreadRunController]) -> None:
    client, _ = api
    r = client.post("/api/attachments", json={"name": "data.csv", "data_b64": _b64(b"a,b\n1,2\n")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "data.csv" and body["size"] == 8
    r = client.request("DELETE", f"/api/attachments/{body['id']}", json={})
    assert r.json() == {"removed": True}
    assert client.post("/api/attachments",
                       json={"name": "x.txt", "data_b64": "not base64!"}).status_code == 400
    r = client.post("/api/attachments", json={"name": ".env", "data_b64": _b64(b"A=1")})
    assert r.status_code == 400 and "secrets file" in r.json()["detail"]


def test_start_with_a_gone_attachment_is_refused(api: tuple[TestClient, ThreadRunController]
                                                 ) -> None:
    client, _ = api
    r = client.post("/api/runs", json={"goal": DEMO_GOAL,
                                       "attachments": ["01JABCDEFGHJKMNPQRSTVWXYZ0"]})
    assert r.status_code == 400 and "gone" in r.json()["detail"]
    assert client.get("/api/runs").json() == []


def test_run_gets_the_files(api: tuple[TestClient, ThreadRunController],
                            settings: Settings) -> None:
    client, ctl = api
    ids = [client.post("/api/attachments", json={"name": n, "data_b64": _b64(d)}).json()["id"]
           for n, d in [("brief.md", b"# The brief\n"), ("logo.png", b"\x89PNG\x00")]]
    r = client.post("/api/runs", json={"goal": DEMO_GOAL, "attachments": ids})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    goal = client.get(f"/api/runs/{run_id}").json()["goal"]
    assert goal.startswith(DEMO_GOAL)
    assert "attachments/brief.md" in goal and "attachments/logo.png" in goal
    root = run_root(settings, run_id)
    assert (root / "attachments" / "brief.md").read_bytes() == b"# The brief\n"
    assert (root / "attachments" / "logo.png").read_bytes() == b"\x89PNG\x00"
    git_dir = settings.home / "git" / run_id
    log = subprocess.run(["git", "--git-dir", str(git_dir), "--work-tree", str(root), "log",
                          "--format=%s", "--name-only"], capture_output=True, text=True,
                         check=True).stdout
    assert "the owner's attached files" in log and "attachments/brief.md" in log
    assert not any((settings.home / att.DIR).iterdir())
