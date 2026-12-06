"""Claude account routes (connect the owner's Claude Console account).

GET    /api/account            status (masked key hint only), models and effort per role
POST   /api/account/key        {"key": "sk-ant-api..."} -> stored in the OS keyring
DELETE /api/account/key        forget the stored key
POST   /api/account/test       one tiny Claude Haiku 5.5 call: latency and cost
PUT    /api/account/models     {"role_models": {...}, "role_effort": {...},
                                "locked_roles": [...], "routing_enabled": bool}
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

from aicorp import account, chatgpt, claude_plan, codex_cli, credentials, openai_credentials

router = APIRouter()


class KeyRequest(BaseModel):
    key: str = Field(min_length=1, max_length=400)


class ModelsRequest(BaseModel):
    role_models: dict[str, str] | None = None
    role_effort: dict[str, str] | None = None
    locked_roles: list[str] | None = None  # dynamic routing: roles kept on their model
    routing_enabled: bool | None = None  # dynamic routing on/off ("Smart routing")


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


@router.post("/api/account/openai/key")
async def set_openai_key(req: KeyRequest, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    try:
        method = await run_in_threadpool(openai_credentials.save_key, settings.home, req.key)
    except credentials.CredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    out = await run_in_threadpool(account.describe, settings, fake=_fake(request))
    return {**out, "saved_to": method}


@router.delete("/api/account/openai/key")
async def clear_openai_key(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    removed = await run_in_threadpool(openai_credentials.clear_key, settings.home)
    out = await run_in_threadpool(account.describe, settings, fake=_fake(request))
    return {**out, "removed": removed}


@router.post("/api/account/test")
async def test(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(account.test_connection, _settings(request))


@router.put("/api/account/models")
async def put_models(req: ModelsRequest, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    try:
        await run_in_threadpool(lambda: account.set_models(
            settings, req.role_models, req.role_effort, locked_roles=req.locked_roles,
            routing_enabled=req.routing_enabled))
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


# ---- Codex (builders on the ChatGPT plan): the owner's own `codex login` on this computer.


@router.post("/api/account/codex/refresh")
async def codex_refresh(request: Request) -> dict[str, Any]:
    """Ask `codex login status` again now (after the owner signed in or out)."""
    await run_in_threadpool(codex_cli.forget_status)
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


# ---- GitHub backup: every project in a private repo of the owner's
# (docs/superpowers/specs/2026-12-03-github-backup-design.md)


class GitHubRequest(BaseModel):
    token: str | None = Field(default=None, max_length=400)
    owner: str | None = Field(default=None, max_length=60)
    enabled: bool | None = None
    client_id: str | None = Field(default=None, max_length=60)


def _backup_service(request: Request) -> Any:
    from aicorp.repos.backup import BackupService

    state = request.app.state
    svc = getattr(state, "backup_service", None)
    if svc is None:
        svc = state.backup_service = BackupService(state.settings, state.store)
    return svc


def _github_status(request: Request) -> dict[str, Any]:
    from aicorp import github_account

    settings = _settings(request)
    out = github_account.status(settings.home)
    out["agent_code_on_host"] = True  # agent commands always run on this computer
    out["backup_all"] = dict(getattr(request.app.state, "backup_all", None) or {})
    return out


@router.get("/api/account/github")
async def github_get(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(_github_status, request)


@router.post("/api/account/github")
async def github_save(req: GitHubRequest, request: Request) -> dict[str, Any]:
    from aicorp import github_account

    home = _settings(request).home
    try:
        if req.token:
            await run_in_threadpool(github_account.save_token, home, req.token)
        if req.owner is not None or req.enabled is not None or req.client_id is not None:
            await run_in_threadpool(lambda: github_account.save_config(
                home, owner=req.owner, enabled=req.enabled, client_id=req.client_id))
    except github_account.TokenError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return await run_in_threadpool(_github_status, request)


@router.delete("/api/account/github")
async def github_clear(request: Request) -> dict[str, Any]:
    from aicorp import github_account

    home = _settings(request).home
    out = await run_in_threadpool(github_account.disconnect, home)
    return {**(await run_in_threadpool(_github_status, request)), **out}


@router.post("/api/account/github/connect")
async def github_connect(request: Request) -> dict[str, Any]:
    """Connect GitHub: start GitHub's device sign-in. Returns the one-time code the owner
    enters at github.com/login/device; the token arrives in the background."""
    from aicorp import github_account

    try:
        await run_in_threadpool(github_account.device_start, _settings(request).home)
    except github_account.TokenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return await run_in_threadpool(_github_status, request)


@router.post("/api/account/github/test")
async def github_test(request: Request) -> dict[str, Any]:
    from aicorp import github_account

    return await run_in_threadpool(github_account.test, _settings(request).home)


@router.post("/api/runs/{run_id}/backup")
async def backup_run(run_id: str, request: Request) -> dict[str, Any]:
    from aicorp import github_account

    if github_account.ready(_settings(request).home) is None:
        raise HTTPException(status_code=409, detail=(
            "connect GitHub and switch backups on first (Connect → GitHub)"))
    try:
        request.app.state.store.get_run(run_id)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=404, detail="no such run") from None
    out = await run_in_threadpool(_backup_service(request).backup, run_id, "manual")
    if out is None:
        raise HTTPException(status_code=409, detail="this project has no files to upload yet")
    return out


@router.post("/api/backup/all", status_code=202)
async def backup_all(request: Request) -> dict[str, Any]:
    """Upload every past project, one after another, in the background."""
    import threading

    from aicorp import github_account

    state = request.app.state
    if github_account.ready(state.settings.home) is None:
        raise HTTPException(status_code=409, detail=(
            "connect GitHub and switch backups on first (Connect → GitHub)"))
    current = getattr(state, "backup_all", None)
    if current and current.get("running"):
        return dict(current)
    runs = [r.id for r in state.store.list_runs()]
    progress = state.backup_all = {"running": True, "total": len(runs), "done": 0,
                                   "failed": 0, "skipped": 0}
    svc = _backup_service(request)

    def work() -> None:
        try:
            for rid in runs:
                out = svc.backup(rid, "manual")
                if out is None:
                    progress["skipped"] += 1
                elif not out.get("ok"):
                    progress["failed"] += 1
                progress["done"] += 1
        finally:
            progress["running"] = False

    threading.Thread(target=work, daemon=True, name="backup-all").start()
    return dict(progress)
