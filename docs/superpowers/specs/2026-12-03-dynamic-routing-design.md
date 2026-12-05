# Dynamic LLM routing: design

Date: 2026-12-03. Source spec: the owner's `dynamic-routing.md`.

## Why

Save tokens. Each LLM request should go to the cheapest model that can do it well: hard
steps to strong models, easy steps to cheap ones. A run should also keep going when one
provider is down or rate-limited.

## What exists today (do not rebuild)

- Per-role model choice: `Settings.role_models`, set from the Claude account panel
  (`<home>/models.json`), `routing.json` (`aicorp routing apply`, eval-tuned) and env vars.
  `Settings.model_for_role` in `src/aicorp/config.py`. An agent's `AgentSpec.model` is
  fixed at hire time.
- Budget guardrails: `governed_call` (`src/aicorp/runtime/llm.py`) runs
  gate check → reserve the worst case → call → `llm.call` event → ledger settle. This is
  the only way code calls an LLM. The budget pause (this branch) handles running out.
- Fallback: `FallbackLLM` asks one fixed `settings.fallback_model` after the primary
  fails; Anthropic's server-side fallback handles refusals. Both emit `llm.fallback`.
- Usage: ledger + `llm.call` events feed the Metrics panel.
- Providers: `anthropic:` (API key), `claude-plan:` (owner's Pro plan via the `claude`
  CLI), `chatgpt:` (Sign in with ChatGPT). `chatgpt_llm._to_input` already sends text only,
  so Claude-only blocks (thinking, fallback) never reach OpenAI.

## Goals

1. A rules-based difficulty rater: simple / medium / hard.
2. A router that moves a turn at most **one step** cheaper or stronger than the agent's
   own model, from the rating and the budget left.
3. A per-role **lock** in the account panel: a locked role always uses its chosen model.
4. Cross-provider fallback: Claude failing → ChatGPT when the owner is signed in, and
   ChatGPT failing → the role's Claude model; otherwise today's `fallback_model`.
5. Every routed call is visible: what the agent would have used, what it used, why.

## Non-goals

- No LLM call to rate difficulty (owner's decision: rules only).
- No separate router service or the "smart inference router" project (owner's decision:
  build inside AI Corp; it can be extracted later).
- No change to `aicorp routing suggest/apply`: it keeps setting each role's default; the
  new router moves around that default.

## Anti-goals (a failure even if it works)

- Breaking the budget cap: a stronger routed model must never overshoot the reservation.
- Costing more than it saves: switching model mid-turn throws away Claude's prompt cache.
- Surprising the owner: a locked role, or routing switched off, must behave exactly as
  today.

## Approaches considered

- **A. Decide once per turn, inside the `governed_call` path (chosen by the owner).** The
  model is picked at the start of an agent turn and kept for every step of that turn.
  The reservation is priced at the routed model, so the cap stays exact, and the prompt
  cache keeps working within the turn.
- B. Decide on every call. Closest to the spec's wording, but every switch loses the
  prompt cache and one turn can hop between models.
- C. A client wrapper like `FallbackLLM`. Cleanest code, but it picks the model after the
  money is reserved at the old model's price, so a step up can overshoot. Rejected.

## Design

### New module: `src/aicorp/runtime/router.py`

Pure functions, no I/O except reading settings and the ledger.

```python
Difficulty = Literal["simple", "medium", "hard"]

class RouteDecision(BaseModel):
    model: str            # the model to call
    default_model: str    # agent.model
    difficulty: Difficulty
    reason: str           # short, e.g. "hard: tester rejected last build"
    locked: bool = False

def rate(signals: RouteSignals) -> tuple[Difficulty, str]
def route(services, agent, signals) -> RouteDecision
```

`RouteSignals` holds what is known before the call: `kind` (see below), `role`,
estimated input tokens, number of tools offered, and turn facts (inbox has a test
failure / review rejection / bug report; this is a retry after a failed turn).

### Rating rules (first version; the builder may tune thresholds)

Call-site kind sets the base rating:

| Kind (call site) | Base |
|---|---|
| `ceo_plan` (graph.py CEO, ceo.py template choice) | hard |
| `tester_prepare`, `tester_review` (tester.py) | hard |
| `meeting` (meeting.py) | medium |
| `hr_report`, `handbook` (hr.py, handbook.py) | simple |
| `agent_turn` (agent_turn.py) | from the role and turn facts below |

For `agent_turn`: roles `planner`, `architect`, `fixer`, `debugger` → hard; other roles
→ medium. Role names are free-form (the CEO proposes them), so match on the role key
case-insensitively and treat anything unrecognised as medium. Then adjust: inbox carries a test failure, review rejection or bug report →
hard; retry after a failed turn → hard; small prompt (under ~2K estimated input tokens)
with no tools → simple. Unknown kinds → medium (no move).

### Routing rules

1. Routing off (`settings.routing_enabled` false) or role locked → the agent's model.
2. Find the agent's model on a ladder (below). Not on any ladder → the agent's model.
3. simple → one rung cheaper; hard → one rung stronger; medium → stay. Clamp at the
   ends of the ladder. Never more than one rung from the agent's model.
4. Low budget: when the agent's remaining budget, or the company's, is under
   `settings.routing_low_budget_fraction` (default 0.25) of its allocation, never step
   up, and medium also steps one rung cheaper.
5. A step up must fit: if the reservation at the stronger model would fail, stay on the
   agent's model instead of aborting the turn.

### Learned signal: RouteLLM (added 2026-12-04, owner's choice "hybrid")

The owner asked for the RouteLLM library (lm-sys/RouteLLM). Its routers return a
"strong-model win rate" in [0, 1] for one prompt. Facts that shaped the choice:

- `mf` and `sw_ranking` send every prompt to OpenAI's embeddings API (an OpenAI API key,
  billed; prompt text leaves the machine). Not used.
