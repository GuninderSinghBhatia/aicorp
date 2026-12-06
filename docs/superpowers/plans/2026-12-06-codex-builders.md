# Codex builders and API-key builders Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Builder seats get a real coding agent for every provider that has one: Claude Code for `claude-plan:` and `anthropic:` models, Codex for `chatgpt:` and `openai:` models; plus a saved OpenAI API key.

**Architecture:** A new `aicorp/codex_cli.py` (status/env, mirrors `claude_plan.py`) and `runtime/codex_builder.py` (one `codex exec --json` session per turn, mirrors `runtime/claude_code_builder.py` and reuses its prompt, status/handoff parsing and reporting). `claude_code_builder` learns API-key mode (`anthropic:` seats, key injected into the child env). A new `aicorp/openai_credentials.py` stores the OpenAI key like `credentials.py` stores the Anthropic one. `agent_turn.py` dispatches to whichever builder applies.

**Tech Stack:** Python 3.13, FastAPI, LangChain (`langchain-openai` added), pytest, vanilla JS UI.

**Spec:** `docs/superpowers/specs/2026-12-06-codex-builders-design.md`

## Global Constraints

- A credential goes only into the child process's `env` for that turn: never in argv, the prompt, an event payload, a log line or the project folder. Only `mask()`-style hints (`sk-…last4`) are ever shown.
- Plan seats (`claude-plan:`, `chatgpt:`): every API key env var is stripped (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, `CODEX_API_KEY`), so usage bills the plan.
- AI Corp never reads `~/.codex/auth.json` or Claude Code's credential files; plan status comes only from `codex login status` / `claude auth status --json`.
- Codex command fence: `--sandbox workspace-write -a never --skip-git-repo-check --ignore-user-config --ignore-rules -c sandbox_workspace_write.network_access=true`, prompt on stdin (`-`), `-C <project root>`.
- Plan builders whose CLI is missing raise the existing not-signed-in style error with the install URL and login command; API-key builders whose CLI is missing fall back to the classic loop.
- Plan seats stay desktop-only (cloud refusal unchanged); API-key builders are allowed in cloud.
- Reuse existing settings (`builder_engine`, `claude_code_roles`, `claude_code_turn_timeout_s`, `claude_code_turn_reserve_usd`, `claude_code_min_company_budget_usd`); `builder_engine` accepts `"claude_code"` and `"agentic"` as "on", `"classic"` as off.
- OpenAI key precedence: `OPENAI_API_KEY` env, then OS keyring (user `openai-api-key`), then `<home>/secrets/openai.key` (owner-only).

## Review Focus

1. **A stale `codex exec resume` id** (session files deleted, Codex reinstalled): the owner expects the turn to start a fresh session once, not fail the builder. Test in Task 3.
2. **Codex prints non-JSON lines or nothing** (crash, killed by timeout, `codex` not signed in): the owner expects a clear "run `codex login`" or timeout error, not a JSON traceback or an empty "done". Test in Task 3.
3. **An `anthropic:` builder with the key coming from an `ant auth login` profile** (no raw key to inject): the owner expects the classic loop, not a Claude Code run that silently bills a stored Claude plan login. Test in Task 4.
4. **A key leaking into events** when Codex echoes its environment or an error contains the key: the owner expects `redact()` to scrub it from the result preview and memo. Test in Task 4.
5. **An OpenAI key typed with whitespace or a project key (`sk-proj-…`)**: the owner expects it accepted and trimmed, and a key for the wrong provider (`sk-ant-…`) refused with a clear message. Test in Task 1.

---

### Task 1: OpenAI API key storage

**Files:**
- Create: `src/aicorp/openai_credentials.py`
- Modify: `src/aicorp/credentials.py` (generalise the keyring/file helpers so both modules share them)
- Modify: `tests/conftest.py` (isolate the OpenAI key like `_isolated_claude_credentials`)
- Modify: `src/aicorp/cli.py:217-279` (`aicorp account set-key|clear-key --provider anthropic|openai`, default anthropic)
- Test: `tests/test_openai_credentials.py`

