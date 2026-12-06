# AI Corporation

One prompt goes to a CEO agent, and a whole company of AI agents delivers the result.
You act as the client: hand over a project, approve the org chart the CEO proposes, and
get back a deliverable, the way you would hire an outside company.

Built in Python on [LangGraph](https://github.com/langchain-ai/langgraph), with an
event-first core: every action is an immutable event on one log, and everything else
(budgets, the kill switch, the tester, later the UI and replay) reads from it.

> **Status: V7 (per-agent sandboxes, a GitHub repo per project, a calmer office UI) on top of
> V6 (concurrent runs, cost forecast, model routing, company handbook, template sharing).** New here? Read [docs/GUIDE.md](docs/GUIDE.md).
> See [CHANGELOG.md](CHANGELOG.md).

## How it works

```
Owner (CLI)
   | prompt / approve / kill
   v
ceo_plan -> human_gate (interrupt) -> apply_org -> dispatcher <-> agent_turn (parallel)
                                                      |
                                                 tester_branch -> finish
Every LLM and tool call passes the governance gate: kill switch -> retired -> agent budget -> company cap
Everything is appended to one event log (SQLite, append-only, enforced by triggers)
```

1. You submit a prompt. The CEO (a strong model) proposes an **org chart as data**
   (planner, builder, fixer in V1) plus a testable spec and acceptance criteria.
2. The run pauses (LangGraph `interrupt()`) until you approve.
3. Agents are rows in a table, not graph nodes. One generic worker node runs any agent, so
   hiring never recompiles the graph. Agents talk through short typed **memos** and share
   a per-run git workspace.
4. When the CEO declares the work done, an **independent tester** runs. It sits outside
   the CEO's chain of command, reports to you, and cannot be edited or overruled by the
   company. It runs the real tests first (real exit codes), then an LLM review against the
   acceptance criteria. Its verdict lives only in the append-only event log.
5. Hard limits everywhere: per-agent and per-company dollar budgets, step and superstep
   limits, and a kill switch that stops a run within one LLM call.

## Principles

- **Event-first.** The log is the truth; state is derived.
- **Agents are data, the graph is fixed.**
- **Governance before action.** One gate guards every LLM and tool call.
- **Independent verification.** No team grades its own homework.
- **Small messages, shared files.** Memos point to artifacts, not pasted content.
- **Bounded by construction.** Depth, headcount, steps, time and money all have hard limits.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and Python 3.13.

```bash
uv sync
# Offline demo with a scripted fake LLM (no API key needed):
uv run aicorp run "Build a CLI todo app in Python with add, list, done" --yes --fake
uv run aicorp events <run_id>
# V2 demo: spec gap, sub-hire, HR hiring freeze and a denied hire in one run
uv run aicorp run "Build a URL shortener API with tests" --fake --demo shortener --yes --budget 0.5
# V3 demo: the CEO picks the content studio; meetings let you speak (aicorp say)
uv run aicorp run "create a content studio plan: 3 short-video scripts and posting schedule for a football-analytics channel" --fake --demo content --yes
# V4: the office in your browser (http://127.0.0.1:8765/): approve, speak, kill, replay
uv run aicorp serve --fake
uv run aicorp replay <run_id> [--at SEQ] [--json] [--step]   # no LLM calls

# Real Claude models: connect your Claude Console account once (billed per token to it).
# Personal use only, not approved by Anthropic: seats can also run on your own Pro/Max
# plan through Claude Code (`claude auth login`), see docs/GUIDE.md section 4
uv run aicorp serve                     # then open Connect in the office's side menu
uv run aicorp account set-key           # or from the terminal (hidden prompt), then:
uv run aicorp account test              # one tiny Haiku 5.5 call: latency and cost
uv run aicorp run "Build a CLI todo app in Python with add, list, done" --budget 2
# Defaults: Opus 5.5 for the CEO and tester, Haiku 5.5 for everyone else (change them in the
# panel, or with AICORP_MODEL_STRONG / AICORP_MODEL_CHEAP; any LangChain "provider:model" works)
```

| Command | What it does |
|---|---|
| `aicorp run "<goal>" [--budget USD] [--yes] [--fake]` | Start a run, show the proposed org chart, approve, build, test, print a cost report |
| `aicorp approve <run_id> [--reject]` | Approve or reject a proposed org chart (resumes from the checkpoint) |
| `aicorp kill <run_id>` | Stop a live run, from any terminal |
| `aicorp account [status\|set-key\|clear-key\|test]` | Connect your Claude Console account: show what is connected, save a key (OS keyring), forget it, or make one tiny test call |
| `aicorp say <run_id> "<words>" \| --skip [--skip-meetings]` | Speak (or skip) in the meeting a run is waiting on |
| `aicorp serve [--fake] [--demo todo\|shortener\|content] [--port 8765]` | The office UI (one page) and the API: the office floor, a prompt bar to start projects and message the CEO, Connect (Claude, ChatGPT sign-in, Codex for builders, OpenAI API key), org chart, costs, metrics, approvals, meetings with push-to-talk voice, kill button, replay. Off-loopback binds need `AICORP_API_TOKEN` (open `/?token=<t>` once) |
| `aicorp replay <run_id> [--at SEQ] [--json] [--step]` | The company as it was at any event, rebuilt from the log with no LLM call |
| `aicorp events <run_id> [--follow] [--json]` | Print the run's event log |
| `aicorp org <run_id>` | Org tree with budgets, status and spend |
| `aicorp save-template <run_id> <name> [--force]` / `aicorp templates` | Save and list company templates; start from one with `run --template <name>` |
| `aicorp eval [--fake] [--task NAME]` / `aicorp eval-results` | Run the golden eval tasks and show stored results |
| `python -m aicorp.evals.gate [--write-baseline]` | Regression gate: exit 1 if pass rate drops or cost/tokens rise past the thresholds in `evals/baseline.json` |
| `aicorp submit "<goal>" [--budget USD] [--template NAME] [--yes]` / `aicorp worker [--once] [--parallel N]` / `aicorp jobs` | Queue runs and run them concurrently in worker processes |
| `aicorp forecast <run_id>` | Estimated cost of the proposed org chart (also shown at approval) |
| `aicorp routing [show\|suggest\|apply]` | Choose the cheapest model per role that keeps the eval pass rate |
| `aicorp handbook` | Lessons the company wrote down after past runs |
| `aicorp template-export <name> <file>` / `aicorp template-import <file>` | Share a company template (secrets scrubbed) |
| `aicorp resume <run_id> [--fake]` | Continue a run from its checkpoint after a crash or restart |
| `aicorp metrics [run_id] [--json]` | Tokens, dollars, calls, retries, hires and alerts, folded from the event log |
| `aicorp audit <run_id>` | Verify the run's hash-chained event log (exit 1 if tampered) |

Environment: `AICORP_HOME` (data dir, default `./.aicorp`), `AICORP_BUDGET_USD`,
`AICORP_MODEL_STRONG`, `AICORP_MODEL_CHEAP`, `AICORP_PRICES` (JSON price table override).
V5: `AICORP_DATABASE_URL` (Postgres for the store and checkpointer), `AICORP_API_TOKEN`,
`AICORP_MODEL_FALLBACK`, `AICORP_LLM_CACHE` (tests/evals only), `AICORP_OTEL_EXPORTER`
(none|console|otlp), `AICORP_SPEND_ALERT_FRACTION`, `AICORP_SANDBOX_SECCOMP`,
`AICORP_SANDBOX_RUNTIME` (e.g. runsc).

### Desktop app (Windows)

Install AI Corp like any other program: run `AI-Corp-Setup-<version>.exe` (per user, no
admin rights; it brings its own Python and git). Start it from the Start menu: the office
opens in its own window, and closing the window stops everything it started (you can resume
an interrupted project from Runs). Your projects live in `%LOCALAPPDATA%\AI Corp\workspaces`
(Start menu: "AI Corp projects", or **Open folder** on a run). Build the installer yourself
with `powershell -ExecutionPolicy Bypass -File packaging\build.ps1`; see `packaging/README.md`.

## Repository layout

```
src/aicorp/
  config.py        settings, limits, role -> model mapping, price table
  models/          AgentSpec, OrgProposal, Event, Memo, Ledger, Run, Verdict (pydantic)
  bus/             append-only event log + SQLite store (schema.sql)
  governance/      ledger, gate, kill switch
  runtime/         LangGraph graph, generic agent_turn, dispatcher, LLM layer, fake LLM
  roles/           CEO, tester, prompts, company templates (YAML)
  tools/           memo, workspace files, sandboxed shell, run_tests
  workspace/       per-run git workspace
  cli.py
tests/             unit tests + fake-LLM end-to-end tests
docs/              MASTER_PROMPT.md (spec, design, build plan), decisions.md
```

## Tests

```bash
uv run pytest -q
```

All automated tests use a scripted fake LLM; real-model runs are demos only.

## Roadmap

| Version | Goal |
|---|---|
| **V1** | Headless skeleton company: fixed team, owner approval, ledger, kill switch, basic independent tester, CLI |
| V2 | Living org: recursive hiring, HR (hiring freeze, payroll, idle retirement), hierarchical budgets, peer-to-peer memos, evals |
| V3 | Strategy meetings with the human, hardened tester (hidden tests), content-studio domain, Docker sandbox (removed 2026-12-03) |
| V4 | Office UI with live event stream, voice, replay |
| V5 | Production grade: Postgres, security, observability, caching, CI eval gate |
| V6 | Concurrent runs, model routing, cost forecasts, template sharing |
| Software factory | Medium and large code projects as a task graph: a branch, test, review and merge per task, conflicts to a fixer, escalation, lessons for builders ([docs/software-factory.md](docs/software-factory.md)) |
| Cloud stack | `AICORP_MODE=cloud`: the API queues runs for worker processes, Postgres holds the history, Redis carries live wake-ups; `docker compose up` runs it on one machine; API-key models only ([docs/cloud.md](docs/cloud.md), [docker/README.md](docker/README.md)) |

The full spec, design and plan are in [docs/MASTER_PROMPT.md](docs/MASTER_PROMPT.md);
builder decisions are logged in [docs/decisions.md](docs/decisions.md).

## How it is built

Each version is built by a lead engineer agent that writes frozen contracts first, then
runs several sub-agents in parallel (one per work stream, each in its own git worktree),
integrates them, has a fresh reviewer check the result, and stops for the owner's
approval before the next version.
