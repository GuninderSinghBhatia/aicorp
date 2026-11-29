"""Claude account routes (connect the owner's Claude Console account).

GET    /api/account            status (masked key hint only), models and effort per role
POST   /api/account/key        {"key": "sk-ant-api..."} -> stored in the OS keyring
DELETE /api/account/key        forget the stored key
POST   /api/account/test       one tiny Claude Haiku 5.5 call: latency and cost
PUT    /api/account/models     {"role_models": {...}, "role_effort": {...}}

The key is never echoed back. Off loopback the server already requires the API token
for every request (security/auth.py), so a key can only be posted by the owner.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from aicorp import account, credentials

router = APIRouter()


class KeyRequest(BaseModel):
    key: str = Field(min_length=1, max_length=400)


class ModelsRequest(BaseModel):
    role_models: dict[str, str] | None = None
    role_effort: dict[str, str] | None = None


def _settings(request: Request) -> Any:
    return request.app.state.settings


def _fake(request: Request) -> bool:
    return bool(getattr(request.app.state, "fake", False))


@router.get("/api/account")
async def get_account(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(account.describe, _settings(request), fake=_fake(request))


@router.post("/api/account/key")
async def set_key(req: KeyRequest, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    try:
        method = await run_in_threadpool(credentials.save_key, settings.home, req.key)
    except credentials.CredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    out = await run_in_threadpool(account.describe, settings, fake=_fake(request))
    return {**out, "saved_to": method}


@router.delete("/api/account/key")
async def clear_key(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    removed = await run_in_threadpool(credentials.clear_key, settings.home)
    out = await run_in_threadpool(account.describe, settings, fake=_fake(request))
    return {**out, "removed": removed}


@router.post("/api/account/test")
async def test(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(account.test_connection, _settings(request))


@router.put("/api/account/models")
async def put_models(req: ModelsRequest, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    try:
        await run_in_threadpool(account.set_models, settings, req.role_models,
                                req.role_effort)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return await run_in_threadpool(account.describe, settings, fake=_fake(request))
