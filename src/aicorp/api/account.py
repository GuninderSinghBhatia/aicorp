"""Claude account routes (connect the owner's Claude Console account).

GET    /api/account            status (masked key hint only), models and effort per role
POST   /api/account/key        {"key": "sk-ant-api..."} -> stored in the OS keyring
DELETE /api/account/key        forget the stored key
POST   /api/account/test       one tiny Claude Haiku 5.5 call: latency and cost
PUT    /api/account/models     {"role_models": {...}, "role_effort": {...}}
POST   /api/account/chatgpt/start     -> {"url": OpenAI's sign-in page for the owner's browser}
GET    /auth/callback                 OpenAI's loopback redirect: finishes the sign-in (page)
POST   /api/account/chatgpt/sign-out  revoke and forget the ChatGPT tokens
POST   /api/account/claude-plan/refresh  re-read `claude auth status` (Claude plan, personal use)
POST   /api/account/claude-plan/test     one tiny turn on the Claude plan through `claude`

The key is never echoed back. Off loopback the server already requires the API token
for every request (security/auth.py), so a key can only be posted by the owner.
"""

from __future__ import annotations

from typing import Any

from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from aicorp import account, chatgpt, claude_plan, credentials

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


# ---- ChatGPT (Sign in with ChatGPT: plan usage for locally run apps)


@router.post("/api/account/chatgpt/start")
async def chatgpt_start(request: Request) -> dict[str, Any]:
    # OpenAI redirects back to http://127.0.0.1:<port>/auth/callback (only the port may vary),
    # so the office must be open on 127.0.0.1 for the browser to come back here.
    if request.url.hostname != "127.0.0.1":
        raise HTTPException(status_code=409, detail=(
            "to sign in with ChatGPT, open the office at http://127.0.0.1:"
            f"{request.url.port or 80}/ (not localhost or another address)"))
    redirect = f"http://127.0.0.1:{request.url.port or 80}{chatgpt.CALLBACK_PATH}"
    auth = chatgpt.auth_for(_settings(request).home)
    try:
        url = await run_in_threadpool(auth.start, redirect)
    except chatgpt.ChatGPTError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"url": url}


def _callback_page(title: str, text: str, ok: bool) -> HTMLResponse:
    colour = "#1c6a3b" if ok else "#8f1c25"
    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;background:#f6f1e4;color:#1d1b2f;display:grid;
place-items:center;min-height:100vh;margin:0}}main{{max-width:30rem;padding:24px;border:2px solid
#1d1b2f;background:#fff}}h1{{font-size:20px;color:{colour};margin:0 0 8px}}</style></head>
<body><main><h1>{escape(title)}</h1><p>{escape(text)}</p>
<p>You can close this tab and go back to the office.</p></main>
<script>try{{window.opener&&window.opener.postMessage({{aicorp:"chatgpt",ok:{str(ok).lower()}}},
location.origin)}}catch(e){{}}setTimeout(()=>{{try{{window.close()}}catch(e){{}}}},1500)</script>
</body></html>"""
    return HTMLResponse(body, status_code=200 if ok else 400)


@router.get(chatgpt.CALLBACK_PATH)
async def chatgpt_callback(request: Request) -> HTMLResponse:
    params = dict(request.query_params)
    auth = chatgpt.auth_for(_settings(request).home)
    try:
        st = await run_in_threadpool(auth.finish, params)
    except chatgpt.ChatGPTError as exc:
        return _callback_page("ChatGPT not connected", str(exc), ok=False)
    who = f" as {st['email']}" if st.get("email") else ""
    return _callback_page("ChatGPT connected", f"AI Corporation can now use your ChatGPT plan{who}.", ok=True)


@router.post("/api/account/chatgpt/sign-out")
async def chatgpt_sign_out(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    confirmed = await run_in_threadpool(chatgpt.auth_for(settings.home).sign_out)
    out = await run_in_threadpool(account.describe, settings, fake=_fake(request))
    return {**out, "revoked": confirmed}


# ---- Claude: "Sign in with Claude" runs Anthropic's own CLI login on this computer

LOCAL_NAMES = {"127.0.0.1", "localhost", "::1"}


@router.post("/api/account/claude/sign-in", status_code=202)
async def claude_sign_in(request: Request) -> dict[str, Any]:
    # the sign-in page opens in the browser of the machine running the server
    if (request.url.hostname or "") not in LOCAL_NAMES:
        raise HTTPException(status_code=409, detail=(
            "Sign in with Claude opens Anthropic's page on the computer running AI Corp: "
            "use it from this computer, or paste a Console API key instead"))
    try:
        started = await run_in_threadpool(account.claude_sign_in)
    except credentials.CredentialError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"started": started}


# ---- Claude plan (personal use): the owner's own Claude Code sign-in on this computer.
# AI Corp never signs in itself: the owner runs `claude auth login` in a terminal.


@router.post("/api/account/claude-plan/refresh")
async def claude_plan_refresh(request: Request) -> dict[str, Any]:
    """Ask `claude auth status` again now (after the owner signed in or out)."""
    await run_in_threadpool(claude_plan.forget_status)
    return await run_in_threadpool(account.describe, _settings(request), fake=_fake(request))


@router.post("/api/account/claude-plan/test")
async def claude_plan_test(request: Request) -> dict[str, Any]:
    if (request.url.hostname or "") not in LOCAL_NAMES:
        raise HTTPException(status_code=409, detail=(
            "your Claude plan is for your own use on this computer: open the office at "
            "http://127.0.0.1 to use it"))
    return await run_in_threadpool(account.test_claude_plan, _settings(request))


@router.post("/api/account/claude/sign-out")
async def claude_sign_out(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    await run_in_threadpool(account.claude_sign_out)
    return await run_in_threadpool(account.describe, settings, fake=_fake(request))
