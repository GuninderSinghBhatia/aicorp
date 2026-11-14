# AI CORPORATION: MASTER BUILD PROMPT

You are the **Lead Engineer** (orchestrator). The owner wants this project built fast, so you will split the work across multiple sub-agents running in parallel, then integrate it. This single file contains everything: your operating instructions (Part A), the spec (Part B), the system design (Part C) and the versioned build plan (Part D). Read all of it before doing anything.

---

# PART A: HOW YOU WORK

## A1. Operating rules

1. **Build one version at a time (V1, then V2, ...).** Start with V1. When a version's acceptance checks pass, **stop, give the human owner the version report (format in A5), and wait for their explicit approval before building the next version.** Never start V2 or V3 on your own.
2. **Do not ask the owner questions** unless you are truly blocked. For anything the docs leave open, choose the simplest option, and log it in `docs/decisions.md` as "builder's call: <what> because <why>".
3. **Do only what the version lists.** No extra features, no refactors of unrelated code.
4. **Contracts first, then parallel work, then integrate.** Never let sub-agents start in parallel before the shared contracts (Phase 0) are written and committed.
5. **Verify before claiming done.** Run the tests and the demo yourself. Report real results, not expectations.
6. **LangGraph moves fast.** Check the installed version's actual API (docs, `help()`, source) before using `StateGraph`, `Send`, `Command`, `interrupt` and checkpointers.
7. Everything uses a **fake LLM** (scripted responses) in automated tests. Real-model runs are demos only. Read model names and API keys from environment variables; never hard-code or log secrets.

## A2. Multi-agent execution model

**You MUST use multiple sub-agents working in parallel. Do not build the streams yourself.** Your job is to write the contracts, spawn the agents, integrate and review. In Phase 1, launch **all streams of the version in a single step** (one message, several agent calls at once) so they run at the same time, each in its own worktree or branch.

