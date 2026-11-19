# AI Corporation: user guide

You give one goal to a CEO agent. The CEO proposes an org chart, and you approve it. A
company of agents then builds the deliverable until an independent tester gives its
verdict. Everything that happens is one event on an append-only log, and the office UI,
replay, metrics and audit all read that log.

This guide walks through a session from the first run to the scale features. The
[README](../README.md) has the full command table.

## 1. Install

```bash
uv sync                      # Python 3.13
docker build -t aicorp-sandbox:py313 docker/   # optional but recommended: isolates agent code
```

Without Docker, agent code runs on your machine and each run prints a warning saying so.
That is fine with the scripted fake company. With real models, use Docker.

## 2. A first run, no API key needed

```bash
uv run aicorp run "Build a CLI todo app in Python with add, list, done" --fake
```

1. The CEO proposes seats (planner, builder, fixer), a spec, acceptance criteria and an
   **estimated cost** with a low-to-high band.
2. You approve it. Add `--yes` to approve automatically.
3. Agents work and message each other in short memos. The tester writes acceptance tests
   from the frozen spec, keeps some of them hidden from the team, then runs them.
4. At milestones a **strategy meeting** asks for your input. Type a reply, or press Enter
   to skip.
5. You get a verdict with real exit codes and a cost report per agent.

These commands inspect a run afterwards:

```bash
uv run aicorp events <run_id>          # the raw log
uv run aicorp org <run_id>             # who was hired, budgets, spend
uv run aicorp metrics <run_id>         # tokens and dollars per agent and team
uv run aicorp audit <run_id>           # verify the hash-chained log
uv run aicorp replay <run_id> --step   # the run, event by event, with no LLM calls
```

## 3. The office

```bash
uv run aicorp serve --fake --demo shortener      # http://127.0.0.1:8765
```

- **Home:** start a run, pick a template, browse the **company library** (templates and
  the handbook of lessons from past runs), and see recent runs.
- **Office floor:** a desk per agent with a live status, the kanban wall, the memo board,
  the meeting room with your seat, the tester and HR in their independent room, and the
  sandbox rack.
- **Approval dialog:** seats, spec, criteria, test command and the cost forecast.
- **Kill run:** stops every agent within one LLM call.
- **Replay:** scrub through any finished run.
- **`/dashboard/`:** metrics across runs and alerts.

To serve beyond localhost, set `AICORP_API_TOKEN` and open `/?token=<token>` once.

## 4. Real models

```bash
export ANTHROPIC_API_KEY=...
export AICORP_MODEL_STRONG=anthropic:claude-sonnet-5-5   # CEO and tester
export AICORP_MODEL_CHEAP=anthropic:claude-haiku-5-5     # everyone else
export AICORP_MODEL_FALLBACK=anthropic:claude-haiku-5-5  # if the primary model is down
uv run aicorp run "Build a URL shortener API with tests" --budget 2
```

The budget is a hard cap. Every call reserves its worst case first, HR freezes hiring at
80% of the cap, and the run stops at 100%.

## 5. Many runs at once

```bash
uv run aicorp submit "Build a CLI todo app" --yes --budget 1
uv run aicorp submit "Build a markdown to HTML converter" --yes --budget 1
uv run aicorp worker --parallel 4        # run in one or more terminals
uv run aicorp jobs
```

Each run has its own budget, agents, workspace, sandbox and event log. Workers never run
the same job twice, and a kill only stops its own run.

## 6. Economics

```bash
uv run aicorp forecast <run_id>          # estimated cost of the proposed org
uv run aicorp eval --fake                # golden tasks, with forecast vs actual
uv run aicorp routing suggest            # cheapest model per role that keeps the pass rate
uv run aicorp routing apply              # writes <home>/routing.json, used by later runs
```

## 7. Templates and the handbook

```bash
uv run aicorp save-template <run_id> my_company
uv run aicorp template-export my_company my_company.yaml   # secrets scrubbed
uv run aicorp template-import my_company.yaml --name shared_company
uv run aicorp run "..." --template shared_company
uv run aicorp handbook                   # lessons the company wrote down after each run
```

Seat prompts that are imported or saved are shown to the CEO as untrusted data, never as
instructions.

## 8. Production settings

| Variable | Purpose |
|---|---|
| `AICORP_DATABASE_URL=postgresql://...` | Postgres for the store, checkpoints and job queue |
| `AICORP_SANDBOX=docker` | require Docker (`auto` is the default) |
| `AICORP_SANDBOX_SECCOMP`, `AICORP_SANDBOX_RUNTIME=runsc` | custom seccomp profile, gVisor |
| `AICORP_OTEL_EXPORTER=console\|otlp` | OpenTelemetry traces |
| `AICORP_LLM_CACHE=<dir>` | response cache for tests and evals only |

After a crash, `aicorp resume <run_id>` continues a run from its last checkpoint.

## 9. Sandboxes per agent and a GitHub repo per project

Both are off until you switch them on.

```bash
export AICORP_SANDBOX=docker               # needs Docker and the image from step 1
export AICORP_SANDBOX_PER_AGENT=1          # one container per agent, the tester always separate
export AICORP_SANDBOX_TOOLS=1              # builders and fixers get the sandbox_* tools
export AICORP_SANDBOX_NETWORK_ALLOW=pypi.org,files.pythonhosted.org   # optional egress allowlist
```

Sandbox time is billed to the agent that used it, so it counts toward the budget cap and
the hiring freeze. A command that hits a limit (time, memory, disk) is killed and the agent
is told which limit it hit.

```bash
export AICORP_REPO_BACKEND=local           # bare repos under <home>/repos: try it offline
# or, for a real repo in the company's own GitHub account or org:
export AICORP_REPO_BACKEND=github
export AICORP_GITHUB_ORG=my-company-org
export AICORP_GITHUB_TOKEN=...             # scoped to the project repo; never enters a sandbox
```

The flow: the CEO creates the repo, the builder works in its sandbox, then creates a
branch, pushes and opens a pull request. The independent tester runs on that work, and the
CEO can merge only if the tester's latest passing verdict is for exactly the pull request's
head commit. A new push makes an old approval stale. At the end of a run (or on the kill
switch) the sandboxes are destroyed and the token is dropped.

The GitHub backend has been tested against a fake HTTP layer only. Try it on a throwaway
org first.

## 10. The office menu

The icons on the left open one panel at a time: Team, Activity, Meeting, Org, Costs, Memos
and, once the tester has spoken, Verdict. Badges show how many agents and memos there are, a
"!" when it is your turn in a meeting, and a warning when spend passes 80% of the cap. Esc
closes the panel. The address keeps your place (`...?run=<id>#costs`).

Two more icons appear once a run uses the new modules. **Sandbox** lists every agent's
sandbox with its limits, the time billed to it, any limit it hit and whether it is still
running (a warning shows if agent code runs on your machine instead of Docker). **Repo**
shows the project repository, its branches and pushes, each pull request with its tester
status, anything that was refused and why, and whether access to the repository has been
revoked.