**Interfaces:**
- Produces: `openai_credentials.ENV_VAR = "OPENAI_API_KEY"`, `KEYRING_USER = "openai-api-key"`, `validate_key(key: str) -> str`, `resolve_api_key(home: Path) -> tuple[str | None, str]` (method `"env" | "keyring" | "file" | "none"`), `status(home: Path) -> credentials.CredentialStatus`, `save_key(home: Path, key: str) -> str`, `clear_key(home: Path) -> bool`.

- [ ] **Step 1: Write the failing tests** in `tests/test_openai_credentials.py`:
  - `test_not_connected_by_default`: `status(home).connected is False`, method `"none"`.
  - `test_save_resolve_clear_keyring`: `save_key(home, "  sk-proj-" + "a"*40 + "\n") == "keyring"`; `resolve_api_key(home) == ("sk-proj-" + "a"*40, "keyring")`; `status(home).hint` ends with `"aaaa"` and does not contain the full key; `clear_key(home) is True`; then not connected.
  - `test_file_fallback_without_keyring`: keyring patched to None → `save_key` returns `"file"`, `(home/"secrets"/"openai.key")` exists.
  - `test_env_wins`: `OPENAI_API_KEY` set → method `"env"`.
  - `test_bad_keys_refused` parametrised over `"", "hello", "sk-ant-api03-" + "a"*30`: raises `credentials.CredentialError`; the `sk-ant-` message says it is an Anthropic key.
  - `test_anthropic_and_openai_keys_do_not_collide`: save both; each resolves to its own.
- [ ] **Step 2:** Run `uv run pytest tests/test_openai_credentials.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement.** Key regex `^sk-(?!ant-)[A-Za-z0-9_\-]{20,}$` after `.strip()`. Refactor `credentials._read_keyring/_read_file/_secret_file/_remove_file` to take the keyring user and file name (defaults keep the Anthropic behaviour and every existing call site); `openai_credentials` calls them with `"openai-api-key"` / `"openai.key"`. Add `_isolated_openai_credentials` autouse fixture in conftest (delete `OPENAI_API_KEY`, `CODEX_API_KEY`; share the in-memory keyring). CLI: add `--provider {anthropic,openai}`; prompt text "OpenAI API key (hidden): " for openai.
- [ ] **Step 4:** Run `uv run pytest tests/test_openai_credentials.py tests/test_claude_account.py tests/test_cli.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: save an OpenAI API key like the Anthropic one`.

### Task 2: `openai:` models selectable and callable

**Files:**
- Modify: `pyproject.toml` (add `langchain-openai>=1.0`; `uv lock`)
- Modify: `src/aicorp/runtime/llm.py:518-536` (`openai:` chat models get `api_key` from `openai_credentials.resolve_api_key`)
- Modify: `src/aicorp/account.py` (`describe`, `set_models`, `missing_connections`, new `_openai_models`)
- Modify: `src/aicorp/api/account.py` (`POST /api/account/openai/key`, `POST /api/account/openai/clear`)
- Test: `tests/test_openai_account.py`

**Interfaces:**
- Consumes: Task 1 `openai_credentials`.
- Produces: `account.OPENAI_MODEL_RE = re.compile(r"^openai:[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")`; `describe()` adds `"openai": {"connected", "method", "hint"}` and model entries `{"id": "openai:<id>", "label": "OpenAI · <id>", ..., "provider": "openai"}`; `missing_connections()` may add `"OpenAI"`.

- [ ] **Step 1: Write the failing tests:**
  - `test_openai_models_listed_when_key_saved`: monkeypatch `account._openai_models` → `["gpt-x"]`; with a saved key, `describe(settings)["models"]` has id `"openai:gpt-x"`, provider `"openai"`; without a key, no `openai:` entries and `describe()["openai"]["connected"] is False`.
  - `test_set_models_accepts_openai_ids`: `set_models(settings, {"default": "openai:gpt-x"}, None)` saves; `"openai:bad id"` raises `ValueError`.
  - `test_missing_connection_named`: default seat `openai:gpt-x`, no key → `"OpenAI" in missing_connections(settings)`.
  - `test_openai_chat_model_gets_saved_key`: with a saved key and `OPENAI_API_KEY` unset, `LangChainLLM(...)._chat_model("openai:gpt-x")` is a `ChatOpenAI` whose `openai_api_key.get_secret_value()` equals the saved key.
  - `test_api_save_and_clear_key` (TestClient): POST key → 200, response has `openai.connected` true and no full key anywhere in the body; clear → connected false.
- [ ] **Step 2:** Run `uv run pytest tests/test_openai_account.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** `_openai_models(settings) -> list[str]`: `openai.OpenAI(api_key=key).models.list()` ids matching `^(gpt-|o\d|codex)`, sorted, cached 10 min per key hint, `[]` on any error. LangChain branch: if `model.startswith("openai:")` pass `api_key=` from `openai_credentials.resolve_api_key(home)` when a key is found. Request body for the key route: `KeyRequest` (exists). Errors → HTTP 400 with the `CredentialError` text.
- [ ] **Step 4:** Run `uv run pytest tests/test_openai_account.py tests/test_chatgpt_account.py tests/test_claude_account.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: OpenAI API models for any seat`.

