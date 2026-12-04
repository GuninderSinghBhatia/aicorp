# Workers, Orchestration Models and PR Flow (AI Corp, coding only)

## 1. Scope: coding only
- AI Corp builds software projects only. Removed: the content-studio and other company templates.
- Fixed core roles: CEO, HR, Planner, Builder, Fixer, Tester, Reviewer.
- "Done" means: tests pass, CI is green, PRs are merged, README and verified report are written.

## 2. Two layers
| Layer | Job | Built with |
|---|---|---|
| Orchestration | CEO, HR, org chart, routing, state, budget | LangGraph (model-agnostic) |
| Workers | Write, fix and test code inside sandboxes | Claude Code agent or Codex agent |

Workers are not custom-built coding agents. Each worker is a Claude Code or Codex agent running in its own sandbox and git worktree, driven by LangGraph.

## 3. Sign-up decides the worker type
| User signs up with | Workers available |
|---|---|
| Claude login | Claude Code workers |
| OpenAI login | Codex workers |
| Both | Mixed; the CEO picks per task |

- Per-agent model selection: the user can set the model for each role (e.g. Builder = Claude Sonnet, Reviewer = Codex).
- Default if the user does not choose: HR and the router assign the cheapest capable model per task.
- Open check: confirm each provider's terms allow plan logins (Claude Pro, OpenAI) to power a third-party cloud framework. If not, fall back to API keys.

## 4. Orchestration model selection
The user chooses which model runs each orchestration role:
| Role | Needs | Suggested model tier |
|---|---|---|
| CEO (team design, planning) | Strongest reasoning | Top tier |
| Planner / spec | Strong reasoning | Top or mid tier |
| Reviewer | Strong, independent of the Builder's model | Mid or top tier, a different model from the Builder |
| HR (state, cleanup, token spend) | Light | Cheap tier |
| Router | Light | Cheap tier |

Rules:
- Reviewer and Tester use a different model or provider than the Builder to avoid a self-grading blind spot.
- Dynamic LLM routing and guardrails enforce the token budget.

## 5. PR flow (per project)
1. CEO turns the prompt into a spec and a task list (Planner).
2. The GitHub repo is created in the user's connected account.
3. Per task: a worker gets its own branch and worktree, builds it, and opens a PR.
4. CI runs on the PR. A failed check goes back to the worker that owns the branch, with the log, until it passes.
5. The Reviewer agent reviews the PR. Its comments go back to the same worker, thread by thread.
6. The Tester runs the code and records what it actually ran and what it could not run.
7. After the Reviewer approves and CI is green, the PR merges to main. Merge policy is configurable: auto-merge, or human approval.
8. Conflicts between workers' branches go to the Fixer.
9. At the end: README with run steps, plus the verified report (what the Tester ran vs. could not run).

PRs are the process and the history. The README and the verified report are the final deliverable.

## 6. Cloud and desktop
- Local app first (owner's decision 2026-12-04): AI Corp ships as a Windows desktop app that runs the whole company on the owner's PC (docs/superpowers/specs/2026-12-04-desktop-app-design.md, packaging/README.md). The app owns the server process and everything it starts; closing it stops the work, and interrupted runs resume from their checkpoint.
- Cloud later: LangGraph, Postgres (durable history), Redis (live state), a sandbox per worker, GitHub integration, with work continuing while the user is offline. The desktop app then becomes a client of it (org view, approvals, notifications), and an optional local runner lets workers run on the user's PC and connect outbound to the cloud control plane.
