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
```

Agent and tester commands run on this computer, inside each project's folder, with no API
keys or tokens in their environment. They are not isolated: agent code can read your files
and reach the network, and each run prints a warning saying so. Finished projects are meant
to be cloned from GitHub and run on your own machine.

## 2. A first run, no API key needed

```bash
uv run aicorp run "Build a CLI todo app in Python with add, list, done" --fake
```

1. The CEO proposes seats (planner, builder, fixer), a spec, acceptance criteria and an
   **estimated cost** with a low-to-high band.
2. You approve it. Add `--yes` to approve automatically.
3. Agents work and message each other in short memos. The tester writes acceptance tests
   from the frozen spec, keeps some of them hidden from the team, then runs them.
4. At milestones the team holds a short **meeting** among themselves (you have no seat);
   its notes (Decided / Who / Cut / Risks) are in the meeting panel and the log.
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

- **One page, the office:** it opens on the office with no project open. Type a goal in the
  **prompt bar** under the floor and press Enter: the CEO proposes an org for you to approve.
  While a project's team is working, switch the bar to **Message the CEO** to tell it
  something mid-run (it reads your message on its next turn). The side menu holds **Runs**
  (every project: open or replay), **Connect** (Claude and ChatGPT, models per seat),
  **Library** (templates and the handbook) and **Metrics**, plus the project's own panels.
- **The office floor:** a pixel-art floor plan of the company: the CEO office with your
  own seat, a desk per agent grouped by team, the meeting room, the break room, the task
  board and memo board on the wall, and the independent tester. Each desk shows what its
  agent is doing (working, blocked, in a meeting, idle),
  with speech bubbles for recent memos. Click someone to select them, or a zone to open its
  panel.
- **Approval dialog:** seats, spec, criteria, test command and the cost forecast.
- **Kill run:** stops every agent within one LLM call.
- **Replay:** scrub through any finished run.
- **Metrics** (side menu): spend, tokens, calls, errors and alerts across projects and for
  the one you are watching.

To serve beyond localhost, set `AICORP_API_TOKEN` and open `/?token=<token>` once.

### Work modes

Above the prompt bar you choose what the company does (the choice is remembered):

- **Build a project · One shot** (the default): the team builds the full project in one go.
- **Build a project · In versions**: the CEO plans a roadmap of 2 to 4 versions, basic
  first and the full project last; the approval dialog lists it. After each version passes
  its tests (earlier versions' tests run again as regression tests), a **Version ready**
  dialog shows what was built and the test result. Give optional feedback and press
  **Build version N**, or **Stop here**. "Look later" parks it; the top bar's
  **Version ready** chip reopens it.
- **Complete tasks**: type one task per line. The CEO turns them into a task board (the
  approval dialog lists the tasks) and hands each to a builder; every task is tested on its
  own, in parallel with building, and a failed test sends it back to its builder. The
  **Tasks** panel shows the board (To do / Building / Testing / Done / Failed). While the
  team works, the bar's second button becomes **Add tasks**. When every task is finished, a
  **Tasks done** dialog lets you add more or **Finish**.

From the command line:

```bash
uv run aicorp run "A habit tracker CLI" --versions --fake       # in versions
uv run aicorp run $'slugify()\nword_count()' --mode tasks --fake  # complete tasks
uv run aicorp review <run_id> --continue --note "add colours"   # or --stop
uv run aicorp review <run_id> --add "is_palindrome()"           # or --finish
```

API: `POST /api/runs` takes `mode` (`project`/`tasks`) and `style` (`one_shot`/`versions`);
`POST /api/runs/{id}/review {action: continue|stop|add|finish, note, text}`;
`GET`/`POST /api/runs/{id}/tasks`. Design: `docs/superpowers/specs/2026-12-04-work-modes-design.md`.

## 4. Real models

Open **Connect** in the office's side menu. Three ways to give the company models:

- **Claude:** **Sign in with Claude** opens Anthropic's own sign-in page for your Claude
  Console account (it runs Anthropic's CLI, `ant auth login`; install `ant` from
  github.com/anthropics/anthropic-cli/releases first). Or use an API key. Billed per token.
  This is the way Anthropic allows apps like this one to connect.
- **Claude plan (personal use, not approved by Anthropic):** seats run on your own Pro or
  Max plan through Claude Code on this computer. Install Claude Code, run
  `claude auth login` in a terminal, press **Check again**, then pick a *Claude plan* model
  for a seat. AI Corp never sees a password or token; it only asks `claude auth status`.
  Anthropic's Agent SDK terms do not allow third-party apps to use plan logins unless
  Anthropic approved them, so this is at your own risk to your Claude account: use it only
  for yourself. Runs with plan seats are refused unless the server is on 127.0.0.1, plan
  calls go one at a time, and `aicorp worker` needs `--parallel 1`. Claude Code's own tools,
  MCP servers, settings, hooks and CLAUDE.md are off for agent turns, so every action still
  passes AI Corp's gate. Budgets charge what the same model would cost on the API. If the
  plan's usage limit is reached, the turn fails with a plain message (wait for the reset or
  move the seats to Console models).
- **ChatGPT:** **Continue with ChatGPT** opens OpenAI's own sign-in in a new tab ("Sign in
  with ChatGPT", which OpenAI offers for locally run apps). Allow "Use your ChatGPT plan";
  agents then run on your plan's models, counted against your plan's limits (ChatGPT
  Settings > Usage). Open the office as `http://127.0.0.1:8765/` for this (OpenAI only
  redirects back to 127.0.0.1). Budgets still cap ChatGPT work at a notional
  $1 / $4 per million tokens.