### Task 3: Codex builder

**Files:**
- Create: `src/aicorp/codex_cli.py`
- Create: `src/aicorp/runtime/codex_builder.py`
- Test: `tests/test_codex_builder.py`

**Interfaces:**
- Consumes: from `claude_code_builder`: `RULES`, `build_prompt`, `parse_status`, `_report`, `_preview`, `_load_session`, `_save_session`; from `claude_plan_llm`: `_slot`, `ClaudePlanNotSignedIn` pattern (define `CodexNotSignedIn(ClaudePlanNotSignedIn)` so existing handlers treat it the same); `runtime.llm._reserve`, `LLMTimeoutError`; Task 1 `openai_credentials.resolve_api_key`.
- Produces:
  - `codex_cli.cli_path() -> str | None`, `cli_env(api_key: str | None = None) -> dict[str, str]` (strips the Global Constraints vars, then sets `CODEX_API_KEY` when `api_key`), `status(*, refresh: bool = False) -> dict` with keys `installed, signed_in, mode, login_command ("codex login"), install_url`, `forget_status() -> None`, `INSTALL_URL = "https://developers.openai.com/codex/cli"`.
  - `codex_builder.applies(services, agent: AgentSpec, model: str) -> bool`, `run_builder_turn(services, run_id, agent, inbox, model, *, runner=None) -> tuple[int, str]` (outcome `"codex: done" | "codex: blocked" | "codex: unknown"`), `command(services, model: str, root: Path, session_id: str | None) -> list[str]`, `parse_events(stdout: str) -> dict` returning `{"thread_id", "result", "usage": {"input_tokens", "cached_input_tokens", "output_tokens"}, "error", "steps"}`, `turn_usage(parsed: dict) -> Usage`.

- [ ] **Step 1: Write the failing tests** (fake runner returns recorded JSONL; reuse the `_settings`/`_agent`/`_Scripted` helpers by importing from `tests/test_llm_router.py` or copying them into a shared `tests/_builders.py`):
  - `test_codex_builder_turn_is_a_fenced_session`: `chatgpt:gpt-x` builder, JSONL `thread.started{thread_id:"t-1"}`, `item.completed{agent_message "Built.\nSTATUS: DONE"}`, `turn.completed{usage:{input_tokens:51000,cached_input_tokens:50000,output_tokens:2000}}` → returns `(n, "codex: done")`; cmd starts `[codex, "exec", "--json"]`, contains `-m gpt-x`, `-C <root>`, `--sandbox workspace-write`, `-a never`, `--ignore-user-config`, `--ignore-rules`, `sandbox_workspace_write.network_access=true`, ends with `"-"`; prompt is passed as `input`; `env` has no `OPENAI_API_KEY`/`CODEX_API_KEY`; LLM_CALL event kind `"codex"` with `tokens_in == 6000` (1000 uncached + 0.1 × 50000 cached) and `tokens_out == 2000`; a BUILDER_SESSION event exists.
  - `test_next_turn_resumes`: second call's cmd contains `"resume", "t-1"` after `exec` options.
  - `test_lost_session_starts_fresh_once`: resume run emits `error{message:"session not found"}` with returncode 1 → a second fresh call is made and its thread id is saved.
  - `test_not_signed_in_is_a_clear_error`: `turn.failed{error:{message:"401 Unauthorized"}}` → raises `CodexNotSignedIn` whose message contains `codex login`.
  - `test_usage_limit_maps_to_the_plan_limit_error`: message containing `usage limit` → raises the same exception class `claude_plan_llm.check_errors` raises for 429.
  - `test_garbage_output_is_not_done`: stdout `"panic\n"`, returncode 101 → raises (not a "done" outcome); no memo sent.
  - `test_timeout`: runner raises `subprocess.TimeoutExpired` → `LLMTimeoutError`; budget reservation released.
  - `test_missing_cli_on_plan_seat`: `codex_cli.cli_path` → None → `CodexNotSignedIn` mentioning the install URL.
  - `test_status_reads_login_status`: fake `subprocess.run` returning code 0 / stdout `"Logged in using ChatGPT"` → `signed_in True, mode "chatgpt"`; code 1 → `signed_in False`; missing CLI → `installed False`.
  - `test_applies`: `chatgpt:` builder → True; planner → False; `t:mid` → False; `builder_engine="classic"` → False; `"agentic"` → True.
