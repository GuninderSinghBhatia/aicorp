"""Folder routes: where a project works on the owner's PC (docs/local-workspace.md).

POST /api/folders/check           {"mode", "path", "goal"} -> the resolved folder; for an
                                  existing folder its summary (files, stack, git status)
POST /api/folders/pick            {"start"?} -> {"path"} from the native "Select folder"
                                  dialog ("" = cancelled). Loopback servers only.
GET  /api/folders/prefs           {"default_parent", "delete_policy", "dry_run_first"}
PUT  /api/folders/prefs           the same ("" clears the parent; checked like any folder)
GET  /api/runs/{id}/files         the run's folder: absolute root, mode, file tree, deletes
                                  waiting for the owner, dry run state, and for an existing
                                  folder the owner's repo and the hand-back branch
POST /api/runs/{id}/folder/open   {"app": "files" | "vscode", "target": false}: open the
                                  run's folder on this PC (an existing folder: the owner's
                                  folder; target: a dry run's applied folder). Loopback.
POST /api/runs/{id}/handback      existing folder: put the work so far into the owner's
                                  repo as the branch aicorp/<task> now (also done at run end,
                                  except for a dry run)
POST /api/runs/{id}/deletes       {"paths": [...] | null (all), "approve": bool}: the owner's
                                  answer to deletes waiting for approval
GET  /api/runs/{id}/planned       what applying now would change (dry runs, existing folders)
GET  /api/runs/{id}/files/diff    ?path=: one file's diff against the last applied state
POST /api/runs/{id}/apply         write the work into the owner's folder (dry run) or hand
                                  it back as the branch (existing folder)

The dialog and "open" act on the computer running AI Corp, so they are refused when the
server is reachable from other computers (the owner there is not at this PC).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from aicorp.workspace import local
from aicorp.workspace.local import FolderChoice, FolderError

router = APIRouter()


class CheckRequest(FolderChoice):
    goal: str = Field(default="", max_length=4000)


class PickRequest(BaseModel):
    start: str = Field(default="", max_length=1000)


class PrefsRequest(BaseModel):
    default_parent: str = Field(default="", max_length=1000)
    delete_policy: local.DeletePolicy = "approval"
    dry_run_first: bool = False


class OpenRequest(BaseModel):
    app: Literal["files", "vscode"] = "files"
    target: bool = False


class DeletesRequest(BaseModel):
    paths: list[str] | None = Field(default=None, max_length=5000)  # None = all waiting
    approve: bool  # required: an empty body never deletes


def _settings(request: Request) -> Any:
    return request.app.state.settings


def _require_local(request: Request) -> None:
    from aicorp.security.auth import is_loopback

    host = getattr(request.app.state, "bind_host", "127.0.0.1")
    if not is_loopback(str(host)):
        raise HTTPException(403, "only when AI Corp runs on this computer (loopback)")


def _bad(exc: FolderError) -> HTTPException:
    return HTTPException(400, str(exc))


@router.post("/api/folders/check")
async def check(req: CheckRequest, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    try:
        return await run_in_threadpool(local.check_choice, req, goal=req.goal,
                                       aicorp_home=Path(settings.home))
    except FolderError as exc:
        raise _bad(exc) from None


@router.post("/api/folders/pick")
async def pick(req: PickRequest, request: Request) -> dict[str, str]:
    _require_local(request)
    start = req.start or local.load_prefs(Path(_settings(request).home)).default_parent
    try:
        return {"path": await run_in_threadpool(local.pick_folder, start)}
    except FolderError as exc:
        raise _bad(exc) from None


@router.get("/api/folders/prefs")
def get_prefs(request: Request) -> dict[str, Any]:
    return local.load_prefs(Path(_settings(request).home)).model_dump()


@router.put("/api/folders/prefs")
def put_prefs(req: PrefsRequest, request: Request) -> dict[str, Any]:
    home = Path(_settings(request).home)
    parent = ""
    if req.default_parent.strip():
        try:
            parent = str(local.resolve_folder(req.default_parent, aicorp_home=home))
        except FolderError as exc:
            raise _bad(exc) from None
    prefs = local.Prefs(default_parent=parent, delete_policy=req.delete_policy,
                        dry_run_first=req.dry_run_first)
    local.save_prefs(home, prefs)
    return prefs.model_dump()


def _known(request: Request, run_id: str) -> None:
    request.app.state.store.get_run(run_id)  # NotFound -> 404


@router.get("/api/runs/{run_id}/files")
async def files(run_id: str, request: Request) -> dict[str, Any]:
    _known(request, run_id)
    settings = _settings(request)
    from aicorp.workspace.manager import run_root

    rec = local.load_record(Path(settings.home), run_id)
    root = run_root(settings, run_id)
    out: dict[str, Any] = {"root": str(root), "mode": rec.mode if rec else "default",
                           "exists": root.is_dir(),
                           "delete_policy": rec.delete_policy if rec else "allow",
                           "dry_run": bool(rec and rec.dry_run),
                           "pending_deletes": local.pending_deletes(Path(settings.home), run_id)}
    if rec is not None and rec.dry_run and rec.mode == "new":
        out.update(target=rec.target, applied=rec.applied)
    if rec is not None and rec.mode == "existing":
        out.update(source=rec.source, branch=rec.branch, base=rec.base,
                   base_branch=rec.base_branch, handed_back=rec.handed_back)
    if root.is_dir():
        out.update(await run_in_threadpool(local.tree, root))
    else:
        out.update(files=[], skipped=[], truncated=False)
    return out


@router.post("/api/runs/{run_id}/folder/open")
async def open_folder(run_id: str, req: OpenRequest, request: Request) -> dict[str, str]:
    _require_local(request)
    _known(request, run_id)
    settings = _settings(request)
    from aicorp.workspace.manager import run_root

    rec = local.load_record(Path(settings.home), run_id)
    if req.target and rec is not None and rec.target:
        path = Path(rec.target)
    elif rec is not None and rec.mode == "existing":
        path = Path(rec.source)
    else:
        path = run_root(settings, run_id)
    try:
        opened = await run_in_threadpool(local.open_folder, path, req.app)
    except FolderError as exc:
        raise _bad(exc) from None
    return {"opened": opened, "path": str(path)}


@router.post("/api/runs/{run_id}/handback")
async def handback(run_id: str, request: Request) -> dict[str, Any]:
    _known(request, run_id)
    try:
        return await run_in_threadpool(local.hand_back, _services(request), run_id,
                                       reason="owner asked")
    except FolderError as exc:
        raise _bad(exc) from None


def _services(request: Request) -> Any:
    return request.app.state.controller.services


@router.post("/api/runs/{run_id}/deletes")
async def deletes(run_id: str, req: DeletesRequest, request: Request) -> dict[str, Any]:
    _known(request, run_id)
    try:
        return await run_in_threadpool(local.decide_deletes, _services(request), run_id,
                                       req.paths, approve=req.approve)
    except FolderError as exc:
        raise _bad(exc) from None


@router.get("/api/runs/{run_id}/planned")
async def planned(run_id: str, request: Request) -> dict[str, Any]:
    _known(request, run_id)
    try:
        return await run_in_threadpool(local.planned, _services(request), run_id)
    except FolderError as exc:
        raise _bad(exc) from None


@router.get("/api/runs/{run_id}/files/diff")
async def file_diff(run_id: str, path: str, request: Request) -> dict[str, str]:
    _known(request, run_id)
    if not path or len(path) > 1000 or "\x00" in path:
        raise HTTPException(400, "give a file path")
    try:
        text = await run_in_threadpool(local.file_diff, _services(request), run_id, path)
    except FolderError as exc:
        raise _bad(exc) from None
    except RuntimeError:
        raise HTTPException(400, "no diff for that path") from None
    return {"path": path, "diff": text}


@router.post("/api/runs/{run_id}/apply")
async def apply(run_id: str, request: Request) -> dict[str, Any]:
    _known(request, run_id)
    try:
        return await run_in_threadpool(local.apply, _services(request), run_id)
    except FolderError as exc:
        raise _bad(exc) from None
