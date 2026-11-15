"""Workspace file tools: read_file, write_file, list_files. Part C 2.6.

Paths are workspace-relative; Workspace.resolve blocks traversal. write_file records an
artifact (store emits artifact.written).

V2 (S3 Collaboration): read_file also takes an artifact id (a ULID, as returned by
write_file and carried in memo artifact_refs). It reads the CURRENT content of that
artifact's path. An id-shaped argument that is not an artifact of this run is denied,
unless a workspace file with exactly that name exists.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from aicorp.errors import NotFound, ToolDenied
from aicorp.models.run import Artifact
from aicorp.tools.base import ToolContext, ToolSpec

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
    ws = ctx.services.workspaces.get(ctx.run_id)
    path = args.path.strip()
    if _ULID_RE.match(path):
        art_path = _artifact_path(ctx, path)
        if art_path is not None:
            path = art_path
        elif not ws.resolve(path).is_file():
            raise ToolDenied(f"unknown artifact id {args.path!r}")
    return ws.read_text(path, max_chars=ctx.services.settings.shell_output_cap_chars)


def _write_file(ctx: ToolContext, args: WriteFileArgs) -> str:
    ws = ctx.services.workspaces.get(ctx.run_id)
    rel = ws.relpath(args.path)
    sha = ws.write_text(rel, args.content)
    art = ctx.services.store.record_artifact(
        Artifact(run_id=ctx.run_id, path=rel, sha256=sha, author_id=ctx.agent.id)
    )
    return f"wrote {rel} (artifact {art.id})"


def _list_files(ctx: ToolContext, args: ListFilesArgs) -> str:
    files = ctx.services.workspaces.get(ctx.run_id).list_files()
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