- [ ] **Step 2:** Run `uv run pytest tests/test_codex_builder.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Session files at `<home>/codex/<run_id>/<agent_id>.json` (`{"session_id": thread_id}`). Command on resume: `[cli, "exec", "--json", <fence flags>, "-m", m, "-C", root, "-c", "developer_instructions=" + RULES (+ FACTORY rules come through `build_prompt`), "resume", thread_id, "-"]`; fresh: same without `resume <id>`. `parse_events` ignores non-JSON lines; result = last `agent_message` text; steps = count of `item.completed`. Error mapping regexes: login `401|unauthori[sz]ed|not logged in|codex login`, limit `usage limit|rate limit|429`, lost session `session .*not found|no (rollout|session|thread) found`. Usage: Codex counts cached tokens inside `input_tokens`, so `tokens_in = max(0, input - cached) + round(0.1 * cached)` (cache reads priced like `claude_code_builder.turn_usage`). Everything else (kill switch, reserve/settle/release, `_slot`, events, `_report`) follows `claude_code_builder.run_builder_turn` line for line.
- [ ] **Step 4:** Run `uv run pytest tests/test_codex_builder.py tests/test_llm_router.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: builders on the ChatGPT plan run as Codex sessions`.

### Task 4: API-key builders and dispatch

**Files:**
- Modify: `src/aicorp/runtime/claude_code_builder.py` (`applies`, `command`, `_once` env)
- Modify: `src/aicorp/runtime/codex_builder.py` (`openai:` seats)
- Modify: `src/aicorp/runtime/agent_turn.py:93-99`
- Modify: `src/aicorp/config.py` (`builder_engine` accepts `"agentic"`; a default `openai:` ladder is not added)
- Test: `tests/test_api_key_builders.py`

**Interfaces:**
- Consumes: Task 1, Task 3.
- Produces: `claude_code_builder.api_key_for(services, model: str) -> str | None` (the raw Console key for `anthropic:` models from `credentials.resolve_api_key`, None for `claude-plan:` or when the method is `"profile"`/`"none"`); `codex_builder.api_key_for(services, model) -> str | None` (same for `openai:`); both `applies()` return True for API-key models only when the CLI is installed AND `api_key_for` returns a key.

- [ ] **Step 1: Write the failing tests:**
  - `test_anthropic_builder_runs_claude_code_with_the_key`: saved Console key `sk-ant-api03-…`, builder on `anthropic:claude-sonnet-5-5`, `claude_plan.cli_path` → "claude" → `applies` True; the runner's `env["ANTHROPIC_API_KEY"]` equals the key; the key is not in `cmd`, not in `input`, and not in any event payload or memo body (scan `svc.store.events.query(run.id)` JSON); `--model claude-sonnet-5-5`.
  - `test_anthropic_builder_falls_back_without_cli`: `cli_path` → None → `applies` False.
  - `test_profile_only_credential_falls_back`: `credentials.resolve_api_key` → `(None, "profile")` → `applies` False.
  - `test_openai_builder_runs_codex_with_the_key`: saved OpenAI key, `openai:gpt-x` builder → `env["CODEX_API_KEY"]` is the key, `OPENAI_API_KEY` absent, `-m gpt-x`.
  - `test_plan_builders_never_get_a_key`: with both keys saved, `claude-plan:` and `chatgpt:` runs have none of the four key vars in `env`.
  - `test_key_echoed_by_the_cli_is_redacted`: Codex result text contains the key → BUILDER_SESSION `result` and the manager memo do not contain it. (If `redact()` does not know OpenAI keys, extend its pattern to `sk-(proj-)?[A-Za-z0-9_\-]{20,}`.)
  - `test_agent_turn_dispatch`: in `agent_turn`, a `chatgpt:` builder calls `codex_builder.run_builder_turn` (monkeypatched spy), a `claude-plan:` builder calls `claude_code_builder.run_builder_turn`, a planner calls neither.
- [ ] **Step 2:** Run `uv run pytest tests/test_api_key_builders.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** `claude_code_builder.applies`: plan model as today, or `anthropic:` model with CLI + key. `command()` maps `anthropic:x` → `--model x`. `_once` env = `claude_plan.cli_env()` plus `ANTHROPIC_API_KEY=<key>` for API-key seats. `builder_model` ladder floor works unchanged for `anthropic:`. `agent_turn`: check `claude_code_builder.applies`, then `codex_builder.applies`, else classic. Budget for API-key seats: `cost_of(model, usage)` already prices real dollars; keep the reserve.
- [ ] **Step 4:** Run `uv run pytest tests/test_api_key_builders.py tests/test_codex_builder.py tests/test_llm_router.py tests/test_factory_handoffs.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: builders on API-key models run Claude Code or Codex`.