- **Codex (builders on ChatGPT):** builder seats on a ChatGPT model work as Codex in the
  project folder, the way Claude plan builders work as Claude Code. Install Codex, run
  `codex login` in a terminal, then press **Check again** on the Codex card. Codex writes only
  inside the project folder but, unlike Claude's builder, has no list of allowed commands.
- **OpenAI API key:** paste it in the OpenAI card (or `aicorp account set-key --provider
  openai`). Any seat can then use OpenAI models, billed per token to your OpenAI account;
  builders on them run as Codex when it is installed. Builders on a Claude Console API key
  likewise run as Claude Code when it is installed. See docs/llm-router.md, "Which agent a
  builder gets".

Pick a model and effort for the CEO, the tester and everyone else in the same panel. From the
terminal (Claude only):

```bash
uv run aicorp account set-key          # hidden prompt; stored in the OS keyring
uv run aicorp account test             # one tiny Claude Haiku 5.5 call: latency and cost
uv run aicorp run "Build a URL shortener API with tests" --budget 2
```

Defaults: Claude Opus 5.5 for the CEO and tester, Claude Haiku 5.5 for everyone else; change
them per seat in the panel or with `AICORP_MODEL_STRONG` / `AICORP_MODEL_CHEAP`
(`ANTHROPIC_API_KEY` in the environment also works and wins over a saved key).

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
| `AICORP_OTEL_EXPORTER=console\|otlp` | OpenTelemetry traces |
| `AICORP_LLM_CACHE=<dir>` | response cache for tests and evals only |

After a crash, `aicorp resume <run_id>` continues a run from its last checkpoint.

## 9. Sandboxes per agent and a GitHub repo per project

Both are off until you switch them on.

```bash
export AICORP_SANDBOX_PER_AGENT=1          # one sandbox per agent, the tester always separate
export AICORP_SANDBOX_TOOLS=1              # builders and fixers get the sandbox_* tools
```

A sandbox here is a command runner in the project folder with its own scratch folder, not
an isolated container. A command that hits a limit (time, or the project folder's size) is
stopped and the agent is told which limit it hit.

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

**Easier: connect GitHub in the office** (docs/github-integration.md). Open Connect → GitHub,
follow "Set up the sign-in (once)" to register an OAuth app with Device Flow, paste its
Client ID, then press **Connect GitHub** and enter the code on github.com. After that every
project gets a private repo in your account, named after the project: AI Corp creates it,
builders and fixers push branches and open pull requests, the tester gates merges into
`main`, the latest state is always on `aicorp/snapshot`, and `main` gets the final state at
the end when nothing was merged. Each project also ships `VERIFIED_REPORT.md` (what the
tester really ran) and is reviewed for a README with run steps. The kill switch stops every
push. Agent code runs on your computer and could read the stored sign-in: to limit what it
could reach, use a fine-grained token limited to a separate organisation instead.

## 10. The office menu

The icons on the left open one panel at a time: Team, Activity, Meeting, Org, Costs, Memos
and, once the tester has spoken, Verdict. Badges show how many agents and memos there are, a
"!" when it is your turn in a meeting, and a warning when spend passes 80% of the cap. Esc
closes the panel. The address keeps your place (`...?run=<id>#costs`).

Two more icons appear once a run uses the new modules. **Sandbox** lists every agent's
sandbox with its limits, any limit it hit and whether it is still running (with a
reminder that agent code runs on your machine). **Repo**
shows the project repository, its branches and pushes, each pull request with its tester
status, anything that was refused and why, and whether access to the repository has been
revoked.