- `bert` is a local classifier (PyTorch + transformers; 1.3 GB on Windows with CPU PyTorch, more with CUDA; a
  checkpoint from Hugging Face on first use). This is the one used.
- It routes between two models only, was trained on single questions (GPT-4 vs Mixtral),
  and was last released in 2024. Importing it builds an OpenAI client at import time and
  fails without `OPENAI_API_KEY` (upstream PR #91, unmerged): the adapter sets a
  placeholder key for the import only. The placeholder is never used for a call.

How it combines with the rules (rules stay first, RouteLLM only refines):

- Opt-in: `settings.routing_learned = "bert"` (env `AICORP_ROUTING_LEARNED=bert`;
  default `"off"`). The package is the optional extra `routellm`
  (`uv sync --extra routellm`). Not installed or failing to load → rules only, one
  warning in the log, never an error.
- Only for `agent_turn` calls whose rating came from the role alone (no turn fact). A
  turn fact (test failure, rejection, bug report) and the fixed kinds (CEO plan, tester,
  HR) keep their rule rating.
- Scored text: the turn brief (the last human message before the first step, at most
  2,000 characters), never a tool result. Scored once per turn, on this machine.
- win rate ≥ `routing_learned_hard` (0.7) → hard; ≤ `routing_learned_simple` (0.3) →
  simple; in between → the rule rating. The thresholds are a first guess and need tuning
  on real runs.
- The `llm.call` event records `learned_score` (rounded to 2 places) when it was used.

### Ladders

`settings.routing_ladders: list[list[str]]`, cheapest first. Defaults:

- `anthropic:claude-haiku-5-5`, `anthropic:claude-sonnet-5-5`, `anthropic:claude-opus-5-5`
- the same three with the `claude-plan:` prefix

A ladder never crosses providers (routing does not switch provider; only fallback does).
ChatGPT has no default ladder because model slugs come from the signed-in account; an
owner can add one with `AICORP_ROUTING_LADDERS` (JSON). The fake model has none, so fake
runs and existing tests are unchanged unless a test sets a ladder.

### Wiring (approach A)

- `governed_call(services, agent, messages, tools, *, kind="agent_turn",
  decision: RouteDecision | None = None)`. When `decision` is None it calls `route` itself
  (single-call sites: CEO, tester, HR, handbook, meetings each pass their `kind`). It
  then works on `agent.model_copy(update={"model": decision.model})`, so the gate,
  reservation (which already includes fallback models), the call and the ledger all use
  the routed model.
- `agent_turn._turn_loop` computes the decision once before the step loop and passes it
  on every step. The loop re-reads the agent row each step; it re-applies the routed
  model to that fresh row. One turn = one model.
- The `llm.call` event payload gains `routed_from` (when it differs), `difficulty`,
  `route_reason`. No new event type is needed. Effort (`role_effort`) stays the role's.

### Lock

- `models.json` gains `"locked_roles": ["ceo", ...]`; `load_model_choices` /
  `apply_model_choices` read it into `settings.routing_locked_roles`.
- `PUT /api/account/models` accepts `locked_roles`. The account panel's model picker
  gets a small lock toggle per role, plus one "Smart routing" on/off switch that writes
  `routing_enabled` to the same file. Env override: `AICORP_ROUTING=0`.
- Default: routing on, no roles locked.

### Cross-provider fallback

`FallbackLLM` takes a fallback chooser instead of one fixed model:

- primary is `anthropic:` or `claude-plan:` and ChatGPT is signed in → the ChatGPT
  fallback model (`settings.chatgpt_fallback_model`, default: the first model in the
  signed-in account's list);
- primary is `chatgpt:` → the role's model from `model_for_role` if that is a Claude
  model, else `fallback_model`;
- otherwise → `settings.fallback_model` (today's behaviour); none → no fallback.

`governed_call` prices the chosen fallback into the reservation (it already does this for
`fallback_model`; extend it to call the same chooser). Same `llm.fallback` event.

### Metrics

The Metrics panel adds "routing": calls stepped down, stepped up, and an estimated
saving = sum over routed calls of (cost at `routed_from` price − actual cost). Computed
from the `llm.call` events in `observability/metrics.py`.

## Constraints

- `governed_call` stays the only LLM entry point; budget is a hard cap.
- Never log prompts or keys; `route_reason` is a fixed phrase, not prompt text.
- `claude-plan:` seats stay personal use, one call at a time (unchanged).

## Testing

- Unit: `rate` for each kind and turn fact; `route` for each rung, clamping, lock,
  routing off, low budget, unaffordable step-up, model not on a ladder.
- `governed_call` with a test ladder over fake models: the reservation and charge use the
  routed model; the event carries `routed_from`.
- `agent_turn`: every step of one turn uses the same model.
- `FallbackLLM`: Claude → ChatGPT when signed in, → `fallback_model` when not, ChatGPT →
  Claude.
- Account API: `locked_roles` and `routing_enabled` round-trip through `models.json`.

## Calls I made (owner, please check)

- Routing is on by default; a "Smart routing" switch turns it off.
- Which roles count as hard (`planner`, `architect`, `fixer`, `debugger`) and the
  ~2K-token "small prompt" line.
- Low budget = under 25% left, and then medium also steps down.
- A step up that would not fit the budget quietly stays on the agent's model.
- ChatGPT gets no ladder by default (its model names vary by account), so ChatGPT seats
  are only routed if a ladder is configured.
- Lock is per role (the panel picks models per role), not per individual agent.

## Left to the builder

- Exact rule thresholds and the role list for "hard", within the rules above.
- How the inbox facts are detected (memo kinds or keywords already in the store).
- The panel's lock and switch styling, following the existing account panel.