### Task 5: Connect panel, cloud rules, docs

**Files:**
- Modify: `src/aicorp/account.py` (`describe` adds `"codex": codex_cli.status()`; `missing_connections` adds `"Codex"` when a builder role sits on `chatgpt:` and Codex is not signed in — warning only, not blocking text seats)
- Modify: `src/aicorp/api/account.py` (`POST /api/account/codex/refresh` → `forget_status()` then `describe`)
- Modify: `src/aicorp/ui/index.html`, `src/aicorp/ui/app.js` (Codex card under ChatGPT; OpenAI API key card with paste field + Save/Remove, styled like the Claude key form)
- Modify: `src/aicorp/api/queue_runner.py` (confirm `openai:`/`anthropic:` builders are not refused in cloud; no code change expected — add the test)
- Modify: `docs/llm-router.md` ("Builders" section: table from the spec, fence difference), `docs/GUIDE.md`, `README.md`, `CHANGELOG.md`
- Test: `tests/test_codex_account.py`

- [ ] **Step 1: Write the failing tests:**
  - `test_describe_reports_codex_status`: monkeypatch `codex_cli.status` → `{"installed": True, "signed_in": False, ...}` → `describe()["codex"]["signed_in"] is False` and `login_command == "codex login"`.
  - `test_codex_refresh_route_forgets_status` (TestClient): POST → 200, spy on `forget_status` called once.
  - `test_cloud_allows_api_key_builders_and_refuses_plan_ones`: `queue_runner.plan_models` of settings with `default: "openai:gpt-x"` is `[]`; with `"chatgpt:gpt-x"` it is non-empty.
- [ ] **Step 2:** Run `uv run pytest tests/test_codex_account.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the API fields and route, then the UI. Codex card copy: title "Codex (builders on ChatGPT)"; hint "Builder seats on a ChatGPT model work as Codex on this computer. Install Codex, run `codex login` in a terminal, then Check again. Codex can write only inside the project folder and may use the network to install packages; it has no per-command allowlist like Claude's builder."; buttons "Check again". OpenAI key card: title "OpenAI API key"; hint "Billed per token to your OpenAI account. Lets any seat use OpenAI models; builders on them run as Codex."; never echo the key back, show `hint` only.
- [ ] **Step 4:** Run `uv run pytest -q` (whole suite) and `uv run ruff check src tests`. Expected: all pass, no lint errors. Then `uv run aicorp serve`, open the Connect panel, and check both new cards render and the OpenAI key save/remove round-trips.
- [ ] **Step 5:** Commit `feat: Codex and OpenAI key in the Connect panel; docs`.
