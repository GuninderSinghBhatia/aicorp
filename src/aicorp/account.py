"""The owner's Claude account: connection status, a test call, and models per role.

Shared by the API (/api/account*) and the CLI (`aicorp account ...`). Credentials live in
aicorp.credentials; this module never returns or logs a key, only its masked hint.
"""

from __future__ import annotations

import time
from typing import Any

from aicorp import credentials
from aicorp.config import (
    CLAUDE_MODELS,
    EFFORT_LEVELS,
    Settings,
    apply_model_choices,
    load_model_choices,
    save_model_choices,
)

TEST_MODEL = "claude-haiku-5-5"
# Roles the panel lets the owner set; every other seat uses "default".
PANEL_ROLES = ("ceo", "tester", "default")


def uses_claude(settings: Settings) -> bool:
    return any(m.startswith("anthropic:") for m in settings.role_models.values())


def describe(settings: Settings, *, fake: bool = False) -> dict[str, Any]:
    st = credentials.status(settings.home)
    return {
        **st.as_dict(),
        "fake": fake,
        "needs_connection": not fake and uses_claude(settings) and not st.connected,
        "role_models": {r: settings.role_models.get(r, settings.role_models["default"])
                        for r in PANEL_ROLES},
        "role_effort": {r: settings.role_effort.get(r, settings.role_effort.get("default", ""))
                        for r in PANEL_ROLES},
        "models": [{"id": m, "input_per_mtok": settings.price_for(m).input_per_mtok,
                    "output_per_mtok": settings.price_for(m).output_per_mtok}
                   for m in CLAUDE_MODELS],
        "effort_levels": list(EFFORT_LEVELS),
        "server_fallback": settings.anthropic_server_fallback,
    }


def require_connected(settings: Settings, *, fake: bool) -> None:
    """Refuse to start a real run on Claude models with no credential (a clear message
    up front instead of a failed first agent turn)."""
    if fake or not uses_claude(settings):
        return
    if not credentials.status(settings.home).connected:
        raise credentials.CredentialError(
            "connect your Claude account first: open the home screen's Claude account "
            "panel, run `aicorp account set-key`, or set ANTHROPIC_API_KEY")


def set_models(settings: Settings, role_models: dict[str, str] | None,
               role_effort: dict[str, str] | None) -> dict[str, dict[str, str]]:
    """Validate, save to <home>/models.json and apply to the live settings."""
    choices = load_model_choices(settings.home)
    if role_models:
        bad = {r: m for r, m in role_models.items()
               if r not in PANEL_ROLES or m not in CLAUDE_MODELS}
        if bad:
            raise ValueError(f"unknown role or model: {sorted(bad)}")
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
