# Codex builders (short design)

## Intent

Builder seats on a ChatGPT model should build like builder seats on the Claude plan do: as
a real coding agent working in the project folder (write, run, read the errors, fix),
instead of AI Corp's text-only tool loop. For Claude that agent is Claude Code
(`runtime/claude_code_builder.py`); for ChatGPT it is the Codex CLI on the owner's ChatGPT
plan.

## Goals / non-goals / anti-goals

- Goal: a builder-role seat on a `chatgpt:` model runs each turn as one `codex exec`
  session in the project folder, resumed on the agent's next turn.
- Goal: the Connect panel shows whether Codex is installed and signed in, with the command
  to sign in (`codex login`), like the Claude plan card.
- Non-goal: text seats (CEO, planner, tester...) on `chatgpt:` models stay on the existing
  Sign in with ChatGPT token path. No new `codex:` model family.
- Non-goal: cloud mode. Plan logins stay desktop-only (queue_runner already refuses
  `chatgpt:` seats there).
- Anti-goal: AI Corp touching Codex's credentials. It never reads `~/.codex/auth.json`,
  never passes its own ChatGPT token to Codex, never stores a Codex token.
- Anti-goal: a Codex builder escaping the gate the Claude builder sits behind (kill switch,
  budget, commit, report, tester).

## Approaches (picked: A)

- **A. Builder seats on `chatgpt:` models run Codex** (picked). Same switch as Claude:
  role in `claude_code_roles` + `builder_engine` on. Two logins (ChatGPT button for text
  seats, `codex login` for builders); smallest change, nothing new in the model pickers.
- B. A separate `codex:` model family, all seats through the Codex CLI. One login, but a
  second OpenAI model list and a rewrite of text seats. Rejected: more work, little gain.
- C. Hand AI Corp's ChatGPT token to Codex. Rejected: the token is issued to AI Corp's
  client; forwarding it is against the intent of the sign-in.

## Design

- **`aicorp/codex_cli.py`** (mirrors `claude_plan.py`): `cli_path()` (`shutil.which("codex")`),
  `cli_env()` (strips `OPENAI_API_KEY`, `CODEX_API_KEY` so usage bills the plan, not an API
  key), `status()` from `codex login status` (exit 0 = signed in; mode text only, no email),
  cached 15 s, plus `LOGIN_COMMAND = "codex login"` and an install URL.
- **`runtime/codex_builder.py`** (mirrors `claude_code_builder.py`, reusing its prompt,
  RULES, FACTORY_RULES, status/handoff parsing and `_report`):
  - `applies()`: `builder_engine` is on, model starts with `chatgpt:`, role in
    `claude_code_roles`.
  - Command, prompt on stdin:
    `codex exec --json -m <model> -C <project> --sandbox workspace-write -a never
    --skip-git-repo-check --ignore-user-config --ignore-rules
    -c sandbox_workspace_write.network_access=true -c developer_instructions=<RULES> -`;
    next turn `codex exec ... resume <thread_id> -`. A lost session starts a fresh one once.
  - Parse the JSONL stream: `thread.started.thread_id` (saved per agent under
    `<home>/codex/<run>/<agent>.json`), the last `agent_message` text as the result,
    `turn.completed.usage` (input, cached input at 0.1x, output) for the ledger, and
    `turn.failed` / `error` mapped to not-signed-in, usage-limit or generic errors.
  - Same fences as Claude: kill switch before start, a budget reservation settled at real
    usage, the plan slot (one turn at a time), the wall-clock timeout, events
    (`LLM_CALL` kind `codex`, `BUILDER_SESSION`), commit + report + tester afterwards.
- **`agent_turn.py`**: after the Claude Code check, `if codex_builder.applies(...)` run it.
- **Settings**: reuse `builder_engine` (`"claude_code"` keeps meaning "agentic builders on";
  also accept `"agentic"`), `claude_code_roles`, timeout, reserve, min company budget.
  New: `codex_min_rung` only if the ChatGPT ladder needs a floor (builder's call).
- **API + UI**: `GET /api/account` gains `codex: {installed, signed_in, mode, login_command,
  install_url}`; `POST /api/account/codex/refresh`. A "Codex (builders)" card in the
  Connect panel under ChatGPT: status chip, "run `codex login` in a terminal", Check again.
- **Safety difference, stated in the card and docs**: Codex's fence is its sandbox (writes
  only in the project folder, `.git` read-only, no prompts), with network on so installs
  work. It has no per-command allowlist like Claude's builder.
- **Docs**: a "Codex builders" section in `docs/llm-router.md`; GUIDE/README mention.
- **Tests**: fake runner feeding recorded JSONL (new session, resume, lost session,
  not signed in, usage limit, timeout), `applies()` routing, status parsing, account API.

## Addition: builders on API-key models (owner request, 2026-12-06)

Today only plan seats get an agentic builder; a builder on an API-key model falls back to
the text-only loop. Extend it:

| Builder seat model | Agent | Credential handed to that one CLI process |
|---|---|---|
| `claude-plan:*` | Claude Code | none (Claude Code's own login; API keys stripped) |
| `anthropic:*` | Claude Code | the owner's Console key (`credentials.py`) as `ANTHROPIC_API_KEY` |
| `chatgpt:*` | Codex | none (Codex's own `codex login`; API keys stripped) |
| `openai:*` | Codex | the owner's OpenAI key as `CODEX_API_KEY` |
| anything else | classic text loop | n/a |

- The key goes only into the child process's environment for that turn: never in argv,
  the prompt, an event, a log or the project folder. `--ignore-user-config` /
  `--setting-sources ""` stay on so a stored CLI login cannot override it.
- API-key seats are billed per token, so the budget reservation and settlement use the real
  model price (the ledger already prices `anthropic:` / `openai:` models).
- If the CLI is not installed, an API-key builder falls back to the classic loop (it worked
  before, and must keep working, e.g. in cloud workers without the CLI); a plan builder
  still errors with the install / sign-in message.
- Cloud mode: API-key builders are allowed (unlike plan seats) and use the CLI if the
  worker image has it, else the classic loop. Adding the CLIs to the Docker image is out of
  scope.
- **OpenAI key storage**: a second credential like the Anthropic one: `OPENAI_API_KEY`
  in the environment wins, else a key saved through the Connect panel / `aicorp account
  set-key --provider openai` (OS keyring, else `<home>/secrets/openai.key`, owner-only;
  only `sk-…last4` ever shown). Saving it also makes `openai:` models selectable for any
  seat (text seats through LangChain, builders through Codex).

## Left to the builder

Exact Codex error strings to match for not-signed-in / usage-limit (check against a real
`codex exec` run if available, else the docs plus a generous fallback); whether the
ChatGPT ladder needs a minimum rung; card copy.