Use whatever multi-agent mechanism your environment gives you (Claude Code's Agent tool, VS Code agent mode with parallel or background agents, or similar). Only if you have confirmed that no sub-agent mechanism exists at all, tell the owner in one line and then run the streams one after another in the same order. Never silently fall back.

**Phases for every version:**

| Phase | Who | What |
|---|---|---|
| 0. Contracts | You (Lead) alone | Scaffold, shared models, interfaces (Python `Protocol`s or abstract classes with docstrings), DB schema, config, test fixtures (fake LLM). Commit. After this, these files are **frozen**. |
| 1. Parallel streams | Sub-agents, one per stream, in parallel | Each implements its own stream against the frozen contracts, with tests. |
| 2. Integration | Integration agent (or you) | Merge, wire the graph end to end, run the flow with the fake LLM. |
| 3. Review | Reviewer agent (fresh, did not write the code) | Reads the diff against the spec and acceptance checks. Reports gaps. Does not fix. |
| 4. Fix and demo | You | Fix gaps, run the demo, update `CHANGELOG.md` and `docs/decisions.md`, report to the owner. |

**Rules for parallel work:**
- **File ownership.** Each stream owns specific paths (tables below). A sub-agent may read anything but edits only its own paths plus its own tests. If it needs a change in a frozen or shared file, it writes the request in `docs/change-requests.md` and you decide.
- **Isolation.** Give each sub-agent its own git branch or worktree (`stream/<name>`). Merge into `main` in the order listed under each version.
- **No shared mutable state in the doc set.** Sub-agents do not edit the spec files.
- **Every stream ends with:** passing unit tests for its code, a 5-line summary of what it built, and a list of any assumptions.
- Keep each sub-agent's prompt short and specific (template in A4). Point it at the exact sections of this file it needs.

## A3. Work streams by version

Paths are relative to the repo root (`src/aicorp/...`). Section references (like "C 2.8") point to Part C.

### V1: Skeleton company

**Phase 0 (Lead):** `pyproject.toml`, `config.py`, `models/*` (C 2.2), `bus/event_log.py` interface, `governance/` interfaces, `runtime/llm.py` interface plus `FakeLLM` in `tests/fakes.py`, SQLite schema, CLI skeleton.

| Stream | Owns | Builds | Spec refs |
|---|---|---|---|
| S1 Data | `bus/`, `models/` impls, `tests/test_bus*.py` | Append-only event log, SQLite store, queries, memo and agent repos | C 2.3 |
| S2 Governance | `governance/`, `tests/test_governance*.py` | Ledger, price table, gate order, kill switch, caps. Test-first. | C 2.8 |
| S3 Runtime | `runtime/` | LangGraph graph, `CompanyState`, `dispatcher`, generic `agent_turn`, `llm.py` impl, checkpointer | C 2.4, 2.5, 2.12 |
| S4 Roles and tools | `roles/`, `tools/`, `workspace/` | CEO prompt and planner, tester role, workspace tools, sandboxed shell, `run_tests`, code company template | C 2.6, 2.9, 2.11, 2.13 |
| S5 CLI and e2e | `cli.py`, `tests/e2e/` | `run`, `approve`, `kill`, `events`; full fake-LLM end-to-end test; demo script | D V1 |

Merge order: S1, S2, S3, S4, S5. Then integration and review.

### V2: Living org

Phase 0 (Lead): extend contracts for `hire`, budgets tree, memo kinds, artifacts table.

| Stream | Owns | Builds |
|---|---|---|
| S1 Hiring | `tools/org_tools.py`, `governance/hiring.py` | `hire`, `request_retire`, all denial rules, hierarchical budgets, property tests |
| S2 HR | `governance/policies.py`, `roles/hr.py` | Freeze at 80%/70%, idle then retired, retirement summary memo, payroll report |
| S3 Collaboration | `runtime/dispatcher.py` (parallel `Send`), `models/memos.py` routing, rate limits | Peer-to-peer typed memos, artifact ids, spec-gap flow |
| S4 Templates and org view | `roles/templates/`, `cli.py` org commands | Save and load templates, `aicorp org` |
| S5 Evals | `evals/` | 10 golden tasks with hidden tests, runner, results table |

### V3: Meetings, tester hardening, second domain

| Stream | Owns | Builds |
|---|---|---|
| S1 Meetings | `meetings/` | Channel, round-robin, human seat via `interrupt()`, decision memo, milestone triggers |
| S2 Tester | `roles/tester.py`, `tools/test_runner.py` | Tests from frozen spec, hidden subset, lint/build checks, retry limit, rubric tester |
| S3 Content studio | `roles/templates/content_studio.yaml`, CEO template selection | Second domain and template selection |
| S4 Sandbox | `workspace/sandbox.py`, `docker/` | Docker per run, no network, limits |

### V4: Office UI and voice

| Stream | Owns | Builds |
|---|---|---|
| S1 API | `api/` | FastAPI, WebSocket/SSE event stream, REST for runs, org, memos, approvals, kill, meeting speech |
| S2 Frontend | `ui/` | Office view, org chart, cost panel, approvals, kill button, replay |
| S3 Voice | `ui/voice/`, `api/voice.py` | Speech to text for owner, text to speech for agents, push to talk |
| S4 Replay | `bus/replay.py`, `cli.py` replay | Replay from log with no LLM calls |

### V5: Production grade

| Stream | Owns | Builds |
|---|---|---|
| S1 Persistence | `bus/store.py` (Postgres), migrations | Postgres and Postgres checkpointer |
| S2 Security | `security/`, `docker/` hardening | Injection defense, least-privilege tools, auth, rate limits, hash-chained audit log |
| S3 Observability | `observability/` | OpenTelemetry, metrics, dashboard, alerts |
| S4 Caching and reliability | `runtime/cache.py`, `runtime/llm.py` | Response cache, prompt caching, retries, fallback model, resume |
| S5 Evals and CI | `evals/`, `.github/workflows/` | 30 golden tasks, regression gate, CI |

### V6: Scale and polish

| Stream | Owns | Builds |
|---|---|---|
| S1 Concurrency | `runtime/queue.py`, workers | Concurrent runs with isolated state and budgets |
| S2 Economics | `config.py`, evals | Per-role model routing, cost forecast before approval |
| S3 Memory and templates | `roles/`, `templates/` | Company handbook, template export/import with secrets scrubbed |

## A4. Sub-agent prompt template

Use this when you spawn a stream. Fill the brackets.

```
You are the [STREAM NAME] engineer on the AI Corporation project, version [V#].
Read: Part B (spec), Part C sections [list], Part D section for [V#] in AI_CORPORATION_MASTER_PROMPT.md.
Contracts are frozen: do not edit files outside your paths. Your paths: [list].
Build: [bullet list from the stream table].
Rules: tests first for governance code; use the fake LLM in tests; every state change must emit an event; do only what is listed; verify LangGraph APIs against the installed version.
If you need a change to a frozen file, append it to docs/change-requests.md and continue with a stub.
Finish with: tests passing (show command and result), a 5-line summary, and your assumptions.
```

Reviewer agent prompt: "You did not write this code. Compare the merged branch against Part B goals, Part C design and the V# acceptance checks. List gaps, bugs, missing events, and any way the kill switch, budget cap, depth or headcount limits could be bypassed. Do not fix anything."

## A4b. Ready-to-use V1 spawn prompts (launch all five together after Phase 0)

1. **S1 Data:** "You are the Data engineer, V1. Read Part C 2.2-2.3. Own `bus/` and model implementations. Build the append-only event log, SQLite store, queries, memo and agent repos, with tests. Only edit your paths. Finish with tests passing, a 5-line summary, assumptions."
2. **S2 Governance:** "You are the Governance engineer, V1. Read Part C 2.8. Own `governance/`. Tests first. Build the ledger with price table, the gate (kill switch, retired, agent budget, company cap in that order) and the kill switch. Only edit your paths. Finish with tests passing, a 5-line summary, assumptions."
3. **S3 Runtime:** "You are the Runtime engineer, V1. Read Part C 2.4, 2.5, 2.12. Own `runtime/`. Build the LangGraph graph (ceo_plan, human_gate with interrupt, apply_org, dispatcher, agent_turn, finish), CompanyState, the llm layer and the SQLite checkpointer. Verify LangGraph APIs against the installed version. Only edit your paths."
4. **S4 Roles and tools:** "You are the Roles and Tools engineer, V1. Read Part C 2.6, 2.9, 2.11, 2.13. Own `roles/`, `tools/`, `workspace/`. Build the CEO and tester roles, workspace tools, sandboxed shell with timeout, run_tests, and the code company template. The tester is protected and outside the CEO subtree."
5. **S5 CLI and e2e:** "You are the CLI and Integration-test engineer, V1. Read Part D V1. Own `cli.py` and `tests/e2e/`. Build run, approve, kill and events commands, plus a full fake-LLM end-to-end test and a demo script. Stub anything not merged yet."

Then run Phase 2 (integration), Phase 3 (a fresh reviewer agent), Phase 4 (fix and demo), then **stop and report to the human (A5)**. Do not start V2 until the human approves.

### V2 spawn prompts (only after the human approves V1; launch all five together after V2 Phase 0)

1. **S1 Hiring:** "You are the Hiring engineer, V2. Read Part C 2.7, 2.8. Own `tools/org_tools.py` and `governance/hiring.py`. Build `hire` and `request_retire` with every denial rule (caller can_hire and max_children, max_depth, max_agents, hiring freeze, budget carved from the parent's remaining budget, tools must be a subset of the caller's), hierarchical budgets (company, team, agent), and property tests proving no sequence of hires can exceed max_agents, max_depth or the company cap."
2. **S2 HR:** "You are the HR engineer, V2. Read Part C 2.8 (HR policies). Own `governance/policies.py` and `roles/hr.py`. Build hiring freeze at 80% of cap (off under 70%), idle then retired agents with a summary memo to the parent, protected agents never retired, and the HR payroll report. Deterministic code decides; the HR agent only writes the report."
3. **S3 Collaboration:** "You are the Collaboration engineer, V2. Read Part C 2.4, 2.5, 2.6. Own `runtime/dispatcher.py` and memo routing in `models/memos.py`. Build parallel fan-out with `Send`, typed peer-to-peer memos (task, spec_gap, review, question, answer), per-agent memo rate limits, artifact ids so memos reference files, and the spec-gap flow (builder to planner and back)."
4. **S4 Templates and org view:** "You are the Templates engineer, V2. Read Part C 2.13. Own `roles/templates/` and the org commands in `cli.py`. Build save-template and load-template for the code company, and `aicorp org <run_id>` printing the org tree with budgets, status and spend."
5. **S5 Evals:** "You are the Evals engineer, V2. Read Part C 2.17. Own `evals/`. Build 10 small golden code tasks each with a prompt, hidden tests and a budget, a runner, and a results table recording pass or fail, dollars, tokens, wall time, agents hired, memos sent, tester retries."

Then integration, a fresh reviewer, fixes, demo (a medium project where a spec gap and a sub-hire happen and HR freezes hiring past 80%), then **stop and report to the human. Do not start V3 until the human approves.**

### V3 spawn prompts (only after the human approves V2; launch all four together after V3 Phase 0)

1. **S1 Meetings:** "You are the Meetings engineer, V3. Read Part C 2.10. Own `meetings/`. Build a meeting channel with agenda, participants, round-robin turns, max_rounds, a human seat using `interrupt()` after each round (owner can speak or skip), a meeting.decision event and decision memo to the CEO, and milestone triggers (after planning, after first working build, before delivery)."
2. **S2 Tester:** "You are the Tester engineer, V3. Read Part C 2.9. Own `roles/tester.py` and `tools/test_runner.py`. Build tests written from the frozen spec before the build finishes, a hidden test subset the builder cannot read, lint and build checks, LLM review only after deterministic checks, the retry limit, and the rubric tester for non-code output (rubric generated at approval time and shown to the owner). The tester stays protected and outside the CEO subtree."
3. **S3 Content studio:** "You are the Second-domain engineer, V3. Read Part C 2.13 and Part B goals G2 and G10. Own `roles/templates/content_studio.yaml` and CEO template selection. Build the content studio template (script writer, video editor, social manager) and make the CEO choose or adapt a template from the prompt, so the same engine produces a different company."
4. **S4 Sandbox:** "You are the Sandbox engineer, V3. Read Part C 2.11. Own `workspace/sandbox.py` and `docker/`. Build a Docker container per run with no network, CPU and memory limits and the workspace mounted, keeping the subprocess runner as a dev fallback. Generated code must run only inside the container in V3 mode."

Then integration, a fresh reviewer, fixes, demo (one code prompt and one content-studio prompt, with the owner speaking in a mid-run meeting), then **stop and report to the human. Do not start V4 until the human approves.**

For V4 to V6, write equivalent prompts from the stream tables in A3 using the template in A4, and apply the same stop-and-approve rule.

## A5. Finish of each version and the approval gate

A version is finished when: acceptance checks (Part D) pass; tests are green; every state change emits an event; `CHANGELOG.md` and `docs/decisions.md` are updated; the demo has been run.

Then **stop and send the human a version report** and wait. The report is short and has these parts:
1. **Built:** what works now, in plain words.
2. **Demo:** the exact command to run it and what the human should see.
3. **Proof:** test command and result, acceptance checks passed or not (be honest about any that failed or were skipped).
4. **Calls I made:** the builder's calls from `docs/decisions.md`.
5. **Known gaps and risks.**
6. **Next:** what the next version will build, ending with "Approve to start V[next]?"

Do not begin the next version, create its branches, or spawn its agents until the human replies with approval. If the human asks for changes, fix them within the current version and report again.

---

# PART B: SPEC

Status: draft for owner approval. Date: 2026-11-15. Working name: "AI Corporation" (rename freely).
Reader: a builder (Claude Code) who has not seen the conversation. (In this single file: Part B, then Part C, then Part D.)

## 1. Intent

Build a framework where one prompt goes to a CEO agent and a whole company of AI agents delivers the result. The owner acts as the client: they hand over a project and get back a deliverable, the way they would hire an outside company.

The CEO designs the company from the prompt. A code project gets planner, builder, fixer and tester. A content studio gets a script writer, video editor and social manager. Any team member can hire its own sub-agents. One HR agent spans every team and keeps token spend under control.

Why it exists: the owner is building it for the love of the game (learning, craft, a system that feels alive). It is not a product, not a startup, and not a portfolio requirement. Optimize for understanding and elegance over speed to market.

## 2. Goals

| # | Goal |
|---|------|
| G1 | One prompt in, one deliverable out. The owner is the client. |
| G2 | The CEO writes the org chart (as data) for the prompt, and the owner approves it before work starts. |
| G3 | Hiring is a tool call. Any agent with `can_hire` can hire sub-agents, within spawn limits (depth, headcount, budget). |
| G4 | One HR agent, consistent across all teams, owns agent lifecycle: hiring freeze, token payroll, retiring stale or idle agents. |
| G5 | An independent tester branch. It does not report to the team it checks, and neither the CEO nor HR can overrule or remove it. |
| G6 | Teams collaborate peer to peer by passing typed state and shared files (for example builder tells planner "spec is missing X"). Not just top-down delegation. |
| G7 | Strategy meetings at milestones, with the human taking part. |
| G8 | A UI showing the company as an office: agents seated, the human seated among them. Voice in and out for meetings. |
| G9 | A kill switch that stops everything. |
| G10 | Company templates: saved org charts that a later prompt can start from. |
| G11 | Event-first core: every action is an event on one log (see design doc). |

## 3. Non-goals (decided by the owner, do not build)

Union or complaint mode. Layoffs and agent merging. Dynamic reorganization mid-run. Competing companies on one prompt. A marketplace. Multi-tenant SaaS.

## 4. Anti-goals (a failure even if it technically works)

- Runaway token spend. If a run cannot be bounded in cost, it is broken.
- Agents faking progress, or the tester grading its own team's homework.
- Unbounded hiring trees ("agent soup") where nothing ships.
- A chatty company: lots of messages, no deliverable.

## 5. Constraints

- Python. Built on LangGraph (owner's choice; use LangGraph 1.x and verify its current API when building).
- Model-agnostic: any LLM provider through LangChain chat-model interfaces. Model is configurable per role.
- Engine first and headless (CLI). The office UI comes after the engine works.
- First demo domain: a code project, because the tester gets objective pass/fail. Second domain: content studio, to prove the CEO can design a different team.

## 6. Existing work (market scan, Nov 2026)

This idea is not new, which is fine given the intent. Know the neighbours:

| Project | What it is | Overlap with us |
|---|---|---|
| Paperclip | Open-source Node.js and React platform that wraps agents in a company: org charts, job titles, budgets, goals, tickets, audit logs, portable company templates. Launched March 2026, tens of thousands of GitHub stars. | Closest match: CEO hires agents, budgets, templates. It says it is not an agent framework and has no chat interface. |
| OneManCompany | Open-source "OS" for AI companies, with a retro office UI where agents sit at desks, hold meetings, and a talent market for agents. Also published as a research paper. | Closest on the office UI, meetings and self-organizing org. |
| Boletus | Python package: CEO agent that hires a team over Slack, using Claude CLI. | CEO hiring workers, dynamic hiring. |
| MetaGPT, ChatDev | Fixed software-company role pipelines (PM, architect, engineer, QA) with set procedures. | Roles are hard-coded for code, not designed by a CEO from the prompt. |
| CrewAI, AutoGen, LangGraph | General agent frameworks. You design the teams by hand. | LangGraph is our runtime. |

Where this project can be different (the owner decides how much this matters):
1. LangGraph-native, Python, with an event-first core (replay, kill switch, UI all read one log).
2. HR plus token governance as a first-class feature (hiring freeze, payroll, retirement), shared across all teams.
3. An independent tester branch that no one in the company can overrule.
4. Real human participation in strategy meetings, with voice.

Study Paperclip and OneManCompany for ideas. Do not copy their code or branding.

## 7. Approaches considered

| Approach | Trade-off |
|---|---|
| A. Thin custom core, no framework | Maximum learning, but all orchestration, persistence and human-in-the-loop must be hand-built. |
| B. Build on LangGraph (picked by the owner) | Free checkpointing, streaming, interrupts, parallel fan-out. Cost: LangGraph graphs are fairly static, so runtime hiring needs care (see design doc: agents are data, the graph is fixed). |
| C. Event-first core | One event log feeds HR, kill switch, tester and UI. **Owner's pick: B with the event-first layer on top of it.** The event layer is the builder's and Claude's design call, accepted by the owner in conversation. |

## 8. Decisions and calls

Owner decided:
- LangGraph. Code project first. Templates yes. Strategy meetings with the human yes. Office UI and voice yes. Tester independent yes. Kill switch yes. Hiring freeze yes. Token payroll yes. CEO-designed team yes.

Claude's calls (owner can overturn):
- Event-first architecture on top of LangGraph.
- Agents are rows of data executed by one generic worker node; hiring never recompiles the graph.
- Default limits: depth 2 below the CEO, 12 agents per company, a spend cap per company, team and agent.
- UI after engine. Python only. Docker sandbox from V3.
- HR retires idle or stale agents (kept from the owner's original idea). Performance reviews and promotions are **not** built, based on the owner's "we don't need that". Reconfirm with the owner if unsure.

## 9. Versions (detail in Part D)

V1 headless skeleton company that builds a small program. V2 living org: recursive hiring, HR, budgets, peer-to-peer handoffs. V3 meetings, independent tester, second domain, Docker sandbox. V4 office UI and voice. V5 production grade: security, observability, caching, evals dataset, Postgres. V6 scale and polish.

## 10. Advice to the builder and owner

1. Prove the loop with a fixed team first (V1), then let the CEO design teams. Dynamic everything on day one hides bugs.
2. Cap depth at 2 and headcount at 12. Every extra agent multiplies cost and coordination overhead.
3. Pass summaries and artifacts between agents, not raw transcripts. Memos carry file references, not pasted content.
4. Use cheap models for workers and routine checks, a strong model for the CEO and tester.
5. Tester ground truth: run real tests and record real exit codes before any LLM opinion.
6. Even in V1, run generated code in a throwaway directory with a timeout. Docker comes in V3.
7. Track tokens and dollars from the first LLM call. Retrofit is painful.
8. Keep an eval set of tasks early (V2). It is what tells you whether a change helped.
9. Check LangGraph's current docs before using its APIs: the library moves fast.

## 11. Open items for the owner

- Confirm: performance reviews and promotions are dropped, and HR retiring idle agents stays.
- How much of the differentiation in section 6 matters to you? It decides how hard we lean on HR governance and the tester.


---

# PART C: SYSTEM DESIGN (HLD + LLD)

Read Part B first. This file is the architecture. Version scoping lives in Part D; each section says which version introduces it.

# Part 1: High-Level Design

## 1.1 Principles

1. **Event-first.** Every meaningful action is an immutable event appended to one log. State is derived; the log is the truth.
2. **Agents are data, the graph is fixed.** An agent is a row (`AgentSpec`). One generic LangGraph worker node runs any agent. Hiring inserts a row; it never recompiles a graph.
3. **Governance before action.** Every LLM call and tool call passes a gate: kill switch, hiring freeze, budget.
4. **Independent verification.** The tester sits outside the CEO's chain of command.
5. **Small messages, shared files.** Agents exchange typed memos that point to artifacts in a shared workspace.
6. **Bounded by construction.** Depth, headcount, steps, time and money all have hard limits.

## 1.2 Component diagram

```
                      Owner (CLI in V1, Office UI in V4)
                         |  prompt / approvals / meeting speech / kill
                         v
   +--------------------------------------------------------------+
   |                 COMPANY RUNTIME (LangGraph)                  |
   |                                                              |
   |  ceo_plan -> human_gate(interrupt) -> dispatcher             |
   |                                          | Send (parallel)   |
   |                              +-----------v-----------+       |
   |                              |  agent_turn (generic) |<--+   |
   |                              +-----------+-----------+   |   |
   |                    governance_gate (before every call)   |   |
   |                                          |               |   |
   |                     hr_check -----> dispatcher ----------+   |
   |                                                              |
   |  tester_branch (separate, reports to owner)  meeting_node    |
   +------+---------------------+------------------+--------------+
          |                     |                  |
          v                     v                  v
   +-------------+      +---------------+   +---------------+
   |  EVENT LOG  |<-----|  LEDGER/POLICY|   |  WORKSPACE    |
   | (append-only)|     | budget, freeze|   | files+sandbox |
   +------+------+      +---------------+   +---------------+
          | subscribe
          v
   Office UI (WS/SSE)   Metrics/Traces   Replay   Kill switch watcher
```

## 1.2b Diagrams (code project walkthrough)

Four walkthrough diagrams exist as images in `docs/diagrams/` (optional reference): owner and CEO, CEO designs company, agents hire sub-agents, teams collaborate.

1. Owner gives one prompt to the CEO agent.

2. The CEO designs the company; HR and the independent Tester are created outside the team.

3. Team members hire sub-agents, limited by depth, headcount and budget.

4. Teams collaborate through memos, a shared workspace, independent testing and a strategy meeting.

## 1.3 Main flow (code project)

1. Owner submits prompt. Event `run.started`.
2. `ceo_plan`: CEO (strong model) reads the prompt and any matching template, emits an **OrgChart proposal** and a **spec + acceptance criteria**. Event `org.proposed`.
3. `human_gate`: LangGraph `interrupt()` shows the org chart and spec to the owner. Owner approves or edits. Event `org.approved`.
4. Hires are applied (rows inserted, budgets allocated). The tester is created here as a **protected** agent outside the CEO subtree.
5. `dispatcher` loops. Each superstep it finds agents with unread memos and fans out `agent_turn` via `Send`, in parallel.
6. In `agent_turn`, an agent reads its inbox, works with its tools (files, shell, hire, memo), and writes memos and artifacts.
7. After each superstep, `hr_check` applies policies (freeze, idle retirement).
8. When the CEO declares done, `tester_branch` runs against the final artifacts. Verdict event `test.verdict`. Fail goes back to the CEO as a memo (bounded retries). Pass triggers `run.finished` and delivery to the owner.
9. At milestones (after planning, after first working build, before delivery), `meeting_node` runs a strategy meeting with the human seat.

## 1.4 Key decisions

| Decision | Why | Risk and mitigation |
|---|---|---|
| Fixed graph, agents as data | LangGraph graphs are compiled; runtime hiring would force recompiles | Generic worker must be flexible: prompts, tools and model all come from `AgentSpec` |
| State holds pointers, DB holds content | Keeps checkpoints small and fast | Need clear ids; use ULIDs |
| Peer-to-peer memos, no direct calls | Auditable, replayable, works for the UI | Memo storms; mitigate with per-agent rate limits and `requires_response` |
| Tester outside chain of command | Prevents self-grading | Owner is the only party who can modify the tester |
| Governance gate as one function | One place to enforce kill/freeze/budget | Must wrap every LLM and tool call, test that nothing bypasses it |

## 1.5 Non-functional targets (final target is V5; earlier versions partially)

Bounded cost per run (hard stop at cap). Every run replayable from the log. A killed run halts within one LLM call. No secret ever appears in events or logs. Failure of one agent does not crash the run (retry, then escalate to manager).

---

# Part 2: Low-Level Design

## 2.1 Repository layout

```
aicorp/
  pyproject.toml
  src/aicorp/
    config.py                 # settings, defaults, limits
    models/
      org.py                  # AgentSpec, OrgChart, Limits
      events.py               # Event, EventType
      memos.py                # Memo, MemoKind
      budget.py               # Budget, LedgerEntry
    bus/
      event_log.py            # append(), query(), subscribe()
      store.py                # SQLite (V1) / Postgres (V5) repos
    runtime/
      graph.py                # builds the LangGraph StateGraph
      state.py                # CompanyState (TypedDict)
      agent_turn.py           # generic worker node
      dispatcher.py           # inbox scan, Send fan-out
      llm.py                  # model factory, usage extraction, retries, cache hook
    governance/
      gate.py                 # kill switch + freeze + budget check
      ledger.py               # charge(), remaining()
      policies.py             # hiring freeze, idle retirement
      killswitch.py
    roles/
      ceo.py  hr.py  tester.py
      templates/              # code_company.yaml, content_studio.yaml
    tools/
      workspace.py            # read/write/list files
      shell.py                # sandboxed command run
      org_tools.py            # hire, request_retire, send_memo, read_inbox
      test_runner.py          # run tests, return exit code + output
    meetings/
      meeting.py              # channel, turn policy, human seat
    cli.py                    # run, approve, kill, replay, events
    api/                      # V4: FastAPI, WS/SSE
  tests/  evals/  docs/
```

## 2.2 Data models (pydantic)

```python
class Limits(BaseModel):
    max_depth: int = 2
    max_agents: int = 12
    max_children_per_agent: int = 4
    company_budget_usd: float
    max_steps_per_agent_turn: int = 15
    max_supersteps: int = 60
    max_tester_retries: int = 3

class AgentSpec(BaseModel):
    id: str                      # ULID
    name: str
    role: str                    # "builder", "script_writer", ...
    team: str
    parent_id: str | None        # None for CEO; tester has reports_to="owner"
    reports_to: str              # agent id or "owner"
    system_prompt: str
    tools: list[str]             # allowlist of tool names
    model: str                   # e.g. provider:model
    budget_usd: float
    can_hire: bool = False
    max_children: int = 0
    depth: int
    protected: bool = False      # tester, HR: cannot be retired by company agents
    status: Literal["active","idle","retired"] = "active"
    created_at: datetime
    last_active_at: datetime

class Memo(BaseModel):
    id: str
    kind: Literal["task","spec_gap","review","status","question","answer","decision"]
    from_id: str
    to_id: str                   # agent id, "team:<name>", or "channel:<id>"
    subject: str
    body: str                    # short; long content goes to artifacts
    artifact_refs: list[str] = []
    requires_response: bool = False
    thread_id: str
    created_at: datetime
    read_at: datetime | None = None
```

## 2.3 Event log

Table `events(id, ts, company_id, run_id, type, actor_id, target_id, payload_json, tokens_in, tokens_out, cost_usd, parent_event_id)`. Append only: no UPDATE or DELETE ever. Later (V5) add a hash chain column: `hash = sha256(prev_hash + canonical_event)` for tamper evidence.

Event types:

```
run.started  run.finished  run.failed
org.proposed org.approved
agent.hired  agent.retired agent.idle
memo.sent    memo.read
llm.call     tool.call     tool.denied
artifact.written
test.started test.verdict
budget.charged budget.warning budget.exceeded
freeze.on    freeze.off
meeting.started meeting.message meeting.decision
human.interrupt human.reply
killswitch.engaged
```

`event_log.subscribe(filter)` returns an async iterator (in V1 polling the table by id is acceptable; V4 adds an in-process pub/sub feeding WebSocket).

Other tables: `agents`, `memos`, `ledger(agent_id, run_id, tokens, usd)`, `artifacts(id, path, sha256, author_id, run_id)`, `runs`, `templates`.

## 2.4 LangGraph mapping

```python
class CompanyState(TypedDict):
    run_id: str
    goal: str
    phase: Literal["planning","building","testing","meeting","done","halted"]
    superstep: int
    pending_agent_ids: list[str]   # pointers only
    last_verdict_id: str | None
```

Nodes: `ceo_plan`, `human_gate` (calls `interrupt()`), `apply_org`, `dispatcher`, `agent_turn`, `hr_check`, `tester_branch`, `meeting_node`, `finish`.

- `dispatcher` returns `[Send("agent_turn", {"agent_id": a}) for a in agents_with_unread_memos]`, or routes to `tester_branch` when the CEO has declared done, or to `finish`.
- `agent_turn` runs one agent's bounded loop (max steps) and returns a small state delta.
- Use `Command(goto=..., update=...)` for routing with updates.
- Use a durable checkpointer: `SqliteSaver` in V1, Postgres saver in V5. `interrupt()` requires a checkpointer.
- Use `graph.stream_events` / stream modes to forward step updates into the event log.
- Tester is a **separate compiled graph** invoked by `tester_branch` with read-only workspace access and its own prompt, so it cannot be influenced by team state.

## 2.5 The generic worker: `agent_turn(agent_id)`

```
1. spec = load AgentSpec
2. gate.check(spec)                         # kill / freeze / budget; may abort turn
3. inbox = unread memos for spec.id         # mark read_at, emit memo.read
4. build messages: spec.system_prompt + company context + inbox + workspace summary
5. loop up to limits.max_steps_per_agent_turn:
     gate.check(spec)
     resp = llm.call(spec.model, messages, tools=spec.tools)   # emits llm.call, ledger.charge
     if resp has tool calls: run each via tool layer (emits tool.call), append results
     else: break
6. update last_active_at; return small delta
```

Prompt contract for every agent: who you are, who you report to, your budget, available tools, the rule "reference files by artifact id, keep memos under 200 words", and "if blocked by missing spec details, send a `spec_gap` memo to the author of the spec".

## 2.6 Tools (each tool checks `spec.tools` allowlist)

| Tool | Signature | Notes |
|---|---|---|
| `send_memo` | `(to, kind, subject, body, artifact_refs, requires_response)` | Rate-limited per agent per superstep |
| `read_inbox` | `()` | Normally preloaded |
| `write_file` / `read_file` / `list_files` | workspace-relative paths | Path traversal blocked; writes emit `artifact.written` |
| `run_shell` | `(cmd, timeout)` | Sandbox only, no network |
| `run_tests` | `(target)` | Tester's main tool; returns exit code and output |
| `hire` | `(role, team, system_prompt, tools, model, budget_usd, can_hire)` | See 2.7 |
| `request_retire` | `(agent_id, reason)` | Managers may request for their own reports; HR decides |

## 2.7 Hiring (`hire` tool)

Denied (event `tool.denied`) if any of:
- caller `can_hire` is false, or caller children >= `max_children`;
- new depth > `max_depth`, or active agents >= `max_agents`;
- **hiring freeze** is on;
- `budget_usd` > caller's remaining budget minus a reserve (budgets are allocated *from the parent's budget*, so the tree can never exceed the company cap);
- requested tools are not a subset of the caller's tools.
Otherwise insert `AgentSpec`, emit `agent.hired`, give the new agent its first task memo.

## 2.8 Governance

**Ledger**: after every `llm.call`, `charge(agent_id, tokens_in, tokens_out)` computes dollars from a model price table (config) and writes `budget.charged`. Budgets are hierarchical: company cap, then team, then agent.

**Gate** `gate.check(spec)` in order:
1. Kill switch engaged for the run: raise `Halted`.
2. Agent status retired: abort.
3. Agent remaining budget <= 0: emit `budget.exceeded`, abort turn, send escalation memo to manager.
4. Company spend >= 100% of cap: halt run (graceful, emits `run.failed` with reason).

**HR policies** (`hr_check`, deterministic code first, LLM HR agent only for judgment calls):
- Spend >= 80% of company cap: `freeze.on` (hiring denied). Back under 70%: `freeze.off`.
- An agent with no events and no unread memos for N supersteps becomes `idle`; idle for M more supersteps: `retired`. A retirement writes a summary memo to the parent (what the agent knew) so knowledge is not lost.
- Protected agents (tester, HR) are never retired by policy.
- HR agent (LLM) produces a short periodic payroll report: spend per team, top spenders, who is idle. This is a report, not a decision maker.

**Kill switch**: a single flag per run in the DB, mirrored in memory. Checked by the gate before every LLM and tool call. `aicorp kill <run_id>` sets it and writes `killswitch.engaged`. In-flight async tasks are cancelled. A kill is a hard stop; resuming creates a new run from the last checkpoint only by explicit owner action.

## 2.9 Independent tester

- AgentSpec has `reports_to="owner"`, `protected=True`, outside the CEO subtree. CEO and HR tools cannot touch it.
- Input: the approved spec and acceptance criteria (frozen at `org.approved`), plus read-only access to the workspace. It does **not** see team memos.
- Procedure: (1) the tester writes tests from the spec **before** the builder finishes, and keeps a hidden subset the builder cannot see (V3); (2) run deterministic checks: tests, lint, build; (3) only then an LLM review against acceptance criteria.
- Output: `test.verdict` event with `passed`, real exit codes, and a failure list. The verdict is delivered to the CEO as a memo and to the owner directly. The CEO cannot edit or delete a verdict.
- Retry: at most `max_tester_retries`; after that the run ends as `failed` with the verdict surfaced to the owner.
- For non-code domains (V3 onward): the tester generates a rubric from the prompt at approval time, the owner can review the rubric, then scores output against it.

## 2.10 Meetings

A meeting is a channel with: agenda, participants, turn policy (round-robin), `max_rounds`, and a **human seat**. After each round the node calls `interrupt()` offering the owner a chance to speak (typed in V1, voice in V4) or skip. A final `meeting.decision` event and a `decision` memo go to the CEO. Triggered after planning, after first working build, and before delivery (configurable).

## 2.11 Workspace and sandbox

Per run directory `workspaces/<run_id>/` shared by all agents (a git repo so history is free). V1: commands run via subprocess in that directory with a timeout and output cap (not a security boundary; document it). V3: Docker container per run, no network, CPU and memory limits, workspace mounted. V5: harden (non-root, seccomp, read-only root, optional gVisor).

## 2.12 LLM layer

`llm.py` exposes `call(model, messages, tools)`. Uses LangChain `init_chat_model` for provider independence. Extracts token usage from response metadata. Retries with backoff on transient errors. Hooks for the cache (V5). Role to model mapping in config (strong model for CEO and tester, cheaper for workers and HR reporting).

## 2.13 Templates

YAML files describing an org chart skeleton and role prompts: `code_company.yaml`, `content_studio.yaml`. `ceo_plan` receives the closest template (selected by an LLM classifier call or by the owner with `--template`) and adapts it. After a successful run the owner can save the approved org chart as a new template (`aicorp save-template <run_id>`).

## 2.14 Observability (V1 basic, V5 full)

V1: JSON structured logs plus the event log; CLI `aicorp events <run_id>` and `aicorp replay <run_id>`. V5: OpenTelemetry traces (one trace per run, span per agent turn and LLM call), metrics (tokens and dollars per agent, per team, per run; success rate; retries; hires and retirements), optional Langfuse or LangSmith export, alerts on spend.

## 2.15 Security (V5, with V1 hygiene)

V1 hygiene: secrets only from environment, never logged; path traversal blocked; tool allowlists. V5: treat all tool output and web content as untrusted (prompt-injection defense: tools return data in marked blocks; high-risk tools need approval); per-role least-privilege tools; hash-chained audit log; auth on API and UI; rate limits; dependency scanning; spend alerts.

## 2.16 Caching (V5)

1. LLM response cache for deterministic evals and tests, keyed by model plus prompt hash (dev and CI only, never in production runs unless explicit).
2. Provider prompt caching for the long shared system prompt prefix.
3. Memoized summaries of long artifacts so agents read summaries, not whole files.

## 2.17 Evals and dataset (V2 starter, V5 full)

`evals/tasks/*.yaml`: golden tasks, each with a prompt, a hidden test suite and a budget. Start with about 10 small code tasks (todo CLI, markdown to HTML, URL shortener API, ...), grow to about 30 with rising difficulty. Metrics per run: pass or fail, dollars, tokens, wall time, agents hired, memos sent, tester retries. Results stored in a table and compared across commits; a regression gate fails CI if pass rate or cost worsens beyond a threshold. Later add a rubric-scored set for the content studio. Keep every run's event log as the trace dataset for analysis.

## 2.18 Testing strategy for the framework itself

Unit tests: models, ledger math, gate ordering, hire denial rules, policies. Integration tests with a **fake LLM** (scripted responses) that exercise full flows: hire, memo, freeze, kill, retire, tester verdict. A small number of real-model smoke tests, marked and optional. Property test: no sequence of hires can exceed the company budget or `max_agents`.


---

# PART D: BUILD PLAN (versions V1 to V6)

For the builder (Claude Code). Read Parts B and C first. Build one version at a time. **Do not start the next version until the current version's acceptance checks pass and the owner has seen the demo.** Do only what the version lists; no extras.

## How to work

- Verify LangGraph's current API (docs or installed package) before using `StateGraph`, `Send`, `Command`, `interrupt`, checkpointers. Do not rely on memory.
- Test-first for the governance code: ledger, gate, hire rules, policies, kill switch.
- Use a **fake LLM** (scripted responses) for all automated tests; real-model runs are demos and optional smoke tests.
- Every action writes an event. If you add behavior without an event, you broke the design.
- Commit after each milestone with a clear message. Keep a `CHANGELOG.md`.
- Anything the docs leave open: choose the simplest option, record it in `docs/decisions.md` as "builder's call", and mention it in the demo summary.

---

## V1: Skeleton company (headless demo)

**Goal:** prove the loop. One prompt, a small fixed-shape company, a passing program out.

Build:
1. Project scaffold, config with `Limits` defaults, SQLite store.
2. Models: `AgentSpec`, `Memo`, `Event`. Append-only event log with `append`, `query`.
3. LLM layer: provider-agnostic, usage extraction, per-role model config.
4. Ledger and governance gate: budget charge after each LLM call, kill switch, per-run cap.
5. Graph: `ceo_plan` -> `human_gate` (interrupt) -> `apply_org` -> `dispatcher` -> `agent_turn` -> `finish`. SQLite checkpointer.
6. CEO proposes an org chart (planner, builder, fixer) plus spec and acceptance criteria. Owner approves in the CLI.
7. Workspace per run (git repo) and subprocess shell with timeout.
8. Tester as a protected agent outside the CEO subtree running real tests (basic version).
9. CLI: `run`, `approve`, `kill`, `events`.
10. Fake-LLM integration test for the full flow.

**Demo:** `aicorp run "Build a CLI todo app in Python with add, list, done"` ends with passing tests, a cost report, and a full event log.

**Acceptance checks:**
- Run stops and reports failure if spend reaches the cap.
- `aicorp kill` halts a live run within one LLM call.
- The tester verdict contains real exit codes and the CEO has no tool that can edit it.
- Every state change appears in `events`.

## V2: Living org

**Goal:** recursive hiring, HR, budgets, peer-to-peer collaboration.

Build:
1. `hire` and `request_retire` tools with all denial rules (depth, headcount, budget from parent, tool subset, freeze).
2. Hierarchical budgets (company, team, agent). Allocation from the parent's budget.
3. HR policies: hiring freeze at 80% of cap (off under 70%), idle then retired agents, retirement summary memo to the parent. HR agent writes a payroll report.
4. Typed memos with peer-to-peer routing (`spec_gap`, `review`, `question`, `answer`). Memo rate limits.
5. Shared workspace artifacts with ids; memos reference artifacts.
6. Parallel fan-out with `Send` in the dispatcher.
7. Org chart persisted and viewable via CLI (`aicorp org <run_id>`), plus company template save and load for the code company.
8. Eval starter: 10 golden code tasks with hidden tests; a script to run them and store results.

**Demo:** a medium project (for example a URL shortener API with tests) where a builder hits a missing spec detail, sends a `spec_gap` to the planner, the planner answers, and the builder hires an intern for a sub-task; HR freezes hiring when spend passes 80%.

**Acceptance checks:**
- Property test: no sequence of hires exceeds `max_agents`, `max_depth` or the company cap.
- A retired agent's knowledge shows up as a memo to its parent.
- Eval script runs and stores pass rate, cost, tokens, hires, memos.

## V3: Meetings, tester hardening, second domain

**Goal:** the human joins meetings; the tester gets stricter; prove the CEO can design a different company.

Build:
1. Meeting node: agenda, participants, round-robin, `max_rounds`, human seat via `interrupt()`, `meeting.decision` event, decision memo to CEO. Milestone triggers (after planning, after first build, before delivery).
2. Tester: writes tests from the frozen spec before the build finishes; hidden test subset; lint and build checks; LLM review after deterministic checks; retry limit.
3. Rubric tester for non-code output: rubric generated at approval time, owner can review it.
4. Content studio template (script writer, editor, social manager) and a CEO that selects or adapts a template from the prompt.
5. Docker sandbox per run, no network, resource limits. Subprocess runner stays as a dev fallback.

**Demo:** same engine, two prompts: a small code project and "create a content studio plan: 3 short-video scripts and posting schedule for a football-analytics channel". Different teams appear. The owner speaks in a mid-run meeting.

**Acceptance checks:**
- The builder cannot read hidden tests; CEO cannot alter a verdict.
- Meeting transcript and decision are in the event log.
- Generated code runs only inside the container.

## V4: The office (UI and voice)

**Goal:** see the company live and take part.

Build:
1. API (FastAPI) with WebSocket or SSE streaming of events; endpoints for runs, org chart, memos, approvals, kill, meeting speech.
2. Web UI: office view with agents seated by team, the human seat, live status (working, idle, blocked), message bubbles from memos, org chart panel, cost panel, approval dialogs, big kill button.
3. Meeting view with transcript and the owner's input box.
4. Voice: speech to text for the owner, text to speech for agents in meetings. Push to talk first.
5. Replay mode: scrub through a finished run using the event log.

**Demo:** run the V3 demo in the browser; approve the org chart, speak in a meeting, and hit kill on another run.

**Acceptance checks:**
- UI state is derived only from the event stream (no hidden state).
- Kill button halts a run from the UI.
- Replay reproduces what happened without calling any LLM.

## V5: Production grade

**Goal:** safe, observable, cheap to run, measurably better.

Build:
1. **Persistence:** Postgres for events, agents, memos, ledger; Postgres checkpointer; migrations.
2. **Security:** prompt-injection defense (untrusted tool output marking, approvals for risky tools), least-privilege tools per role, secrets management, auth on API and UI, rate limits, hardened sandbox (non-root, seccomp, read-only root), hash-chained audit log, dependency scanning.
3. **Observability:** OpenTelemetry traces (run, agent turn, LLM call), metrics (tokens and dollars per agent, team, run; success rate; retries; hires and retirements), structured logs with run ids, optional Langfuse or LangSmith export, spend and failure alerts, a dashboard.
4. **Caching:** LLM response cache for tests and evals, provider prompt caching, artifact summary cache.
5. **Reliability:** retries with backoff, idempotent tool calls, timeouts everywhere, graceful degradation when a model is down (fallback model), run resume from checkpoint.
6. **Evals and dataset:** grow to about 30 golden tasks across difficulty levels, rubric-scored content tasks, regression gate in CI on pass rate and cost, stored run traces as a dataset.
7. **CI/CD:** lint, types, unit and integration tests with fake LLM, container build, eval smoke run.

**Acceptance checks:**
- A full run's trace is viewable end to end; spend per agent matches the ledger.
- A prompt-injection test (hostile file content telling an agent to exfiltrate secrets) fails to leak anything.
- CI blocks a change that drops eval pass rate or raises cost beyond threshold.
- Runs resume correctly after a process restart.

## V6: Scale and polish

**Goal:** many runs, better economics, shareable setups.

Build: queue and worker processes for concurrent runs; per-role model routing tuned from eval data; template export and import (with secrets scrubbed); template library UI; cost forecasting before approval ("estimated cost for this org chart"); long-run memory of company handbook (lessons learned from past runs, written by HR or CEO at run end); docs and a public demo run.

**Acceptance checks:** multiple concurrent runs do not share state or budgets; forecast within a reasonable band of actual spend across the eval set.

---

## Definition of done (every version)

Acceptance checks pass; tests green; events cover every state change; demo recorded or transcribed; CHANGELOG and `docs/decisions.md` updated; owner has seen the demo.

