# Workers, Orchestration and PR Flow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make AI Corp a coding-only company whose Builder and Fixer seats are Claude Code or Codex agents, each working on its own branch and git worktree, with every task delivered as a PR that passes CI, a Reviewer and the Tester before it merges.

**Architecture:** LangGraph stays the orchestrator (`runtime/graph.py`). CEO, Planner, HR and Reviewer remain LLM seats on the existing turn loop (`runtime/agent_turn.py`). Builder and Fixer seats get a *worker model* (`claude-code:<model>`, `codex:<model>`, `fake-worker:<script>`). For those seats a new worker turn runs the external agent CLI inside a per-task git worktree, then host code commits, pushes and opens the PR. A new deterministic graph node, `pr_steward`, runs after every superstep. It reads CI checks, asks the Reviewer for a review, runs the Tester on the PR head, sends failures back to the worker that owns the branch, sends conflicts to the Fixer, and merges under the owner's merge policy. Cloud deployment (spec §6) is out of scope for this plan; see Phase 6.

**Tech Stack:** Python 3.13, uv, LangGraph, pydantic v2, pytest. External CLIs: `claude` (Claude Code) and `codex` (Codex CLI). GitHub REST API (existing `repos/github.py`).

**Spec:** [docs/superpowers/specs/2026-12-03-workers-and-orchestration.md](../specs/2026-12-03-workers-and-orchestration.md)

## Global Constraints

