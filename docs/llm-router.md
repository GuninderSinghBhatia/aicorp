# LLM router, job sizes and Claude Code / Codex builders

Added 2026-12-05. Code: `src/aicorp/runtime/llm_router.py`,
`src/aicorp/runtime/claude_code_builder.py`, `src/aicorp/runtime/graph.py`.
Tests: `tests/test_llm_router.py`.

Why: a prompt like "build a todo app" went through the whole company (CEO plan, owner
approval, planner, builder, fixer, HR, meetings, a hidden test suite). Most of the plan usage
went to agents talking to each other. The builder wrote code blind, as JSON, without running
it, and the result was a thin single file. Plain Claude Code does better on the same prompt
because it can write, run, see the error and fix it.

## 1. Builders are Claude Code sessions

A seat whose role is in `settings.claude_code_roles` (builder, fixer, developer, engineer...),
on a `claude-plan:` model, runs its turn as one `claude -p` session **in the project folder**,
with Claude Code's own tools. Its next turn resumes the same session (`--resume`), so it keeps
its context instead of being sent the whole conversation again.

- The model is at least the middle rung (Sonnet) (`claude_code_min_rung`).
- First turn: role description, the product brief, the memos. Later turns: only the new memos.
- It ends with `STATUS: DONE` or `STATUS: BLOCKED: <why>`. On a small run, DONE declares the
  work done and the tester runs next. Otherwise the result goes to the agent's manager as a
  status memo.
- AI Corp still commits the folder after the turn, and the independent tester still judges it.
- Usage is charged cache-aware (cache writes 1.25x, cache reads 0.1x input), against a
  reservation of up to `claude_code_turn_reserve_usd`. When the owner sets no cap, a run whose
  builders use Claude Code gets at least `claude_code_min_company_budget_usd` ($15 notional;
  plan usage is not billed per token).

Fences:

| Fence | How |
|---|---|
| Files only in the project folder | `--restricted` |
| No web, no MCP, no user/project settings, hooks, skills or CLAUDE.md | `--tools Read,Edit,Write,Glob,Grep,Bash`, `--strict-mcp-config`, `--setting-sources ""`, `--safe-mode` |
| Commands only from an allowlist | `--permission-mode acceptEdits --permission-prompts none` + `CLAUDE_CODE_BASH_ALLOW` (npm, node, python, pip, uv, pytest, ls, cat...). Anything else is refused, never asked. `git push`, `curl`, `wget`, `npm publish` are denied. |
| One at a time, time-boxed | the Claude plan slot; `claude_code_turn_timeout_s` (30 min) |

**Not sandboxed:** an allowed command runs on this computer as you. `npm install` runs package
scripts. This is personal use on your own PC, like using Claude Code yourself.

Switch it off: `AICORP_BUILDER_ENGINE=classic`.

### Which agent a builder gets

| Builder seat's model | Builder runs as | Sign-in handed to that one process |
|---|---|---|
| `claude-plan:*` | Claude Code | none: Claude Code's own `claude auth login` (every API key is stripped) |
| `anthropic:*` | Claude Code | your Console key as `ANTHROPIC_API_KEY` |
| `chatgpt:*` | Codex | none: Codex's own `codex login` (every API key is stripped) |
| `openai:*` | Codex | your OpenAI key as `CODEX_API_KEY` |
| anything else | AI Corp's classic tool loop | n/a |

A key goes only into that process's environment for the turn: never into its command line,
the prompt, an event, a log or the project folder. An API-key builder whose CLI is not
installed (or whose Claude credential is an `ant` profile, not a raw key) keeps the classic
loop; a plan builder whose CLI is missing or signed out stops with a message saying how to fix it.

### Codex builders (`runtime/codex_builder.py`)

Same turn shape as Claude Code: one `codex exec --json` session in the project folder, resumed
with `codex exec resume <thread id>` next turn (a lost session starts fresh once), the same
prompt and STATUS / HANDOFF lines, kill switch, budget reservation, commit, report and tester.
Usage is charged with cached input at 0.1x.

| Fence | How |
|---|---|
| Writes only in the project folder, `.git` read-only | `--sandbox workspace-write` |
| Never asks | `-a never` |
| Your Codex config, MCP servers and rules do not apply | `--ignore-user-config --ignore-rules` |
| Package installs work | `-c sandbox_workspace_write.network_access=true` |
| One at a time, time-boxed | Codex's own slot; `claude_code_turn_timeout_s` |

**Looser than Claude Code's fence:** Codex has no per-command allowlist. Anything it runs is
confined by its sandbox (writes inside the folder only), and the network is on.

Set up: install Codex, run `codex login` (ChatGPT plan) in a terminal, then press *Check
again* on the Codex card in the Connect panel. For `openai:` seats, save an OpenAI key there
or with `aicorp account set-key --provider openai`.

## 2. Job sizes (triage)

When a code run starts, one call sizes the job. It uses the middle rung of the CEO's ladder:
Sonnet on the plan.

| Size | What the run gets |
|---|---|
| small | One builder. No CEO planning call, no approval wait (`auto_approve_small`), no HR, no meetings, no separate hidden test suite. The tester still runs the build checks and the team's tests, and reviews the result against the brief. Its verdict goes straight to the builder. |
| medium | The CEO plans (with the brief) and you approve. No HR, no meetings. |
| large | The full company, as before. |

Recorded as a `run.triaged` event (size, reason, source `llm` or `rules`, brief). If the call
fails, keyword rules decide. Runs on a model that is on no ladder (the fake model) are not
triaged, so they behave exactly as before. Content runs are not triaged.

Switch it off: `AICORP_TRIAGE=0`.

## 3. The product brief

The same triage call writes a brief: summary, stack, features, quality bar and acceptance
criteria, aimed at what a demanding user would call finished (for a todo app: edit, filter,
persistence, empty states, keyboard use, README, tests), scoped to the request. A small run
uses it as the spec. A medium or large run hands it to the CEO's planning prompt. The tester
reviews against it.

## 4. The LLM signal for dynamic routing

`routing_learned` now defaults to `llm` (was `off`). For an ordinary worker turn, the cheapest
model on the agent's ladder (Haiku) rates the turn simple, medium or hard from its role and
latest memo. The rating moves the model one rung, as described in
[dynamic-routing.md](dynamic-routing.md). Ratings are cached per brief (512 entries). CEO,
tester, HR and failure turns keep their fixed ratings and are not rated. The reason in the
`llm.call` event starts with "LLM router".

`AICORP_ROUTING_LEARNED=off|bert|llm` chooses the signal.

Cost: one short Haiku call per uncached worker turn. On the plan that is one extra `claude -p`
start (a few seconds).

## Known limits

- The tester's checks are Python-shaped (compileall, ruff, `python -m pytest`). The builder is
  told to add a pytest file that runs a non-Python project's own checks, so a web app can pass,
  but the tester does not open the app in a browser yet.
- The builder writes files directly. AI Corp's per-file artifact records (`write_file`) do not
  list them; the commit after the turn does.
- Not checked against a real plan run yet. The CLI flags were checked: the CLI accepted them,
  and a call with an unknown model failed before using any tokens.
