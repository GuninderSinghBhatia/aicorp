"""Attachment routes: files the owner attaches to a new project (aicorp/attachments.py).

POST   /api/attachments        {"name", "data_b64"} -> {"id", "name", "size"}
DELETE /api/attachments/{id}   the owner removed it from the prompt -> {"removed"}

The body is JSON like every other write (the request guard refuses anything else), so the
file's bytes travel as base64. The browser read them from a file the owner picked.
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from aicorp import attachments as att

router = APIRouter()

# base64 grows data by 4/3; a little room for padding.
_MAX_B64 = (att.MAX_BYTES * 4) // 3 + 8


class UploadRequest(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    data_b64: str = Field(max_length=_MAX_B64)


def _home(request: Request) -> Path:
    return Path(request.app.state.settings.home)


@router.post("/api/attachments")
async def upload(req: UploadRequest, request: Request) -> dict[str, Any]:
    try:
        data = base64.b64decode(req.data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "the file did not arrive whole (bad base64)") from None
    try:
        return await run_in_threadpool(att.save, _home(request), req.name, data)
    except att.AttachmentError as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/api/attachments/{att_id}")
def remove(att_id: str, request: Request) -> dict[str, bool]:
    return {"removed": att.discard(_home(request), att_id)}
