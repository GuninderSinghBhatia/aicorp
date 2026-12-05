"""Settings, default limits, role-to-model mapping and the model price table.

FROZEN CONTRACT (Phase 0). Streams read this; changes go through docs/change-requests.md.

Everything configurable comes from environment variables. Secrets (API keys) are never
read here: LangChain providers read their own keys from the environment.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from aicorp import desktop
from aicorp.models.org import Limits

# Model id used by the fake LLM in tests. Priced so tests exercise real dollar math.
FAKE_MODEL = "fake:scripted"


class ModelPrice(BaseModel):
    """US dollars per one million tokens."""

    input_per_mtok: float
    output_per_mtok: float


# Claude API list prices per million tokens (first-party, 2026-11). Haiku 5.5 is the
# rate card for prompts up to 100K tokens ($0.50 / $2.50 above). Override with
# AICORP_PRICES (JSON object {"provider:model": {"input_per_mtok": x,
# "output_per_mtok": y}}). Unknown models use DEFAULT_PRICE, which is deliberately
# expensive so an unpriced model can never run free.
DEFAULT_PRICES: dict[str, ModelPrice] = {
    FAKE_MODEL: ModelPrice(input_per_mtok=1.0, output_per_mtok=2.0),
    "anthropic:claude-opus-5-5": ModelPrice(input_per_mtok=4.0, output_per_mtok=20.0),
    "anthropic:claude-sonnet-5-5": ModelPrice(input_per_mtok=2.0, output_per_mtok=10.0),
    "anthropic:claude-haiku-5-5": ModelPrice(input_per_mtok=0.10, output_per_mtok=0.50),
    # Targets of Anthropic's server-side fallback (a refused Opus 5.5 request).
    "anthropic:claude-opus-5": ModelPrice(input_per_mtok=5.0, output_per_mtok=25.0),
    "anthropic:claude-opus-4-8": ModelPrice(input_per_mtok=5.0, output_per_mtok=25.0),
    "anthropic:claude-sonnet-5": ModelPrice(input_per_mtok=2.0, output_per_mtok=10.0),
}
# Claude models the owner can pick per role in the account panel.
CLAUDE_MODELS = ("anthropic:claude-opus-5-5", "anthropic:claude-sonnet-5-5",
                 "anthropic:claude-haiku-5-5")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_PRICE = ModelPrice(input_per_mtok=15.0, output_per_mtok=75.0)
# ChatGPT plan usage is not billed per token (it counts against the plan's limits). Budgets
# still need a number so they keep capping work: this notional price is charged instead.
CHATGPT_NOTIONAL_PRICE = ModelPrice(input_per_mtok=1.0, output_per_mtok=4.0)

# Models the owner's own subscription pays for: no per-token bill, so no budget applies.
PLAN_BILLED_PREFIXES = ("claude-plan:", "chatgpt:")


def is_plan_billed(model: str) -> bool:
    return model.startswith(PLAN_BILLED_PREFIXES)


class Settings(BaseModel):
    """Runtime settings. Build with `Settings.from_env()` or directly in tests."""

    home: Path = Field(description="Root data dir: holds the DB, checkpoints and workspaces.")
    limits: Limits = Field(default_factory=lambda: Limits(company_budget_usd=2.0))

    # Role -> model id ("provider:model"). Roles not listed use role_models["default"].
    role_models: dict[str, str] = Field(
        default_factory=lambda: {
            "ceo": "anthropic:claude-opus-5-5",
            "tester": "anthropic:claude-opus-5-5",
            "default": "anthropic:claude-haiku-5-5",
        }
    )
    # Claude models: adaptive thinking at this effort per role (role, else "default").
    # Low keeps the cheap seats fast and inside max_tokens_per_call; the CEO and the
    # tester think more.
    role_effort: dict[str, str] = Field(
        default_factory=lambda: {"ceo": "medium", "tester": "medium", "default": "low"}
    )
    # Claude models that support it get Anthropic's server-side fallback: a refused request
    # is answered by another model in the same round trip (billed at that model's rate).
    anthropic_server_fallback: bool = True
    # Seats on the owner's Claude plan ("claude-plan:" models, personal use only): how many
    # `claude` turns may run at once in this process. One keeps it to a single person's pace.
    claude_plan_concurrency: int = 1
    prices: dict[str, ModelPrice] = Field(default_factory=lambda: dict(DEFAULT_PRICES))

    # ---- Dynamic routing (runtime/router.py; docs/superpowers/specs/2026-12-03-dynamic-
    # routing-design.md). Each turn may move ONE rung cheaper or stronger than the agent's
    # own model on its ladder, from a rules rating (plus RouteLLM when turned on).
    routing_enabled: bool = True
    # Roles that always use their chosen model (the account panel's lock).
    routing_locked_roles: list[str] = Field(default_factory=list)
    # Cheapest first. A ladder never crosses providers; a model on no ladder is not routed.
    routing_ladders: list[list[str]] = Field(default_factory=lambda: [
        list(CLAUDE_MODELS[::-1]),
        ["claude-plan:" + m.split(":", 1)[1] for m in CLAUDE_MODELS[::-1]],
    ])
    # Under this share of its budget left (agent or company): never step up; medium steps down.
    routing_low_budget_fraction: float = 0.25
    # An agent turn under this many estimated input tokens, with no tools, rates simple.
    routing_small_prompt_tokens: int = 2000
    # Optional learned signal: "off" or "bert" (RouteLLM's local BERT router; the optional
    # `routellm` extra). Strong-model win rate >= hard -> hard, <= simple -> simple.
    # "llm" (default): the cheapest model on the agent's ladder rates each worker turn
    # (runtime/llm_router.py; cached per brief). "bert": RouteLLM. "off": rules only.
    routing_learned: str = "llm"
    routing_learned_hard: float = 0.7
    routing_learned_simple: float = 0.3

    # ---- Run triage and the product brief (runtime/llm_router.py) ----
    # One call when a run starts sizes the job (small / medium / large) and writes a
    # product brief. Small: one builder, no CEO planning call, no meetings, no HR.
    # Medium: the CEO plans, no meetings, no HR. Large: the full company.
    triage_enabled: bool = True
    # Small runs start without waiting for the owner's approval of the org chart.
    auto_approve_small: bool = True

    # ---- Software factory (runtime/factory.py, docs/software-factory.md) ----
    # auto: medium and large one-shot code projects run as a factory (task graph, a branch
    # per task, reviews, merges); on: every one-shot code project (also fake-model runs);
    # off: never.
    factory: str = "auto"
    factory_max_parallel: int = 3  # tasks in progress at once (the worker pool)
    factory_max_fixes: int = 2  # fixes after a task's first attempt before it fails
    factory_max_turns_per_task: int = 6  # builder turns on one task before escalation
    factory_merge_approval: bool = False  # the owner approves every merge
    deps_check: bool = True  # the tester checks declared packages exist (PyPI / npm)

    # ---- Builders as Claude Code sessions (runtime/claude_code_builder.py) ----
    # "claude_code": a builder seat on a "claude-plan:" model works as a real Claude Code
    # session in the project folder (file tools + an allowlist of build commands), resumed
    # turn after turn. "classic": every seat answers through AI Corp's own tools.
    builder_engine: str = "claude_code"
    claude_code_roles: list[str] = Field(default_factory=lambda: [
        "builder", "fixer", "developer", "engineer", "coder", "programmer", "frontend",
        "backend", "fullstack"])
    claude_code_turn_timeout_s: int = 1800
    # Lowest ladder rung a Claude Code builder runs on (0 Haiku, 1 Sonnet, 2 Opus).
    claude_code_min_rung: int = 1
    # Most a single Claude Code turn may reserve against the budget (settled at its real
    # usage afterwards). Plan usage is not billed per token: these dollars are a guard.
    claude_code_turn_reserve_usd: float = 3.0
    # A run whose builders use Claude Code on the plan gets at least this company cap when
    # the owner did not set one (a real build reads far more context than a chat turn).
    claude_code_min_company_budget_usd: float = 15.0

    shell_timeout_s: int = 60
    shell_output_cap_chars: int = 20_000
    # Fraction of the company cap kept back and never handed out as agent budgets.
    budget_reserve_fraction: float = 0.1
    # Company spend fraction that emits a budget.warning event (once per run).
    budget_warning_fraction: float = 0.8
    # Max memos one agent may send in one turn (V1 hygiene against memo storms).
    max_memos_per_turn: int = 5
    # Dispatcher nudges the CEO this many times when nobody has work, then fails the run.
    max_idle_nudges: int = 3
    # Output-token ceiling sent to the provider on every LLM call. The ledger reserves the
    # worst case (estimated input + this many output tokens) before each call, so one call
    # cannot overshoot the remaining budget.
    max_tokens_per_call: int = 4096

    # ---- V2: HR policies (Part C 2.8) ----
    freeze_on_fraction: float = 0.8  # company spend >= this * cap -> freeze.on
    freeze_off_fraction: float = 0.7  # back under this * cap -> freeze.off
    idle_after_supersteps: int = 3  # no turn and no unread memo for N supersteps -> idle
    retire_after_idle_supersteps: int = 3  # idle for M more supersteps -> retired
    payroll_every_supersteps: int = 5  # HR payroll report cadence (plus one at run end)
    # Fraction of a parent's remaining budget it must keep when hiring (hire reserve).
    hire_reserve_fraction: float = 0.1

    # ---- V3 ----
    # Strategy meetings (Part C 2.10). Empty list = no meetings.
    meeting_triggers: list[str] = Field(
        default_factory=lambda: ["after_planning", "first_build", "before_delivery"])
    meeting_max_rounds: int = 1  # work modes: one short round, agents only
    # Listening in (docs/agent-voice-and-meetings.md). False: agents' chatter (meeting
    # lines, memo `say` lines) never rides the office's event stream; the owner opens a room
    # to stream it. Transcripts are always kept in the event log for replay.
    meetings_listen_default: bool = False
    # "opt_in": read aloud only after the owner turns it on; "off": never.
    meetings_voice_playback: Literal["opt_in", "off"] = "opt_in"
    # The only things that alert the owner (chime / badge): a decision they must make, a
    # budget block or hiring freeze, and the task being done.
    meetings_notify_on: list[str] = Field(
        default_factory=lambda: ["decision_needed", "budget_block", "task_done"])
    # Share of the tester's acceptance tests kept hidden from the team.
    hidden_test_fraction: float = 0.5

    # ---- V5 ----
    # Persistence (Part C 2.3, V5 S1): None = SQLite files under home; a "postgresql://..."
    # URL = Postgres for events, agents, memos, ledger AND the graph checkpointer.
    # Never logged (it may hold a password).
    database_url: str | None = None
    # Cloud stack (bus/live.py): Redis for live event fan-out, the kill-switch mirror and
    # worker wake-ups. None = no Redis (streams poll the event log). Never the source of
    # truth; never logged.
    redis_url: str | None = None
    # "desktop" (default): the server runs graphs in its own threads. "cloud"
    # (AICORP_MODE=cloud, api/queue_runner.py): the API hands every run action to the job
    # queue and worker containers run them; needs Postgres and an API token, and refuses
    # the Claude plan and ChatGPT plan logins.
    mode: Literal["desktop", "cloud"] = "desktop"
    # Fallback model used when the primary provider keeps failing (V5 S4; None = none).
    fallback_model: str | None = None
    # LLM response cache for tests and evals (V5 S4): a directory, or None (off). Never on
    # by default for real runs.
    llm_cache_dir: Path | None = None
    # Security (V5 S2). API bearer token for `aicorp serve`; None = auth off, allowed only on
    # a loopback bind. Never logged, never in events.
    api_token: str | None = None
    # Requests per minute per client on the API (V5 S2).
    api_rate_limit_per_min: int = 120
    # High-risk tool uses the owner has pre-approved (security/policy.py), e.g. ["run_shell:network"].
    approved_risks: list[str] = Field(default_factory=list)
    # Observability (V5 S3): "none" | "console" | "otlp" (OTLP endpoint from the standard
    # OTEL_EXPORTER_OTLP_ENDPOINT env var).
    otel_exporter: str = "none"
    # Alert when a run's spend passes this share of its cap (V5 S3).
    spend_alert_fraction: float = 0.9

    # ---- V7: per-agent sandboxes (docs/sandbox-and-github.md) ----
    # Offer the sandbox_* tools to builder and fixer seats.
    sandbox_tools: bool = False
    # One sandbox per agent (plus a separate one for the tester) instead of one per run:
    # each gets its own scratch folder; the project workspace is the only thing they share.
    # Agent commands always run on this computer in the project folder (workspace/sandbox.py).
    sandbox_per_agent: bool = False
    sandbox_disk_mb: int = 512  # size limit of each sandbox's private scratch folder
    # The shared project workspace is bounded too: a per-agent sandbox that leaves it larger
    # than this is refused further commands until it is under the limit again.
    sandbox_workspace_mb: int = 2048
    sandbox_wall_s: int = 300  # hard ceiling for one command, whatever the tool asks for

    # ---- V7: a GitHub repo per project ----
    # "off" | "local" (bare git repos under <home>/repos: dev and tests) | "github".
    repo_backend: str = "off"
    repo_private: bool = True
    repo_max_commits_per_run: int = 50
    repo_max_pushes_per_hour: int = 20
    github_org: str | None = None  # the company's own account or org
    github_api_url: str = "https://api.github.com"
    # Scoped to the project repo; lives outside every sandbox. Never logged, never in events.
    github_token: str | None = Field(default=None, repr=False)

    @property
    def db_path(self) -> Path:
        return self.home / "aicorp.sqlite"

    @property
    def checkpoint_path(self) -> Path:
        return self.home / "checkpoints.sqlite"

    @property
    def workspaces_dir(self) -> Path:
        return self.home / "workspaces"

    @property
    def tester_dir(self) -> Path:
        """Tester-only files (hidden tests). Outside every workspace (team
        code runs on this computer, so this is not a security boundary)."""
        return self.home / "tester"

    def model_for_role(self, role: str) -> str:
        return self.role_models.get(role, self.role_models["default"])

    def price_for(self, model: str) -> ModelPrice:
        if model in self.prices:
            return self.prices[model]
        if model.startswith("chatgpt:"):
            return CHATGPT_NOTIONAL_PRICE
        if model.startswith("claude-plan:"):
            # Plan usage has no per-token price. This API-equivalent price is shown to the
            # owner (plan test, forecast); the ledger charges plan calls nothing.
            return self.prices.get("anthropic:" + model[len("claude-plan:"):], DEFAULT_PRICE)
        return DEFAULT_PRICE

    @classmethod
    def from_env(cls) -> "Settings":
        """Env vars: AICORP_HOME, AICORP_BUDGET_USD, AICORP_MODEL_STRONG (ceo, tester),
        AICORP_MODEL_CHEAP (everyone else), AICORP_PRICES (JSON); V5: AICORP_DATABASE_URL,
        AICORP_MODEL_FALLBACK, AICORP_LLM_CACHE. V6: <home>/routing.json (per-role models
        from `aicorp routing apply`) applies below AICORP_MODEL_STRONG / _CHEAP."""
        home = Path(os.environ.get("AICORP_HOME", Path.cwd() / ".aicorp"))
        s = cls(home=home)
        if desktop.is_desktop():
            # The desktop app runs Claude on the owner's plan only (Connect offers no
            # Console API models), so its default seats are the plan versions.
            s.role_models = {role: m.replace("anthropic:", "claude-plan:", 1)
                             for role, m in s.role_models.items()}
        if b := os.environ.get("AICORP_BUDGET_USD"):
            s.limits = s.limits.model_copy(update={"company_budget_usd": float(b)})
        # V6 S2: <home>/routing.json (`aicorp routing apply`) sets per-role models, below
        # the explicit AICORP_MODEL_* env vars that follow.
        routed = _load_routed_models(s)
        s.role_models.update(routed)
        # The owner's choices from the Claude account panel (<home>/models.json) sit above
        # routing and below the env vars.
        apply_model_choices(s, load_model_choices(home))
        if strong := os.environ.get("AICORP_MODEL_STRONG"):
            s.role_models["ceo"] = strong
            s.role_models["tester"] = strong
        if cheap := os.environ.get("AICORP_MODEL_CHEAP"):
            s.role_models["default"] = cheap
            for role in set(routed) - {"ceo", "tester", "default"}:
                s.role_models.pop(role, None)  # "everyone else" means the routed roles too
        if (v := os.environ.get("AICORP_ROUTING")) is not None:
            s.routing_enabled = v.strip().lower() not in ("0", "false", "off", "no")
        if v := os.environ.get("AICORP_ROUTING_LEARNED"):
            s.routing_learned = v.strip().lower()
        if (v := os.environ.get("AICORP_TRIAGE")) is not None:
            s.triage_enabled = v.strip().lower() not in ("0", "false", "off", "no")
        if v := os.environ.get("AICORP_FACTORY"):
            s.factory = v.strip().lower()
        if (v := os.environ.get("AICORP_FACTORY_MERGE_APPROVAL")) is not None:
            s.factory_merge_approval = v.strip().lower() in ("1", "true", "on", "yes")
        if (v := os.environ.get("AICORP_DEPS_CHECK")) is not None:
            s.deps_check = v.strip().lower() not in ("0", "false", "off", "no")
        if v := os.environ.get("AICORP_BUILDER_ENGINE"):
            s.builder_engine = v.strip().lower()
        if v := os.environ.get("AICORP_ROUTING_LADDERS"):
            s.routing_ladders = [[str(m) for m in rung] for rung in json.loads(v)]
        if (mt := os.environ.get("AICORP_MEETINGS")) is not None:
            s.meeting_triggers = [t.strip() for t in mt.split(",") if t.strip()]
        if (ld := os.environ.get("AICORP_MEETINGS_LISTEN_DEFAULT")) is not None:
            s.meetings_listen_default = ld.strip().lower() in ("1", "true", "yes", "on")
        if os.environ.get("AICORP_MEETINGS_VOICE", "").strip().lower() == "off":
            s.meetings_voice_playback = "off"
        if url := os.environ.get("AICORP_DATABASE_URL"):
            s.database_url = url
        if rurl := os.environ.get("AICORP_REDIS_URL"):
            s.redis_url = rurl
        if (md := os.environ.get("AICORP_MODE", "").strip().lower()) in ("desktop", "cloud"):
            s.mode = md  # type: ignore[assignment]
        if fb := os.environ.get("AICORP_MODEL_FALLBACK"):
            s.fallback_model = fb
        if cache := os.environ.get("AICORP_LLM_CACHE"):
            s.llm_cache_dir = Path(cache)
        if ex := os.environ.get("AICORP_OTEL_EXPORTER"):
            s.otel_exporter = ex
        if frac := os.environ.get("AICORP_SPEND_ALERT_FRACTION"):
            s.spend_alert_fraction = float(frac)
        s.sandbox_tools = os.environ.get("AICORP_SANDBOX_TOOLS", "") == "1"
        s.sandbox_per_agent = os.environ.get("AICORP_SANDBOX_PER_AGENT", "") == "1"
        if v := os.environ.get("AICORP_REPO_BACKEND"):
            s.repo_backend = v
        if v := os.environ.get("AICORP_GITHUB_ORG"):
            s.github_org = v
        if v := os.environ.get("AICORP_GITHUB_TOKEN"):
            s.github_token = v
        if p := os.environ.get("AICORP_PRICES"):
            for model, price in json.loads(p).items():
                s.prices[model] = ModelPrice(**price)
        return s

    def ensure_dirs(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        self.workspaces_dir.mkdir(parents=True, exist_ok=True)


MODEL_CHOICES_FILE = "models.json"


def load_model_choices(home: Path) -> dict[str, Any]:
    """{"role_models": {role: model}, "role_effort": {role: level}, "locked_roles": [role],
    "routing_enabled": bool} from <home>/models.json (each key only when present); {} when
    missing or unreadable (never stops the CLI)."""
    try:
        data = json.loads((Path(home) / MODEL_CHOICES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for field in ("role_models", "role_effort"):
        table = data.get(field)
        if isinstance(table, dict):
            out[field] = {str(k): str(v) for k, v in table.items() if k and v}
    locked = data.get("locked_roles")
    if isinstance(locked, list):
        out["locked_roles"] = sorted({str(r) for r in locked if r})
    if isinstance(data.get("routing_enabled"), bool):
        out["routing_enabled"] = data["routing_enabled"]
    return out


def apply_model_choices(settings: Settings, choices: dict[str, Any]) -> None:
    for role, model in (choices.get("role_models") or {}).items():
        settings.role_models[role] = model
    for role, level in (choices.get("role_effort") or {}).items():
        if level in EFFORT_LEVELS:
            settings.role_effort[role] = level
    if "locked_roles" in choices:
        settings.routing_locked_roles = list(choices["locked_roles"])
    if "routing_enabled" in choices:
        settings.routing_enabled = bool(choices["routing_enabled"])


def save_model_choices(home: Path, choices: dict[str, Any]) -> None:
    path = Path(home) / MODEL_CHOICES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(choices, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _load_routed_models(settings: Settings) -> dict[str, str]:
    """role -> model from <home>/routing.json; {} when there is none or it is unreadable."""
    try:
        from aicorp.economics.routing import load_routing

        table = load_routing(settings)
    except Exception:  # noqa: BLE001 - a broken routing file must never stop the CLI
        return {}
    if table is None:
        return {}
    return {role: model for role, model in table.role_models().items() if role and model}
