"""Workspace file tools: read_file, write_file, list_files. Part C 2.6.

Paths are workspace-relative; Workspace.resolve blocks traversal. write_file records an
artifact (store emits artifact.written).
V5 (S4): write_file is idempotent: writing the content a path already holds (and whose
latest artifact has that sha256) is a no-op that returns the existing artifact id.

V2 (S3 Collaboration): read_file also takes an artifact id (a ULID, as returned by
write_file and carried in memo artifact_refs). It reads the CURRENT content of that
artifact's path. An id-shaped argument that is not an artifact of this run is denied,
unless a workspace file with exactly that name exists.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from aicorp.runtime import factory as _factory
from aicorp.errors import NotFound, ToolDenied
from aicorp.models.run import Artifact
from aicorp.tools.base import ToolContext, ToolSpec

if TYPE_CHECKING:
    from aicorp.workspace.manager import Workspace

_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{26}$")


class ReadFileArgs(BaseModel):
    path: str = Field(
        description="Workspace-relative path, e.g. 'src/app.py', or an artifact id."
    )


class WriteFileArgs(BaseModel):
    path: str = Field(description="Workspace-relative path, e.g. 'src/app.py'.")
    content: str = Field(description="Full new file content (UTF-8).")


class ListFilesArgs(BaseModel):
    pass


def _artifact_path(ctx: ToolContext, artifact_id: str) -> str | None:
    """Path of an artifact of this run, or None."""
    try:
        art = ctx.services.store.get_artifact(artifact_id.upper())
    except NotFound:
        return None
    return art.path if art.run_id == ctx.run_id else None


def _read_file(ctx: ToolContext, args: ReadFileArgs) -> str:
    ws = _factory.workspace_for(ctx.services, ctx.run_id, ctx.agent.id)
    path = args.path.strip()
    if _ULID_RE.match(path):
        art_path = _artifact_path(ctx, path)
        if art_path is not None:
            path = art_path
        elif not ws.resolve(path).is_file():
            raise ToolDenied(f"unknown artifact id {args.path!r}")
    return ws.read_text(path, max_chars=ctx.services.settings.shell_output_cap_chars)


def _unchanged_artifact(ctx: ToolContext, ws: Workspace, rel: str, content: str) -> Artifact | None:
    """V5 (S4, idempotency): the latest artifact of `rel` when the file on disk already
    holds exactly `content` and that artifact recorded the same sha256, else None. A step
    replayed after a crash then writes nothing and emits no second artifact.written."""
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    latest = None
    for art in ctx.services.store.list_artifacts(ctx.run_id):  # creation order
        if art.path == rel:
            latest = art
    if latest is None or latest.sha256 != sha:
        return None
    try:
        path = ws.resolve(rel)
        on_disk = path.read_bytes() if path.is_file() else None
    except OSError:
        return None
    if on_disk is None or hashlib.sha256(on_disk).hexdigest() != sha:
        return None
    return latest


def _write_file(ctx: ToolContext, args: WriteFileArgs) -> str:
    ws = _factory.workspace_for(ctx.services, ctx.run_id, ctx.agent.id)
    rel = ws.relpath(args.path)
    same = _unchanged_artifact(ctx, ws, rel, args.content)
    if same is not None:
        return f"wrote {rel} (artifact {same.id})"
    sha = ws.write_text(rel, args.content)
    art = ctx.services.store.record_artifact(
        Artifact(run_id=ctx.run_id, path=rel, sha256=sha, author_id=ctx.agent.id)
    )
    return f"wrote {rel} (artifact {art.id})"


def _list_files(ctx: ToolContext, args: ListFilesArgs) -> str:
    files = _factory.workspace_for(ctx.services, ctx.run_id, ctx.agent.id).list_files()
    return "\n".join(files) if files else "(workspace is empty)"


READ_FILE = ToolSpec(
    name="read_file",
    description="Read a text file from the shared workspace, by path or by artifact id.",
    args_model=ReadFileArgs,
    handler=_read_file,
)
WRITE_FILE = ToolSpec(
    name="write_file",
    description="Create or overwrite a file in the shared workspace. Returns the artifact id.",
    args_model=WriteFileArgs,
    handler=_write_file,
)
LIST_FILES = ToolSpec(
    name="list_files",
    description="List all files in the shared workspace.",
    args_model=ListFilesArgs,
    handler=_list_files,
)