- Coding only: the only built-in template is `code_company`. "Done" = tests pass, CI is green, PRs are merged, README and verified report are written (spec §1).
- Fixed core roles in every run: `ceo`, `hr`, `planner`, `builder`, `fixer`, `tester`, `reviewer` (spec §1).
- Workers are not custom coding agents: Builder and Fixer seats must hold a worker model (`claude-code:`, `codex:`, or `fake-worker:` in `--fake` mode). `apply_org` refuses any other model for these two roles.
- The Reviewer and the Tester use a different model, or a different provider, from the Builder (spec §4).
- Merge policy: `settings.merge_policy` is `"auto"` (default) or `"human"` (spec §5.7).
- Plan logins: per docs/claude-connect-plan.md Path B, a `claude-plan:` login (the owner's Claude Pro plan) may drive workers only on the owner's own machine (loopback server, personal use). Any hosted or cloud run uses API keys. A Claude Code worker gets `ANTHROPIC_API_KEY` from the Claude account panel. It inherits the CLI's own login only when the seat model is `claude-code-plan:<model>`, and `claude_plan.require_local` guards that case. Codex follows the same rule: `CODEX_API_KEY`/`OPENAI_API_KEY` in hosted mode, ChatGPT sign-in only in local mode.
- Sandbox: the owner chose no containers (2026-12-03, `workspace/sandbox.py` docstring). A "sandbox per worker" in this plan means its own git worktree plus its own `SubprocessSandbox` (`sandbox_per_agent`). Real isolation is a Phase 6 decision.
- Secrets: no token or API key ever enters a prompt, memo, event payload, log line or the worktree. Worker CLIs get keys only through their process environment, built per call.
- Old event logs (runs with `domain: content`, runs without reviewer rows) must still load in Runs, replay and the office view.
- Tests: `uv run --no-sync pytest <path> -q`. The full suite takes about 10 minutes: run it in the background, one run at a time.
- Before starting: `D:\aicorp` main currently has uncommitted changes (Docker removal, CI workflow, config). Ask the owner to commit them first, then branch `feat/workers-and-pr-flow` from main.

## Review Focus

1. **A worker CLI that is missing, not signed in, or out of quota.** The run must not hang or crash. The turn ends with a status memo to the CEO naming the cause, the task stays assigned, and the office shows it. Test: `test_worker_turn_reports_missing_cli` (Task 7).
2. **A PR whose head moves while it is being reviewed or tested.** The worker pushes a fix while the Reviewer or Tester is on the old sha. Approvals are bound to `head_sha`, and a moved head clears them. Test: `test_steward_ignores_stale_approval` (Task 13).
3. **A repo with no CI checks at all** (local backend, or a GitHub repo whose workflow never registered). "No checks" must not count as green forever, and must not block forever either. Test: `test_checks_none_after_grace_runs_local_ci` (Task 11).
4. **The kill switch during a worker run.** The external CLI process (and its children) must die within seconds, and nothing gets pushed afterwards. Test: `test_claude_code_worker_killed_on_stop` (Task 8).
5. **GitHub refuses to let a token approve its own PR.** The Reviewer's verdict lives in AI Corp events. On GitHub it is posted only as a `COMMENT` review, never as `APPROVE`. Test: `test_github_review_posts_comment_event` (Task 12).

---

## File Structure

| File | Responsibility |
|---|---|
| `src/aicorp/roles/templates/code_company.yaml` | Only built-in template. Gains a `reviewer:` section. Builder/fixer prompts rewritten for worker seats. |
| `src/aicorp/roles/reviewer.py` (new) | Reviewer seat spec and the review turn (`review_pr`). |
| `src/aicorp/economics/independence.py` (new) | Provider of a model id; picking an independent model for Reviewer/Tester. |
| `src/aicorp/config.py` | `default_role_models`, tier constants, `merge_policy`, worker price mapping. |
| `src/aicorp/tasks/board.py` (new) | Task list derived from events: planned, assigned, PR opened, merged. |
| `src/aicorp/tools/task_tools.py` (new) | `plan_tasks` (Planner) and `assign_task` (CEO) tools. |
| `src/aicorp/workspace/worktrees.py` (new) | One git worktree per task branch. |
| `src/aicorp/workers/base.py` (new) | `WorkerTask`, `WorkerResult`, `WorkerBackend` protocol, `worker_for`. |
| `src/aicorp/workers/fake.py` (new) | Scripted worker for tests and `--fake`. |
| `src/aicorp/workers/claude_code.py` (new) | Claude Code CLI worker. |
| `src/aicorp/workers/codex.py` (new) | Codex CLI worker. |
| `src/aicorp/workers/proc.py` (new) | Shared subprocess runner: env allowlist, kill on stop, process-tree kill, output cap. |
| `src/aicorp/runtime/worker_turn.py` (new) | A worker seat's turn: task memo → worktree → worker → push → PR → status memo. |
| `src/aicorp/runtime/pr_steward.py` (new) | The per-superstep PR loop: CI, review, test, merge, conflicts. |
| `src/aicorp/repos/manager.py`, `github.py`, `local.py` | Checks, reviews, mergeability, CI bootstrap. |
| `src/aicorp/repos/local_ci.py` (new) | Runs the test command at a sha for the local backend. |
| `src/aicorp/roles/report.py` | Verified report per PR plus README check. |
| `src/aicorp/api/account.py`, UI Connect panel | Per-role model picker incl. reviewer/planner/router; worker kinds shown. |

---

## Phase 1: Coding only

### Task 1: Remove the content studio

**Files:**
- Delete: `src/aicorp/roles/templates/content_studio.yaml`, `src/aicorp/demo/content_script.py`, `tests/test_content.py`, `tests/e2e/test_e2e_v3_content.py`
- Modify: `src/aicorp/roles/ceo.py` (drop `CONTENT_DOMAIN` branches; `template_domain` always returns `"code"`), `src/aicorp/roles/tester.py` (drop `_run_rubric`, `submit_scores_tool_schema`; `run_domain`/`frozen_domain` return `"code"`), `src/aicorp/cli.py` (drop `demo content`), `src/aicorp/roles/templates_store.py` (`import_template` refuses non-code domains), `src/aicorp/evals/tasks.py`, `src/aicorp/demo/__init__.py`
- Keep: `OrgProposal.rubric` and `tests/fixtures/v4_content.events.json` (old logs still replay)
- Test: `tests/test_coding_only.py` (new)

**Interfaces:**
- Produces: `ceo.template_domain(template) -> Literal["code"]`. `templates_store.import_template` raises `TemplateError("AI Corp builds software only: template domain must be 'code'")` for `domain != "code"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_only_code_template_is_builtin(services):
    names = [t["name"] for t in template_library(services) if t["builtin"]]
    assert names == ["code_company"]

def test_content_template_is_gone():
    with pytest.raises(FileNotFoundError):
        load_template("content_studio")

def test_import_refuses_content_domain(services, tmp_path):
    p = tmp_path / "t.yaml"; p.write_text("name: x\ndomain: content\nroles: []\n")
    with pytest.raises(TemplateError, match="software only"):
        import_template(services, p)

def test_old_content_run_still_replays(services):
    # tests/fixtures/v4_content.events.json loads through the replay path without error
    report = replay_fixture(services, "v4_content.events.json")
    assert report.status in ("finished", "failed", "halted")

def test_cli_demo_content_is_usage_error(capsys):
    assert main(["demo", "content"]) == 2
```

(`replay_fixture`: use the helper `tests/test_replay.py` already uses to load a fixture; import it from there.)

- [ ] **Step 2: Run, expect FAIL** — `uv run --no-sync pytest tests/test_coding_only.py -q` → 4 failures (the replay test may already pass).
- [ ] **Step 3: Delete and simplify** the files listed above. Fix every import that breaks (`grep -rn "content" src/aicorp` must show no content-domain code paths left, apart from the rubric field and the event-replay compatibility).
- [ ] **Step 4: Run** `tests/test_coding_only.py`, then `tests/test_roles.py tests/test_tester_v3.py tests/test_cli_demo.py tests/test_template_portable.py tests/test_library_api.py tests/test_replay.py` → PASS. Remove assertions in those files that only checked content behaviour.
- [ ] **Step 5: Commit** — `git commit -m "Coding only: remove the content studio template and its paths"`

### Task 2: Reviewer joins the fixed core roles

**Files:**
- Create: `src/aicorp/roles/reviewer.py`
- Modify: `src/aicorp/roles/templates/code_company.yaml` (add top-level `reviewer:` section: `name: reviewer`, `team: independent`, `budget_share: 0.08`; take 0.08 from builder, so builder 0.22), `src/aicorp/runtime/graph.py` `_apply_org` (always add the reviewer like the tester), `src/aicorp/roles/ceo.py` (`team_roles` excludes `reviewer`, `tester`)
- Test: `tests/test_reviewer_seat.py`

**Interfaces:**
- Produces: `reviewer_agent_spec(run_id: str, settings: Settings, template: dict | None = None) -> AgentSpec` with `role="reviewer"`, `parent_id=None`, `reports_to="owner"`, `protected=True`, `depth=0`, `tools=[]`, `model=settings.model_for_role("reviewer")`.
- Produces: `CORE_ROLES: tuple[str, ...] = ("ceo", "hr", "planner", "builder", "fixer", "tester", "reviewer")` in `roles/ceo.py`.

Reviewer prompt (copy into the YAML):
```
You are the code reviewer. You did not write this code and you report to the owner.
Review the pull request diff against the approved spec and the task. Approve only when the
change does what the task asks, has tests for it, and has no bug you can point to. Every
request for changes names the file and line and says what is wrong and why.
```

- [ ] **Step 1: Write the failing tests**

```python
def test_apply_org_adds_reviewer(fake_company):
    run_id = fake_company.start_and_approve("build a todo CLI")
    roles = {a.role for a in fake_company.store.list_agents(run_id)}
    assert set(CORE_ROLES) <= roles

def test_reviewer_is_independent(fake_company):
    run_id = fake_company.start_and_approve("x")
    r = next(a for a in fake_company.store.list_agents(run_id) if a.role == "reviewer")
    assert (r.reports_to, r.protected, r.parent_id) == ("owner", True, None)

def test_ceo_cannot_propose_reviewer():
    assert "reviewer" not in team_roles(load_template("code_company"))

def test_budget_shares_sum_to_090():
    t = load_template("code_company")
    total = sum(t[k]["budget_share"] for k in ("ceo", "tester", "hr", "reviewer")) \
        + sum(r["budget_share"] for r in t["roles"])
    assert total == pytest.approx(0.90)
```

(`fake_company`: build on the `Company` + `--fake` fixtures already in `tests/conftest.py`; add `start_and_approve` there if no equivalent exists.)

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** `reviewer_agent_spec` (mirrors `tester_agent_spec` in `roles/ceo.py:149`), the YAML section, and the `_apply_org` addition. The office UI shows seats from agent rows, so the reviewer gets a desk with no extra UI work. Check `tests/ui/office.test.mjs` still passes (`node --test tests/ui`).
- [ ] **Step 4: Run** `tests/test_reviewer_seat.py tests/test_runtime.py tests/test_roles.py` → PASS.
- [ ] **Step 5: Commit** — `git commit -m "Reviewer seat: added to every run, outside the CEO's org chart"`

---

## Phase 2: Model selection

### Task 3: Reviewer and Tester stay independent of the Builder

**Files:**
- Create: `src/aicorp/economics/independence.py`
- Modify: `src/aicorp/runtime/graph.py` `_apply_org` (apply the rule after models are set), `src/aicorp/models/events.py` (add `MODEL_ADJUSTED = "org.model_adjusted"`), `src/aicorp/api/account.py` (reject saving a choice that breaks the rule)
- Test: `tests/test_independence.py`

**Interfaces:**
- Produces: `provider_of(model: str) -> str`. Prefix map: `anthropic:`, `claude-plan:`, `claude-code:`, `claude-code-plan:` → `"anthropic"`; `openai:`, `chatgpt:`, `codex:` → `"openai"`; `fake`, `fake-worker:` → `"fake"`; otherwise the text before the first `:`.
- Produces: `base_model(model: str) -> str` (strips the prefix: `"claude-code:claude-sonnet-5-5"` → `"claude-sonnet-5-5"`).
- Produces: `independent_model(builder: str, chosen: str, candidates: list[str]) -> str`. Rules, in order: (1) if `provider_of(chosen) != provider_of(builder)`, return `chosen`; (2) else the first candidate from another provider; (3) else, if `base_model(chosen) != base_model(builder)`, return `chosen`; (4) else the first candidate whose base model differs; (5) else raise `IndependenceError`.
- Produces: `class IndependenceError(AicorpError)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_other_provider_kept():
    assert independent_model("claude-code:claude-sonnet-5-5", "openai:gpt-x", []) == "openai:gpt-x"

def test_same_model_swapped_to_other_provider():
    assert independent_model("claude-code:claude-sonnet-5-5", "anthropic:claude-sonnet-5-5",
                             ["anthropic:claude-opus-5-5", "chatgpt:gpt-x"]) == "chatgpt:gpt-x"

def test_one_provider_uses_other_model():
    assert independent_model("claude-code:claude-sonnet-5-5", "anthropic:claude-opus-5-5",
                             ["anthropic:claude-haiku-5-5"]) == "anthropic:claude-opus-5-5"

def test_no_alternative_raises():
    with pytest.raises(IndependenceError):
        independent_model("claude-code:claude-sonnet-5-5", "anthropic:claude-sonnet-5-5", [])

def test_apply_org_adjusts_and_records(fake_company_same_models):
    run_id = fake_company_same_models.start_and_approve("x")
    ev = fake_company_same_models.store.events.query(run_id, types=[EventType.MODEL_ADJUSTED])
    assert ev and ev[0].payload["role"] in ("reviewer", "tester")

def test_account_rejects_reviewer_equal_builder(client):
    r = client.post("/api/account/models", json={"role_models": {
        "builder": "claude-code:claude-sonnet-5-5", "reviewer": "anthropic:claude-sonnet-5-5"}})
    assert r.status_code == 400 and "independent" in r.json()["detail"]
```

`fake` models in `--fake` mode are exempt: `independent_model` returns `chosen` when `provider_of(builder) == "fake"`. Add a test for that too.

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Candidates in `_apply_org` = `settings.role_models` values plus `default_role_models(...)` values (Task 4) for connected providers. The event payload is `{"role", "from", "to", "reason"}`. If `IndependenceError` is raised, the run fails at approval with reason `"reviewer_not_independent"` and the owner sees which seat to change.
- [ ] **Step 4: Run** `tests/test_independence.py` → PASS.
- [ ] **Step 5: Commit** — `git commit -m "Reviewer and Tester use a model independent of the Builder"`

### Task 4: Per-role models and cheapest-capable defaults

**Files:**
- Modify: `src/aicorp/config.py`, `src/aicorp/api/account.py`, `src/aicorp/ui/` Connect panel (role list), `src/aicorp/economics/routing.py` (the router seat reads its model from `model_for_role("router")`)
- Test: `tests/test_default_models.py`

**Interfaces:**
- Produces in `config.py`:
  - `ANTHROPIC_TIERS = {"top": "claude-opus-5-5", "mid": "claude-sonnet-5-5", "cheap": "claude-haiku-5-5"}`
  - `ROLE_TIER = {"ceo": "top", "planner": "top", "reviewer": "mid", "tester": "mid", "builder": "mid", "fixer": "mid", "hr": "cheap", "router": "cheap", "default": "cheap"}`
  - `settings.openai_tiers: dict[str, str]`, loaded from `<home>/models.json` key `"openai_tiers"`. It has no built-in values: OpenAI model slugs change with the signed-in account, so OpenAI defaults exist only when the owner has saved them. Until then, OpenAI models are used only where the owner picked one.
  - `default_role_models(connected: set[str], openai_tiers: dict[str, str]) -> dict[str, str]`. `connected` ⊆ `{"anthropic", "anthropic-plan", "openai", "chatgpt"}`. Builder/fixer get worker models (`claude-code:` / `codex:` / `claude-code-plan:`). Other roles get chat models (`anthropic:` / `openai:` / `claude-plan:` / `chatgpt:`). Anthropic is preferred when both are connected, except the Reviewer and Tester, which take the other provider when one is available.
  - `merge_policy: Literal["auto", "human"] = "auto"` (env `AICORP_MERGE_POLICY`; the owner's choice is saved in `models.json` under key `"merge_policy"` and wins over the env).
  - `price_for`: `claude-code:X` and `claude-code-plan:X` price as `anthropic:X`; `codex:X` prices as `openai:X`, else `DEFAULT_PRICE`.
- Order of precedence stays as today: defaults < routing.json < models.json (owner's choice).

- [ ] **Step 1: Write the failing tests**

```python
def test_claude_only_defaults():
    m = default_role_models({"anthropic"}, {})
    assert m["ceo"] == "anthropic:claude-opus-5-5"
    assert m["builder"] == "claude-code:claude-sonnet-5-5"
    assert m["hr"] == "anthropic:claude-haiku-5-5"
    assert m["reviewer"] == "anthropic:claude-sonnet-5-5"

def test_both_providers_reviewer_on_openai():
    m = default_role_models({"anthropic", "openai"}, {"top": "o-top", "mid": "o-mid", "cheap": "o-cheap"})
    assert m["builder"].startswith("claude-code:")
    assert m["reviewer"] == "openai:o-mid" and m["tester"] == "openai:o-mid"

def test_openai_only_defaults():
    m = default_role_models({"openai"}, {"top": "o-top", "mid": "o-mid", "cheap": "o-cheap"})
    assert m["builder"] == "codex:o-mid" and m["ceo"] == "openai:o-top"

def test_owner_choice_wins(tmp_home):
    save_model_choices(tmp_home, {"role_models": {"builder": "codex:o-mid"}})
    assert Settings.load(home=tmp_home).model_for_role("builder") == "codex:o-mid"

def test_worker_prices():
    s = Settings()
    assert s.price_for("claude-code:claude-sonnet-5-5") == s.prices["anthropic:claude-sonnet-5-5"]
```

(Use the actual `Settings` loader and save helper names from `config.py`/`api/account.py`; the test names the behaviour.)

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement**, plus the Connect panel: the role list is `CORE_ROLES` + `router`, each with a model select limited to models from connected providers (worker models for builder/fixer), and a "Merge policy: Auto / Ask me" toggle. The API returns 400 for a non-worker model on builder/fixer.
- [ ] **Step 4: Run** `tests/test_default_models.py tests/test_claude_account.py tests/test_routing.py` → PASS.
- [ ] **Step 5: Commit** — `git commit -m "Per-role models with cheapest-capable defaults and merge policy setting"`

---

## Phase 3: Task list

### Task 5: Planner writes a task list; CEO assigns tasks

**Files:**
- Create: `src/aicorp/tasks/__init__.py`, `src/aicorp/tasks/board.py`, `src/aicorp/tools/task_tools.py`
- Modify: `src/aicorp/models/events.py` (add `TASK_PLANNED = "task.planned"`, `TASK_ASSIGNED = "task.assigned"`), `src/aicorp/tools/registry.py` (register tools), `code_company.yaml` (planner tools += `plan_tasks`; CEO tools += `assign_task`; planner prompt: "call plan_tasks with one task per PR-sized change"), `src/aicorp/roles/prompts.py` (show the task board in CEO and planner turn messages)
- Test: `tests/test_task_board.py`

**Interfaces:**
- Produces:
```python
class TaskSpec(BaseModel):
    id: str            # "T1", "T2", ... assigned by plan_tasks, not the model
    title: str         # <= 80 chars
    description: str   # <= 2000 chars
    depends_on: list[str] = []

TaskStatus = Literal["planned", "assigned", "pr_open", "changes_requested", "merged"]

class TaskState(BaseModel):
    task: TaskSpec
    status: TaskStatus
    owner_agent_id: str | None
    branch: str | None   # "task/<id>-<slug>", set by the worker turn
    pr: int | None

def task_board(store, run_id: str) -> list[TaskState]   # derived from task.* and repo.* events
def ready_tasks(board: list[TaskState]) -> list[TaskState]  # planned and all depends_on merged
def task_ref(task_id: str) -> str   # "task:<id>", used in Memo.artifact_refs
def task_id_from(memo: Memo) -> str | None
```
- Tools: `plan_tasks(tasks: list[{title, description, depends_on}])` (role `planner` only; the second call replaces tasks still `planned`, never touches assigned ones); `assign_task(task_id: str, to: str)` (role `ceo` only; `to` must be a `builder` or `fixer` seat; sends a `task` memo with `artifact_refs=[task_ref(id)]`, body = title + description + spec pointer).
- Repo events gain `"task"` in their payload (Task 7 sets it), which is how the board links PRs to tasks.

- [ ] **Step 1: Write the failing tests**

```python
def test_plan_then_board(svc, run):
    call_tool(svc, run, "planner", "plan_tasks", {"tasks": [
        {"title": "CLI skeleton", "description": "..."},
        {"title": "Storage", "description": "...", "depends_on": ["T1"]}]})
    b = task_board(svc.store, run.id)
    assert [t.task.id for t in b] == ["T1", "T2"] and {t.status for t in b} == {"planned"}
    assert [t.task.id for t in ready_tasks(b)] == ["T1"]

def test_assign_sends_task_memo(svc, run):
    ...  # plan T1, CEO assign_task("T1", "builder")
    memo = svc.store.unread_memos(builder.id)[-1]
    assert memo.kind == "task" and task_id_from(memo) == "T1"
    assert task_board(svc.store, run.id)[0].status == "assigned"

def test_only_planner_plans_only_ceo_assigns(svc, run):
    assert not call_tool(svc, run, "builder", "plan_tasks", {"tasks": []}).ok
    assert not call_tool(svc, run, "planner", "assign_task", {"task_id": "T1", "to": "builder"}).ok

def test_unknown_dependency_refused(svc, run):
    r = call_tool(svc, run, "planner", "plan_tasks",
                  {"tasks": [{"title": "a", "description": "b", "depends_on": ["T9"]}]})
    assert not r.ok and "T9" in r.output

def test_dependency_cycle_refused(svc, run): ...
```

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Board state is event-first, like `RepoManager`. Cap: 30 tasks per run (`settings.max_tasks_per_run = 30`).
- [ ] **Step 4: Run** → PASS, plus `tests/test_tools.py tests/test_security_policy.py`.
- [ ] **Step 5: Commit** — `git commit -m "Task list: planner plans tasks, CEO assigns them"`

---

## Phase 4: Workers are Claude Code and Codex agents

### Task 6: One git worktree per task branch

**Files:**
- Create: `src/aicorp/workspace/worktrees.py`
- Modify: `src/aicorp/services.py` (`services.worktrees`), `src/aicorp/repos/manager.py` `commit_push` (accept `git_dir: str | None = None`; when given, build the `Workspace` with that git dir instead of `<home>/git/<run_id>`)
- Test: `tests/test_worktrees.py`

**Interfaces:**
- Produces:
```python
class WorktreeManager:
    def __init__(self, settings: Settings, workspaces: WorkspaceManager) -> None
    def path(self, run_id: str, branch: str) -> Path      # <home>/worktrees/<run_id>/<branch with / -> __>
    def ensure(self, run_id: str, branch: str, *, base_sha: str | None) -> Workspace
        # creates (git worktree add -b <branch> <path> <base_sha or main>) or returns existing
    def remove(self, run_id: str, branch: str) -> None    # after merge; idempotent
    def remove_all(self, run_id: str) -> None             # called from graph finish
```
The returned `Workspace` has `root = path(...)`. Its `git_dir` is the worktree's own git dir (`<run git dir>/worktrees/<name>`), so `commit`, `tree_sha` and `branch_sha` act on that branch only. Use `workspace.manager.git_argv`/`git_env` for every git call.

- [ ] **Step 1: Write the failing tests**

```python
def test_two_worktrees_are_independent(wm, run_id):
    a = wm.ensure(run_id, "task/T1-a", base_sha=None)
    b = wm.ensure(run_id, "task/T2-b", base_sha=None)
    a.write_text("x.py", "1"); a.commit("a", author="w1")
    assert "x.py" not in b.list_files()
    assert a.current_branch() == "task/T1-a" and b.current_branch() == "task/T2-b"

def test_ensure_is_idempotent(wm, run_id):
    p1 = wm.ensure(run_id, "task/T1-a", base_sha=None).root
    assert wm.ensure(run_id, "task/T1-a", base_sha=None).root == p1

def test_commit_push_from_worktree(svc_local_repo, run_id, builder):
    ws = svc_local_repo.worktrees.ensure(run_id, "task/T1-a", base_sha=None)
    ws.write_text("x.py", "1")
    sha = svc_local_repo.repos.commit_push(run_id, builder, "", "task/T1-a", "add x",
                                           workdir=str(ws.root), git_dir=str(ws.git_dir))
    assert sha

def test_branch_name_with_slash_is_safe_path(wm, run_id):
    assert ".." not in wm.path(run_id, "task/T1-../../x").parts
```

- [ ] **Step 2: Run, expect FAIL.** **Step 3: Implement.** Reject branch names `valid_branch` refuses. **Step 4: Run** → PASS, plus `tests/test_repo_v7.py`.
- [ ] **Step 5: Commit** — `git commit -m "Worktree per task branch"`

### Task 7: Worker backend, fake worker, and the worker turn

**Files:**
- Create: `src/aicorp/workers/__init__.py`, `src/aicorp/workers/base.py`, `src/aicorp/workers/fake.py`, `src/aicorp/workers/proc.py`, `src/aicorp/runtime/worker_turn.py`
- Modify: `src/aicorp/runtime/agent_turn.py` (`_turn_loop` delegates to `run_worker_turn` when `is_worker_model(agent.model)`), `src/aicorp/runtime/graph.py` `_apply_org` (builder/fixer must hold a worker model; `--fake` maps `fake` → `fake-worker:default`), `src/aicorp/models/events.py` (add `WORKER_STARTED = "worker.started"`, `WORKER_FINISHED = "worker.finished"`), `src/aicorp/repos/manager.py` (repo event payloads accept an optional `task`), `code_company.yaml` (builder/fixer `tools: []`, new prompts below)
- Test: `tests/test_worker_turn.py`

**Interfaces:**
- Produces in `workers/base.py`:
```python
WORKER_PREFIXES = ("claude-code:", "claude-code-plan:", "codex:", "fake-worker:")
def is_worker_model(model: str) -> bool

class WorkerTask(BaseModel):
    run_id: str
    task_id: str
    agent_name: str
    instructions: str      # task + spec + feedback (CI log / review threads) as one prompt
    worktree: Path
    model: str
    max_turns: int = 40
    timeout_s: float = 1800.0

class WorkerResult(BaseModel):
    ok: bool
    summary: str           # the worker's final message, redacted, <= 2000 chars
    usage: Usage           # tokens as reported by the CLI
    error: str | None = None   # "cli_missing" | "not_signed_in" | "usage_limit" | "timeout" | "killed" | "failed"

class WorkerBackend(Protocol):
    kind: str
    def run(self, task: WorkerTask, *, should_stop: Callable[[], bool]) -> WorkerResult: ...

def worker_for(model: str, settings: Settings) -> WorkerBackend   # by prefix; ValueError otherwise
```
- Produces in `workers/proc.py`: `run_cli(argv: list[str], *, cwd: Path, env: dict[str, str], stdin: str, timeout_s: float, should_stop: Callable[[], bool], output_cap: int = 2_000_000) -> CliResult(returncode: int, stdout: str, stderr: str, killed: bool, timed_out: bool)`. It polls `should_stop` every 0.5 s and kills the whole process tree (Windows: `taskkill /T /F /PID`; POSIX: `os.killpg`). `env` starts from `{PATH, SYSTEMROOT, HOME/USERPROFILE, TEMP, TMP, LANG}` only.
- Produces in `workers/fake.py`: `FakeWorker(script: str)`. Scripts: `"default"` writes `src/<task_id>.py` plus `tests/test_<task_id>.py` (one passing test); `"fail"` returns `ok=False, error="failed"`; `"missing"` returns `error="cli_missing"`. `--fake` runs use `"default"`.
- Produces in `runtime/worker_turn.py`: `run_worker_turn(services: Services, run_id: str, agent: AgentSpec) -> tuple[int, str]`. Per unread memo with a task ref, in order:
  1. `gate.check(agent)`; mark memo read.
  2. `branch = board branch or f"task/{task_id}-{slug(title)[:30]}"`; if the branch is new, `repos.create_branch`; `ws = worktrees.ensure(run_id, branch, base_sha=main tip)`.
  3. Reserve `min(agent remaining, settings.worker_task_budget_usd)` on the ledger (`services.ledger.reserve`); emit `worker.started {task, branch, model}`.
  4. `result = worker_for(agent.model, settings).run(WorkerTask(...), should_stop=killswitch)`; settle the reservation with `result.usage` and `agent.model`; emit `worker.finished {task, ok, error, usage}`.
  5. On `ok`: `repos.commit_push(..., workdir=ws.root, git_dir=ws.git_dir)`; if the task has no PR, `repos.open_pr(title=f"{task_id}: {title}", body=summary)`; send the CEO a `status` memo `{task_id}: PR #{n} ({branch})` with `artifact_refs=[task_ref, f"pr:{n}"]`.
  6. On failure: send the CEO a `status` memo naming the error. `cli_missing`, `not_signed_in` and `usage_limit` also emit a new event `RUN_ATTENTION = "run.attention"` (`{reason, agent, task}`), which the office shows as an alert on that agent's desk.
  The turn returns `(tasks_handled, "worked N task(s)")`. It never raises for worker problems.
- `settings.worker_task_budget_usd: float = 2.0`.

Builder prompt (YAML) — this is the text handed to the worker CLI before the task:
```
You are a software engineer working in a git checkout of the project on your own branch.
Do the task below and nothing else. Write the code and pytest tests for it, run the tests
until they pass, and keep the project's README run steps correct. Do not commit, push, or
change git config: AI Corp does that for you. Do not read or write outside this folder.
```
Fixer prompt: the same opening, then "You fix merge conflicts and failing checks. Keep both sides' intent; never delete a test to make a check pass."

- [ ] **Step 1: Write the failing tests**

```python
def test_fake_worker_turn_opens_pr(fake_run_with_task):   # local repo backend, T1 assigned to builder
    svc, run_id, builder = fake_run_with_task
    run_agent_turn(svc, run_id, builder.id)
    t = task_board(svc.store, run_id)[0]
    assert t.status == "pr_open" and t.pr and t.branch.startswith("task/T1-")
    assert any("PR #" in m.subject for m in svc.store.unread_memos(ceo_id(svc, run_id)))

def test_worker_turn_charges_budget(fake_run_with_task): ...   # ledger spent > 0 for builder

def test_worker_turn_reports_missing_cli(fake_run_with_task_script_missing):
    svc, run_id, builder = fake_run_with_task_script_missing
    line = run_agent_turn(svc, run_id, builder.id)
    assert "error" not in line                      # handled, not crashed
    memo = svc.store.unread_memos(ceo_id(svc, run_id))[-1]
    assert "cli_missing" in memo.body
    assert task_board(svc.store, run_id)[0].status == "assigned"

def test_builder_with_chat_model_refused_at_apply_org(): ...
def test_second_memo_same_task_reuses_branch_and_pr(): ...   # review feedback round: no 2nd PR
```

- [ ] **Step 2: Run, expect FAIL.** **Step 3: Implement.** **Step 4: Run** → PASS, then the e2e fake run: `uv run --no-sync pytest tests/e2e/test_e2e_v1.py -q`. Update it so the fake run goes plan → assign → worker PR (the tester gate comes in Task 13).
- [ ] **Step 5: Commit** — `git commit -m "Worker seats: worker backend, fake worker, worker turn with branch + PR per task"`

### Task 8: Claude Code worker

**Files:**
- Create: `src/aicorp/workers/claude_code.py`
- Test: `tests/test_worker_claude_code.py` (runner injected; no real CLI)

**Interfaces:**
- Produces: `ClaudeCodeWorker(settings: Settings, *, runner: Callable[..., CliResult] = run_cli)` with `kind = "claude-code"`.
- `command(task) -> list[str]`:
  `[cli, "-p", "--output-format", "json", "--model", base_model(task.model), "--max-turns", str(task.max_turns), "--permission-mode", "acceptEdits", "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence", "--disable-slash-commands", "--append-system-prompt", <seat system prompt>]`. The task instructions go on stdin; `cwd = task.worktree`.
- Env: `run_cli`'s base env plus `ANTHROPIC_API_KEY` from `credentials` for `claude-code:`. For `claude-code-plan:`, the base env plus `claude_plan.cli_env()` and **no** API key, and `claude_plan.require_local(settings, bind_host)` is called first.
- Parsing: the JSON's `result` → `summary`; `usage.{input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens}` → `Usage`; `is_error`/`subtype` map to `error`. Reuse `claude_plan_llm.check_errors` semantics: "not logged in" → `not_signed_in`, usage limit → `usage_limit`. A missing CLI (`claude_plan.cli_path()` is None) → `cli_missing` without running anything.
- The CLI flag names above were checked against `claude --help`. Step 3 re-checks them against the installed version and records the version in `docs/decisions.md`.

- [ ] **Step 1: Write the failing tests**

```python
def test_command_runs_in_worktree_with_tools(tmp_path):
    w = ClaudeCodeWorker(settings, runner=recording_runner(ok_json))
    w.run(task(tmp_path, model="claude-code:claude-sonnet-5-5"), should_stop=lambda: False)
    call = recording_runner.last
    assert call.cwd == tmp_path and "--allowedTools" in call.argv
    assert call.argv[call.argv.index("--model") + 1] == "claude-sonnet-5-5"

def test_api_key_only_in_env_never_in_argv(tmp_path): ...
def test_plan_seat_has_no_api_key_and_requires_local(tmp_path): ...
def test_usage_parsed(tmp_path): ...                 # tokens from fixture JSON
def test_not_logged_in_maps_to_not_signed_in(tmp_path): ...
def test_cli_missing(tmp_path, monkeypatch): ...      # cli_path -> None, runner never called
def test_claude_code_worker_killed_on_stop(tmp_path):
    # real run_cli with a python child that sleeps 60 s; should_stop flips after 1 s
    res = run_cli([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path,
                  env=base_env(), stdin="", timeout_s=120, should_stop=stop_after(1.0))
    assert res.killed and elapsed() < 5
```

- [ ] **Step 2: Run, expect FAIL.** **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Manual check (owner's machine, real CLI):** `uv run aicorp serve`, connect a Claude API key, set builder to `claude-code:claude-sonnet-5-5`, then run "a CLI that converts Celsius to Fahrenheit". Expect a PR on the local repo backend with code and tests. Record the outcome in the task's commit message.
- [ ] **Step 6: Commit** — `git commit -m "Claude Code worker"`

### Task 9: Codex worker

**Files:**
- Create: `src/aicorp/workers/codex.py`
- Test: `tests/test_worker_codex.py`

**Interfaces:**
- Produces: `CodexWorker(settings, *, runner=run_cli)`, `kind = "codex"`.
- `command(task)`: `[codex, "exec", "--json", "--model", base_model(task.model), "--sandbox", "workspace-write", "--cd", str(task.worktree), "--skip-git-repo-check", "-"]` (`-` = prompt from stdin; seat prompt + instructions on stdin).
- Env: base env plus `CODEX_API_KEY` (from the OpenAI key in credentials) in hosted mode. In local mode with ChatGPT sign-in, `CODEX_HOME` points at the user's own Codex home and no key is set.
- Parsing: JSONL events; the last `item.completed` with an agent message → `summary`; `turn.completed.usage` → `Usage`; `turn.failed`/`error` → `failed`, or `usage_limit` when the message says so. `shutil.which("codex")` None → `cli_missing`.
- As with Task 8, Step 3 confirms each flag against `codex exec --help` on the installed version and records it in `docs/decisions.md`.

- [ ] **Step 1: Write the failing tests** — same shape as Task 8: command/cwd, key only in env, JSONL usage parsing from a fixture `tests/fixtures/codex_exec.jsonl`, `cli_missing`, `usage_limit`.
- [ ] **Step 2: Run, expect FAIL.** **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Manual check** with a real `codex` CLI, same goal as Task 8. If ChatGPT sign-in can't drive `codex exec` on this machine, record that and stop there. Do not work around it.
- [ ] **Step 6: Commit** — `git commit -m "Codex worker"`

### Task 10: Sign-up decides the worker type; CEO picks per task when mixed

**Files:**
- Modify: `src/aicorp/workers/base.py`, `src/aicorp/tools/task_tools.py` (`assign_task` gains optional `worker: Literal["claude-code", "codex"]`), `src/aicorp/runtime/graph.py` `_apply_org` (with both connected, create `builder` (Claude Code) and `builder-codex` (Codex) seats when the owner has not pinned the builder model), `src/aicorp/api/account.py` (expose `worker_kinds`), Connect panel (shows "Workers: Claude Code / Codex / both")
- Test: `tests/test_worker_kinds.py`

**Interfaces:**
- Produces: `available_worker_kinds(settings: Settings) -> set[str]`: `"claude-code"` if a Claude API key is saved (or, local mode only, the Claude plan is signed in); `"codex"` if an OpenAI key is saved (or, local mode only, ChatGPT is signed in).
- `assign_task(task_id, to, worker=None)`. With `worker` set, `to` must be a seat whose model is that kind, otherwise the tool refuses with the seats that match. The CEO's prompt gains one line: "With both worker kinds available, pick per task: Claude Code for multi-file design work, Codex for well-specified changes." This is guidance, not a rule; the owner can change it in the template.

- [ ] **Step 1: Write the failing tests**

```python
def test_claude_only(settings_with(anthropic_key=True)): assert available_worker_kinds(s) == {"claude-code"}
def test_openai_only(...): assert ... == {"codex"}
def test_both_creates_two_builder_seats(fake_company_both): ...
def test_plan_login_counts_only_in_local_mode(...): ...   # bind_host 0.0.0.0 -> excluded
def test_assign_with_wrong_worker_kind_refused(...): ...
def test_no_worker_kind_blocks_run_start(...):   # nothing connected and not --fake
    with pytest.raises(AicorpError, match="Connect Claude or OpenAI"): company.start("x")
```

- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5: Commit** — `git commit -m "Worker type follows the connected accounts; CEO picks per task when both"`

---

## Phase 5: PR flow

### Task 11: CI on every repo, and reading check results

**Files:**
- Create: `src/aicorp/repos/local_ci.py`, `src/aicorp/repos/ci_template.py`
- Modify: `src/aicorp/repos/manager.py` (`RepoBackend` gains `get_checks`, `get_mergeable`; `create_repo` commits the CI workflow as the first commit on `main`), `src/aicorp/repos/github.py`, `src/aicorp/repos/local.py`
- Test: `tests/test_repo_checks.py`

**Interfaces:**
- Produces in `manager.py`:
```python
class CheckRun(BaseModel):
    name: str
    conclusion: Literal["success", "failure", "pending", "skipped"]
    url: str = ""
    log_tail: str = ""      # last 4000 chars, redacted; only for failures

class CheckSummary(BaseModel):
    sha: str
    state: Literal["pending", "success", "failure", "none"]
    runs: list[CheckRun]

# RepoBackend:
def get_checks(self, repo: str, sha: str) -> CheckSummary: ...
def get_mergeable(self, repo: str, number: int) -> bool | None: ...   # None = not computed yet
# RepoManager (runtime-only, no agent gate):
def checks(self, run_id: str, number: int) -> CheckSummary
def mergeable(self, run_id: str, number: int) -> bool | None
```
- `ci_template.workflow_yaml(test_command: str, python: str = "3.13") -> str`: one job on `ubuntu-latest` with checkout, setup-python, `pip install -r requirements.txt` if present (else `pip install pytest`), then `run: <test_command>`.
- GitHub: `GET /repos/{r}/commits/{sha}/check-runs`; for a failed run, `GET /repos/{r}/actions/jobs/{id}/logs` (follow the redirect, no token on the redirect host), keep the last 4000 chars and redact. No check runs → `state="none"`.
- Local: `LocalCI(settings, sandboxes).run(repo, sha) -> CheckSummary` checks out `sha` into `<home>/ci/<repo>/<sha[:12]>` and runs the test command in a `SubprocessSandbox` (owner `"ci"`). Results are cached by sha in `<home>/ci/results.json`. The local backend's `get_checks` calls it.
- Grace rule (Review Focus 3): `pr_steward` treats `state="none"` on GitHub as pending for `settings.ci_grace_s = 300` seconds after the push. After that it runs `LocalCI` itself and records `ci.fallback` (new event `CI_FALLBACK = "ci.fallback"`).

- [ ] **Step 1: Write the failing tests**

```python
def test_create_repo_commits_workflow(local_repos): ...  # main has .github/workflows/ci.yml with the test command
def test_local_checks_success_and_failure(local_repos): ...
def test_github_checks_parsed(fake_transport_with_check_runs): ...
def test_github_failed_log_tail_redacted(fake_transport): ...   # a token in the log -> [REDACTED]
def test_github_log_redirect_drops_auth_header(fake_transport): ...
def test_checks_none_after_grace_runs_local_ci(steward_env, clock): ...
def test_mergeable_none_then_false(fake_transport): ...
```

- [ ] **Step 2–4:** fail → implement → pass. **Step 5: Commit** — `git commit -m "CI workflow on every project repo; read checks and mergeability"`

### Task 12: Reviewer reviews PRs, thread by thread

**Files:**
- Modify: `src/aicorp/roles/reviewer.py`, `src/aicorp/repos/manager.py` (`RepoBackend.get_diff`, `post_review`), `github.py`, `local.py`, `src/aicorp/models/events.py` (`PR_REVIEWED = "pr.reviewed"`)
- Test: `tests/test_reviewer_review.py`

**Interfaces:**
- Produces:
```python
class ReviewComment(BaseModel):
    path: str
    line: int
    body: str           # <= 1000 chars

class Review(BaseModel):
    verdict: Literal["approve", "request_changes"]
    summary: str        # <= 1500 chars
    comments: list[ReviewComment] = []    # <= 20

def review_pr(services: Services, run_id: str, pr: int) -> Review
    # one governed_call as the reviewer, tool `submit_review` (schema = Review), input =
    # spec + task + diff (untrusted_block, capped at 60_000 chars; larger diffs list the
    # files and review the first 60_000 chars, and the summary says so)

# RepoBackend:
def get_diff(self, repo: str, number: int) -> str: ...
def post_review(self, repo: str, number: int, sha: str, review: Review) -> None: ...
```
- Event `pr.reviewed {pr, head_sha, verdict, summary, comments}`. This event is the approval of record.
- GitHub `post_review`: `POST /pulls/{n}/reviews` with `event: "COMMENT"` (never `APPROVE`/`REQUEST_CHANGES`, because GitHub refuses a token reviewing its own PR), `commit_id=sha`, and `comments` as `{path, line, side: "RIGHT", body}`. Comments whose line is not in the diff go into the review body instead.
- Feedback to the worker (done by `pr_steward`, Task 13): one `review` memo to the PR owner, `artifact_refs=[task_ref, f"pr:{n}"]`, body = summary plus one numbered section per comment (`path:line — body`). The next worker run gets these as `instructions`, and its PR description gets "Addressed: 1, 2, 3…".

- [ ] **Step 1: Write the failing tests**

```python
def test_review_uses_reviewer_model(fake_llm_records): ...   # call made as the reviewer agent
def test_review_event_bound_to_head_sha(...): ...
def test_github_review_posts_comment_event(fake_transport):
    backend.post_review("p", 3, "abc", Review(verdict="approve", summary="ok"))
    assert fake_transport.last_body["event"] == "COMMENT"
def test_comment_outside_diff_goes_to_body(fake_transport): ...
def test_diff_with_secret_is_redacted_before_prompt(...): ...
def test_huge_diff_truncated_and_noted(...): ...
```

- [ ] **Step 2–4:** fail → implement → pass. **Step 5: Commit** — `git commit -m "Reviewer reviews each PR; comments go back as threads"`

### Task 13: PR steward — CI loop, review loop, tester per PR, merge policy

**Files:**
- Create: `src/aicorp/runtime/pr_steward.py`
- Modify: `src/aicorp/runtime/graph.py` (new node `pr_steward` between `hr_check` and `dispatcher`; new node `merge_gate` with one `interrupt()`; `tester_branch` only runs the final whole-main check described below), `src/aicorp/roles/tester.py` (`run_tester_on(services, run_id, ws: Workspace, *, label: str) -> Verdict`, which the old `run_tester` now calls with the run workspace), `src/aicorp/repos/manager.py` `merge_pr` (callable by the runtime with `agent=SYSTEM_MERGER`, a module constant `SimpleNamespace(id=SYSTEM, name="system", role="system")`; `_gate` accepts role `"system"` for `repo_merge` only and the CEO loses `repo_merge`; the gate requires the tester verdict for the PR head tree **and** a `pr.reviewed` approve at `head_sha` **and** checks `success`), `src/aicorp/runtime/dispatcher.py` (done = every task merged, then the final tester run), `src/aicorp/models/events.py` (`PR_STEP = "pr.step"` for the office timeline)
- Test: `tests/test_pr_steward.py`

**Interfaces:**
- Produces:
```python
StewardAction = Literal["wait", "ci_failed", "review", "changes_requested", "test",
                        "test_failed", "ready_to_merge", "merged", "conflict"]

def step_pr(services: Services, run_id: str, t: TaskState) -> StewardAction
def steward(services: Services, run_id: str) -> list[tuple[int, StewardAction]]
    # one pass over every task with status pr_open / changes_requested
def merge_ready(services: Services, run_id: str, pr: int) -> str   # merge sha; emits repo.merged
```
- `step_pr` order for the PR's current `head_sha`. Each step happens once per head sha, and a new push restarts the order:
  1. `mergeable is False` → memo the Fixer (`task` memo, refs `[task_ref, pr:n]`, body "Rebase branch X on main and resolve conflicts") → `conflict`.
  2. checks `pending` (or `none` in grace) → `wait`. `failure` → `review`-kind memo to the owner worker with each failed run's name and `log_tail` → `ci_failed`.
  3. No `pr.reviewed` at this sha → `review_pr` → `request_changes` sends the thread memo (Task 12) → `changes_requested`; `approve` → continue.
  4. No tester verdict for this head tree → `run_tester_on(worktree of the branch at head)`. Fail → memo to the owner worker with the failing checks → `test_failed`; pass → `ready_to_merge`.
  5. `ready_to_merge` + `merge_policy == "auto"` → `merge_ready` → `merged`, then `worktrees.remove`. With `"human"`, the graph routes to `merge_gate`, which interrupts with `{"kind": "merge", "pr", "title", "url", "review_summary", "checks"}`; the owner's answer `{"approve": bool, "note": str}` merges, or sends the note to the worker as a review memo.
- Retry cap per task: `settings.max_pr_rounds = 5` (CI fails + changes requested + test fails). Past that, the task's owner is told to stop and the CEO gets a `decision` memo to re-plan or drop the task.
- Final check: when every task is merged, `tester_branch` runs `run_tester` on `main`. Its verdict is the run's final verdict (unchanged semantics: retries go back to the CEO).
- The steward makes at most one `review_pr` call and one tester run per superstep, so the budget stays smooth. The rest wait for the next superstep.

- [ ] **Step 1: Write the failing tests** (local backend, fake worker, fake LLM with scripted reviewer replies):

```python
def test_happy_path_auto_merge(env):            # push -> checks success -> approve -> tester pass -> merged
def test_ci_failure_goes_to_branch_owner(env):  # memo to builder with log tail, not to CEO
def test_changes_requested_then_fixed(env):     # 2nd worker run on same branch -> approve -> merged
def test_steward_ignores_stale_approval(env):   # approve at sha1, worker pushes sha2 -> review again
def test_conflict_goes_to_fixer(env):           # two tasks touch same line; second becomes unmergeable
def test_human_policy_interrupts_then_merges(env):
def test_human_policy_rejection_sends_note(env):
def test_round_cap_escalates_to_ceo(env):
def test_merge_refused_without_review(env):     # direct RepoManager.merge_pr -> RepoDenied
def test_run_done_only_when_all_tasks_merged_and_main_passes(env):
def test_kill_switch_stops_steward(env):        # killed run -> no review, no merge
```

- [ ] **Step 2–4:** fail → implement → pass. Then run the fake e2e: `uv run --no-sync pytest tests/e2e -q`.
- [ ] **Step 5: Office view.** Show `pr.step` events in the timeline and the merge interrupt as an approval card. Check `node --test tests/ui`, then `uv run aicorp serve --fake` and open http://127.0.0.1:8765/ to see a full fake run reach "merged" for every task.
- [ ] **Step 6: Commit** — `git commit -m "PR steward: CI and review loops, tester per PR, merge policy"`

### Task 14: Final deliverable — README check and verified report per PR

**Files:**
- Modify: `src/aicorp/roles/report.py`, `src/aicorp/roles/tester.py` (final `main` check adds `readme` to `Verdict.checks`)
- Test: `tests/test_final_report.py`

**Interfaces:**
- `readme` check passes when `README.md` exists on `main` and contains a heading matching `(?i)^#+\s*(run|usage|getting started|install)` followed by a fenced code block. A failure is a failed final verdict: the run goes back to the CEO, who assigns a docs task.
- `write_verified_report(services, run_id)` adds a section per merged PR: number, task, CI result, review verdict and summary, and what the tester ran vs. could not run at that head. It is committed to `main` as `VERIFIED_REPORT.md` through the system merger (the last commit of the run, pushed by `backup.backup`).

- [ ] **Step 1: Write the failing tests** — README missing → final verdict fails with `readme`; README present → passes; report lists every merged PR with its CI/review/test lines; report says "not run" for checks that were skipped.
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5: Full suite in background** — `uv run --no-sync pytest -q` (about 10 minutes). All green before the branch is finished.
- [ ] **Step 6: Docs.** Update `README.md` (worker setup: install `claude` / `codex` CLIs, which keys), `docs/GUIDE.md`, `docs/github-integration.md` (PR flow), `docs/decisions.md` (CLI versions checked, the GitHub self-approval decision, no containers), `CHANGELOG.md`.
- [ ] **Step 7: Commit** — `git commit -m "README check and per-PR verified report"`

---

## Phase 6: Cloud and desktop (separate spec and plan — not built here)

Spec §6 adds a hosted control plane (Postgres history, Redis live state, a sandbox per worker, a GitHub App or OAuth app instead of a personal token), a desktop thin client, and an optional local runner that connects outbound. Each of these has open decisions that are the owner's to make, not the implementer's:

1. **Worker isolation in the cloud.** Workers run `Bash` with real tools, so a hosted service needs containers or microVMs per worker. That reverses the 2026-12-03 "no containers" decision for hosted mode only, and the Docker egress allowlist issue (memory: proxy on Docker Desktop) has to be solved or replaced.
2. **Credentials.** Hosted runs can't use plan logins (Global Constraints), so users bring API keys. That needs encrypted per-user key storage and a billing story.
3. **GitHub.** A GitHub App gives a separate bot identity. That would also let the Reviewer post real `APPROVE` reviews.
4. **Redis.** The current event bus already has a Postgres implementation (`tests/test_bus_pg.py`). Decide whether Redis is needed at all before adding it.

Next step after this plan ships: brainstorm the cloud spec (`superpowers:brainstorming`), then write its own plan.

---

## Spec coverage

| Spec | Task |
|---|---|
| §1 coding only, fixed roles, done definition | 1, 2, 13 (all merged + main passes), 14 (README, report) |
| §2 LangGraph orchestration; workers are Claude Code/Codex in own sandbox + worktree | 6, 7, 8, 9 |
| §3 sign-up decides worker type; per-agent model; cheapest default; plan-terms check | 4, 10; Global Constraints (plan logins) |
| §4 orchestration model per role; Reviewer/Tester independent; budget guardrails | 3, 4, 7 (ledger reserve/settle), 13 (one review/test per superstep) |
| §5.1 spec + task list | 5 |
| §5.2 repo in user's account | existing (`repo_create`) + 11 (CI workflow) |
| §5.3 branch + worktree + PR per task | 6, 7 |
| §5.4 CI failures back to branch owner | 11, 13 |
| §5.5 Reviewer comments thread by thread | 12, 13 |
| §5.6 Tester records ran / could not run | 13, 14 |
| §5.7 merge after approve + green; auto or human | 13 |
| §5.8 conflicts to Fixer | 13 |
| §5.9 README + verified report | 14 |
| §6 cloud, desktop, local runner | Phase 6 (separate plan) |
