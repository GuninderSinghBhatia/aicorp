"""The owner's Claude account: connection status, a test call, and models per role.

Shared by the API (/api/account*) and the CLI (`aicorp account ...`). Credentials live in
aicorp.credentials; this module never returns or logs a key, only its masked hint.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any

from aicorp import claude_plan, codex_cli, credentials, openai_credentials
from aicorp.config import (
    CLAUDE_MODELS,
    EFFORT_LEVELS,
    Settings,
    apply_model_choices,
    is_plan_billed,
    load_model_choices,
    save_model_choices,
)

TEST_MODEL = "claude-haiku-5-5"
# Roles the panel lets the owner set; every other seat uses "default".
PANEL_ROLES = ("ceo", "tester", "default")


CLAUDE_LABELS = {
    "anthropic:claude-opus-5-5": "Claude Opus 5.5",
    "anthropic:claude-sonnet-5-5": "Claude Sonnet 5.5",
    "anthropic:claude-haiku-5-5": "Claude Haiku 5.5",
}
CHATGPT_MODEL_RE = re.compile(r"^chatgpt:[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
OPENAI_MODEL_RE = re.compile(r"^openai:[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
# OpenAI API model ids worth offering for a seat (chat and coding models).
_OPENAI_ID_RE = re.compile(r"^(gpt-|o\d|codex)")
OPENAI_MODELS_TTL_S = 600.0
_openai_cache: dict[str, Any] = {"hint": None, "at": 0.0, "ids": []}


# ---- "Sign in with Claude": Anthropic's own Console sign-in through its CLI ----------------
# `ant auth login` opens Anthropic's sign-in page in the owner's browser, binds a Console
# organisation and workspace, and saves a profile the Anthropic SDK reads on its own. AI Corp
# never sees a secret. This is API sign-in (billed per token to the Console account); a
# Claude Pro/Max subscription login is not something apps like this one may use.

ANT_RELEASES = "https://github.com/anthropics/anthropic-cli/releases"
_login_proc: Any = None
_login_lock = threading.Lock()


def ant_path() -> str | None:
    return shutil.which("ant")


def _ant_env() -> dict[str, str]:
    # a key or token in the environment outranks the profile: never hand one to the login
    return {k: v for k, v in os.environ.items()
            if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}


def claude_sign_in() -> bool:
    """Start `ant auth login` (it opens the browser). False when one is already waiting."""
    global _login_proc
    path = ant_path()
    if not path:
        raise credentials.CredentialError(
            "Sign in with Claude uses Anthropic's own CLI (ant), which is not installed. "
            f"Get it from {ANT_RELEASES} (put ant on your PATH), then press the button again; "
            "or paste a Console API key instead")
    with _login_lock:
        if _login_proc is not None and _login_proc.poll() is None:
            return False
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        _login_proc = subprocess.Popen(
            [path, "auth", "login"], env=_ant_env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        return True


def claude_sign_out() -> None:
    """`ant auth logout`: forget the sign-in profile (a saved API key is separate)."""
    path = ant_path()
    if not path:
        return
    try:
        subprocess.run([path, "auth", "logout"], env=_ant_env(), capture_output=True,
                       text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def uses_claude(settings: Settings) -> bool:
    return any(m.startswith("anthropic:") for m in settings.role_models.values())


def uses_chatgpt(settings: Settings) -> bool:
    return any(m.startswith("chatgpt:") for m in settings.role_models.values())


def uses_openai(settings: Settings) -> bool:
    return any(m.startswith("openai:") for m in settings.role_models.values())


def _openai_models(settings: Settings) -> list[str]:
    """Model ids the saved OpenAI key can use (cached 10 minutes per key); [] on any error."""
    key, _ = openai_credentials.resolve_api_key(settings.home)
    if not key:
        return []
    hint = openai_credentials.mask(key)
    now = time.monotonic()
    if _openai_cache["hint"] == hint and now - _openai_cache["at"] < OPENAI_MODELS_TTL_S:
        return list(_openai_cache["ids"])
    try:
        import openai

        ids = sorted(m.id for m in openai.OpenAI(api_key=key, timeout=15).models.list()
                     if _OPENAI_ID_RE.match(m.id))
    except Exception:  # noqa: BLE001 - offline or a rejected key: offer nothing
        return []
    _openai_cache.update(hint=hint, at=now, ids=ids)
    return list(ids)


def _chatgpt_status(settings: Settings) -> dict[str, Any]:
    from aicorp import chatgpt

    try:
        return chatgpt.auth_for(settings.home).status()
    except Exception:  # noqa: BLE001 - a broken credential file reads as not connected
        return {"connected": False, "email": "", "plan": False, "registered": False}


def _chatgpt_models(settings: Settings) -> list[dict[str, str]]:
    from aicorp import chatgpt

    try:
        return chatgpt.auth_for(settings.home).models()
    except Exception:  # noqa: BLE001 - not connected, offline, or the session ended
        return []


def codex_status(settings: Settings) -> dict[str, Any]:
    """Codex on this computer, and whether a builder seat would use it (the default seat
    on a ChatGPT model). A warning in the panel, never a block: text seats on ChatGPT run
    without Codex."""
    from aicorp.runtime.claude_code_builder import engine_on

    default = settings.role_models.get("default", "")
    return {**codex_cli.status(),
            "needed": engine_on(settings) and default.startswith("chatgpt:")}


def missing_connections(settings: Settings) -> list[str]:
    """Providers the seats use that are not connected ("Claude", "ChatGPT", "Claude plan")."""
    out = []
    if uses_claude(settings) and not credentials.status(settings.home).connected:
        out.append("Claude")
    if uses_chatgpt(settings) and not _chatgpt_status(settings).get("connected"):
        out.append("ChatGPT")
    if uses_openai(settings) and not openai_credentials.status(settings.home).connected:
        out.append("OpenAI")
    if claude_plan.uses_plan(settings) and not claude_plan.status().get("signed_in"):
        out.append("Claude plan")
    return out


def describe(settings: Settings, *, fake: bool = False) -> dict[str, Any]:
    st = credentials.status(settings.home)
    gpt = _chatgpt_status(settings)
    models = [{"id": m, "label": CLAUDE_LABELS.get(m, m),
               "input_per_mtok": settings.price_for(m).input_per_mtok,
               "output_per_mtok": settings.price_for(m).output_per_mtok, "provider": "claude"}
              for m in CLAUDE_MODELS]
    if gpt.get("connected"):
        for m in _chatgpt_models(settings):
            mid = f"chatgpt:{m['slug']}"
            if CHATGPT_MODEL_RE.match(mid):
                models.append({"id": mid, "label": f"ChatGPT · {m['display_name']}",
                               "input_per_mtok": settings.price_for(mid).input_per_mtok,
                               "output_per_mtok": settings.price_for(mid).output_per_mtok,
                               "provider": "chatgpt"})
    oai = openai_credentials.status(settings.home)
    if oai.connected:
        for slug in _openai_models(settings):
            mid = f"openai:{slug}"
            if OPENAI_MODEL_RE.match(mid):
                models.append({"id": mid, "label": f"OpenAI · {slug}",
                               "input_per_mtok": settings.price_for(mid).input_per_mtok,
                               "output_per_mtok": settings.price_for(mid).output_per_mtok,
                               "provider": "openai"})
    plan = claude_plan.status()
    if plan.get("signed_in"):
        for mid in claude_plan.PLAN_MODELS:
            models.append({"id": mid, "label": claude_plan.PLAN_LABELS.get(mid, mid),
                           "input_per_mtok": settings.price_for(mid).input_per_mtok,
                           "output_per_mtok": settings.price_for(mid).output_per_mtok,
                           "provider": "claude_plan"})
    return {
        **st.as_dict(),
        "chatgpt": gpt,
        "openai": oai.as_dict(),
        "codex": codex_status(settings),
        "claude_plan": plan,
        "claude_cli": bool(ant_path()),
        "claude_signing_in": _login_proc is not None and _login_proc.poll() is None,
        "fake": fake,
        "needs_connection": not fake and bool(missing_connections(settings)),
        "missing": [] if fake else missing_connections(settings),
        "role_models": {r: settings.role_models.get(r, settings.role_models["default"])
                        for r in PANEL_ROLES},
        "role_effort": {r: settings.role_effort.get(r, settings.role_effort.get("default", ""))
                        for r in PANEL_ROLES},
        "models": models,
        "effort_levels": list(EFFORT_LEVELS),
        "server_fallback": settings.anthropic_server_fallback,
        "routing_enabled": settings.routing_enabled,
        "locked_roles": [r for r in PANEL_ROLES if r in settings.routing_locked_roles],
    }


def require_connected(settings: Settings, *, fake: bool) -> None:
    """Refuse to start a real run on Claude models with no credential (a clear message
    up front instead of a failed first agent turn)."""
    if fake:
        return
    missing = missing_connections(settings)
    if "Claude" in missing:
        raise credentials.CredentialError(
            "connect your Claude account first: open Connect in the office's side menu, "
            "run `aicorp account set-key`, or set ANTHROPIC_API_KEY")
    if "ChatGPT" in missing:
        raise credentials.CredentialError(
            "connect ChatGPT first: open Connect in the office's side menu and choose "
            "Continue with ChatGPT (some seats use ChatGPT models)")
    if "Claude plan" in missing:
        raise credentials.CredentialError(
            "some seats use your Claude plan, but Claude Code is not signed in on this "
            f"computer: run `{claude_plan.LOGIN_COMMAND}` in a terminal (install Claude Code "
            f"first from {claude_plan.INSTALL_URL} if needed), then try again")


def require_runnable(settings: Settings, *, fake: bool, bind_host: str) -> None:
    """Everything a real run needs before it starts: connections, and plan seats only on a
    server bound to this computer. Raises CredentialError with a message for the owner."""
    require_connected(settings, fake=fake)
    if fake:
        return
    try:
        claude_plan.require_local(settings, bind_host)
    except claude_plan.ClaudePlanError as exc:
        raise credentials.CredentialError(str(exc)) from None


def set_models(settings: Settings, role_models: dict[str, str] | None,
               role_effort: dict[str, str] | None, *,
               locked_roles: list[str] | None = None,
               routing_enabled: bool | None = None) -> dict[str, Any]:
    """Validate, save to <home>/models.json and apply to the live settings.
    `locked_roles` (replaces the list): roles that always use their chosen model;
    `routing_enabled`: the "Smart routing" switch (runtime/router.py)."""
    choices = load_model_choices(settings.home)
    if locked_roles is not None:
        bad_roles = sorted(set(locked_roles) - set(PANEL_ROLES))
        if bad_roles:
            raise ValueError(f"unknown role: {bad_roles}")
        choices["locked_roles"] = sorted(set(locked_roles))
    if routing_enabled is not None:
        choices["routing_enabled"] = bool(routing_enabled)
    if role_models:
        bad = {r: m for r, m in role_models.items()
               if r not in PANEL_ROLES or (m not in CLAUDE_MODELS
                                           and m not in claude_plan.PLAN_MODELS
                                           and not CHATGPT_MODEL_RE.match(m)
                                           and not OPENAI_MODEL_RE.match(m))}
        if bad:
            raise ValueError(f"unknown role or model: {sorted(bad)}")
        if getattr(settings, "mode", "desktop") == "cloud" and any(
                is_plan_billed(m) for m in role_models.values()):
            from aicorp.api.queue_runner import PLAN_MESSAGE

            raise ValueError(PLAN_MESSAGE)
        choices.setdefault("role_models", {}).update(role_models)
    if role_effort:
        bad = {r: e for r, e in role_effort.items()
               if r not in PANEL_ROLES or e not in EFFORT_LEVELS}
        if bad:
            raise ValueError(f"unknown role or effort level: {sorted(bad)}")
        choices.setdefault("role_effort", {}).update(role_effort)
    save_model_choices(settings.home, choices)
    apply_model_choices(settings, choices)
    return choices


def test_claude_plan(settings: Settings, *, llm: Any = None) -> dict[str, Any]:
    """One tiny turn on the Claude plan (Haiku 5.5) through the same client agents use.
    Returns ok, latency, tokens and what that would cost on the API; or ok=False with a plain
    reason. `llm` (tests): a ClaudePlanLLM with a fake runner."""
    from langchain_core.messages import HumanMessage

    from aicorp.models.org import AgentSpec
    from aicorp.runtime.claude_plan_llm import ClaudePlanLLM

    client = llm or ClaudePlanLLM(settings, timeout_s=120)
    model = "claude-plan:" + TEST_MODEL
    agent = AgentSpec(id="plan-test", run_id="plan-test", name="connection-test", role="test",
                      team="owner", parent_id=None, reports_to="owner", system_prompt="",
                      tools=[], model=model, budget_usd=0.01, depth=0)
    start = time.monotonic()
    try:
        resp = client.call(agent, [HumanMessage("Reply with the single word: ready")], [])
    except Exception as exc:  # noqa: BLE001 - shown to the owner, never the raw output
        return {"ok": False, "reason": str(exc) or type(exc).__name__}
    latency_ms = round((time.monotonic() - start) * 1000)
    price = settings.price_for(model)
    tin, tout = resp.usage.tokens_in, resp.usage.tokens_out
    cost = (tin * price.input_per_mtok + tout * price.output_per_mtok) / 1_000_000
    return {"ok": True, "model": TEST_MODEL, "latency_ms": latency_ms,
            "reply": str(resp.message.content)[:40], "tokens_in": tin, "tokens_out": tout,
            "api_equivalent_usd": round(cost, 6)}


def test_connection(settings: Settings, *, client: Any = None) -> dict[str, Any]:
    """One tiny call to Claude Haiku 5.5. Returns ok, latency, tokens, the cost at list
    price and the model that answered; or ok=False with a plain reason (never the key,
    never the provider's raw message). `client` (tests): an Anthropic SDK client."""
    import anthropic

    try:
        cl = client or credentials.anthropic_client(settings.home, max_retries=1, timeout=30)
    except credentials.CredentialError as exc:
        return {"ok": False, "reason": str(exc)}
    start = time.monotonic()
    try:
        resp = cl.messages.create(
            model=TEST_MODEL, max_tokens=256, output_config={"effort": "low"},
            messages=[{"role": "user", "content": "Reply with the single word: ready"}])
    except anthropic.AuthenticationError:
        return {"ok": False, "reason": "the key was rejected (401). Check that it is "
                                       "active in the Claude Console."}
    except anthropic.PermissionDeniedError:
        return {"ok": False, "reason": "this key may not use that model (403)."}
    except anthropic.RateLimitError:
        return {"ok": False, "reason": "rate limited (429), or the organisation is out of "
                                       "credit. Check billing in the Claude Console."}
    except anthropic.APIConnectionError:
        return {"ok": False, "reason": "could not reach api.anthropic.com."}
    except anthropic.APIStatusError as exc:
        return {"ok": False, "reason": f"the API answered {exc.status_code}."}
    latency_ms = round((time.monotonic() - start) * 1000)
    if resp.stop_reason == "refusal":
        return {"ok": False, "reason": "the test request was declined (refusal)."}
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    model = f"anthropic:{resp.model}"
    price = settings.price_for(model)
    tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    cost = (tin * price.input_per_mtok + tout * price.output_per_mtok) / 1_000_000
    return {"ok": True, "model": resp.model, "latency_ms": latency_ms, "reply": text[:40],
            "tokens_in": tin, "tokens_out": tout, "cost_usd": round(cost, 6)}
