# AI Corp: Software Factory Features

Features to build so AI Corp works as a real software factory (coding only). Drawn from public factory write-ups (Factory.ai, OpenAI, Mastra, Macroscope, Overcut) and research (MAST, SEMAP, UA-ChatDev).

## 1. Work queue and planning
- Task queue: every project becomes a list of tasks with status (todo, in progress, review, done)
- Planner splits the spec into independent tasks, each with typed acceptance criteria
- Dependency graph between tasks; only independent tasks run in parallel
- Clarification step: agents ask the user or planner when the spec is unclear instead of guessing

## 2. Isolated parallel workers
- One sandbox per worker (own files, ports, deps)
- One git branch per task, one PR per task
- Worker pool with a max parallel limit
- Workers are Claude or Codex agents, depending on the user's sign-up

## 3. Shared view and collision control
- Shared task board that every agent can read
- File-ownership map: which worker touches which files
- Lock or reroute when two tasks touch the same file
- Merge-conflict handler agent

## 4. Structured handoffs
- Typed schemas for spec, task, PR, test report and review (no free-form chat between agents)
- Peer-to-peer state passing (e.g. builder tells planner what the spec is missing) through the schema
- Every handoff logged with sender, receiver and payload

## 5. Real verification
- Tester agent actually runs the code (build, run, tests), not just reads it
- Auto-test gate: no PR merges unless tests pass
- Verified report per project: what was run, what passed, what could not be run
- Independent tester branch so the builder cannot grade its own work
- Behavior checks against the spec rules, not only "it compiles"

## 6. Specialist reviewers
- Separate reviewer agents: security, tests, style, performance
- Reviewers comment on the PR; the builder fixes; the loop repeats
- Merge only after all required reviewers approve

## 7. Loop limits and termination
- Max fix retries per task (default 2)
- Explicit stop conditions for each agent
- Repeat-step detector (same action or same error twice means escalate)
- Escalation path: worker, then planner, then CEO, then the human

## 8. Uncertainty handling
- Agent self-reports confidence on spec reading, API use and libraries
- Low confidence triggers web or docs lookup, or a question to the planner
- Check that imported libraries and APIs actually exist before using them

## 9. Learning loop
- Store failures, review comments and fixes as lessons per project
- Feed relevant lessons into future agent prompts
- Failure-mode tags (spec ignored, wrong assumption, stuck loop, weak test) on every failed run

## 10. Team design (CEO + HR)
- CEO picks the team from role templates for V1 (builder, fixer, planner, tester, reviewers)
- Free-form roles only after the template version works
- HR agent tracks agent state, removes stale agents, enforces token budget and hiring freeze
- Spawn limits per agent

## 11. Cost and safety
- Token payroll per agent and per project
- Guardrails plus dynamic LLM routing to cheaper models for easy tasks
- Per-agent model selection
- Kill switch
- Sandbox restrictions on network and files

## 12. Observability
- Traces: who did what, who managed whom, who passed work to whom
- Logs per task, per agent, per PR
- Dashboard: queue, running workers, retries, cost, pass/fail
- Replay of a full project run

## 13. Persistence
- Redis for live state and messaging
- Postgres for durable history (tasks, runs, lessons, traces)
- Resume a project after a crash or restart

## 14. GitHub and local workflow
- Connect the user's GitHub account; one repo per project
- Agents open, review and merge PRs during the build
- README with run steps in every repo
- Local mode: build in a folder the user selects, runnable in VS Code or terminal
- Cloud mode: keeps working while the user is offline

## 15. Human control and UI
- Human approval gates (e.g. before merge, before spend over a limit)
- Strategy meetings with the human
- Office UI with agents seated; click a meeting room to listen
- Agent voices and personalities (optional listening)
- Desktop app on top of the cloud core

## Suggested build order
1. Queue + planner + typed schemas
2. Isolated worker + branch/PR per task
3. Real tester + auto-test gate + verified report
4. Loop limits + retry caps
5. Specialist reviewers
6. Shared board + collision control
7. Observability + persistence
8. Cost control + HR
9. Learning loop + uncertainty handling
10. UI, voice, desktop app
