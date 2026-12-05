# Dynamic model routing

Agents no longer always use the one model their role was given. Each turn goes to the
cheapest Claude model that can do it well, at most one step from the role's model.
Design: [specs/2026-12-03-dynamic-routing-design.md](superpowers/specs/2026-12-03-dynamic-routing-design.md).
Code: `src/aicorp/runtime/router.py`, `src/aicorp/runtime/routellm_signal.py`.

## What it does with the default models

The ladder is Haiku → Sonnet → Opus (one ladder for the Claude plan, one for the API).
A turn moves at most one step from the role's model.

| Who | Role's model | Easy work | Normal work | Hard work |
|---|---|---|---|---|
| CEO planning, tester | Opus | Sonnet | Opus | Opus |
| HR reports, handbook | Haiku | Haiku | – | – |
| Builders, writers, other workers | Haiku | Haiku | Haiku | Sonnet |
| Planner, architect, fixer, debugger | Haiku | Haiku | – | Sonnet (always hard) |

So a Haiku worker never jumps to Opus, and Opus is used only where the role is set to Opus.

**Hard** means a CEO plan, tester work, a planner/architect/fixer/debugger turn, or an inbox
memo that reports a failure, rejection, bug, traceback or crash. **Easy** means HR work, or
a short turn (under about 2,000 tokens) with no tools. Everything else is normal.

Low budget: when an agent or the company has under 25% of its budget left, nothing steps
up and normal work steps down. A step up that would not fit in the budget stays on the
role's model.

The model is chosen once per agent turn, so every step of the turn uses the same model and
Claude's prompt cache keeps working.

## See what it did

Each `llm.call` event records `difficulty`, `route_reason`, and `routed_from` (the role's
model) when the call used a different model. You can see them in the Trace panel and with
`aicorp trace`.

## Switch it off or lock a role

- Off: `AICORP_ROUTING=0`, or `"routing_enabled": false` in `<home>/models.json`.
- Lock: `"locked_roles": ["ceo", "tester", "default"]` in `models.json` keeps those roles
  on their chosen model. `default` covers every role without a model of its own. The API
  is `PUT /api/account/models` with `locked_roles` and `routing_enabled`.

## RouteLLM (optional learned signal)

RouteLLM's local BERT router can refine the rating of ordinary worker turns. It scores the
turn's brief on this computer and never sees a tool result. A score of 0.7 or more makes the
turn hard; 0.3 or less makes it easy. Turns with a failure in the inbox, and the fixed
kinds (CEO, tester, HR), keep their rule rating.

```
uv sync --extra routellm          # PyTorch + transformers
set AICORP_ROUTING_LEARNED=bert   # PowerShell: $env:AICORP_ROUTING_LEARNED = "bert"
```

The first turn downloads the checkpoint `routellm/bert_gpt4_augmented` from Hugging Face.
If RouteLLM is not installed or fails, the log shows one warning and routing uses the rules.

Not used: RouteLLM's `mf` and `sw_ranking` routers, because they send every prompt to
OpenAI's embeddings API (an OpenAI API key, billed).

Checked on 2026-12-04 (Windows, CPU-only PyTorch, environment 1.3 GB; the first load took
about 4 minutes including the download). Scores for four sample briefs:

| Brief | Score | Effect |
|---|---|---|
| "Hi! What is 2 + 2?" | 0.42 | none |
| "Write a README title for a habit tracker app." | 0.11 | easy |
| Design a lock-free concurrent hash map in Rust... | 0.50 | none |
| Three hidden acceptance tests fail with a race condition... | 0.46 | none (the rules already make a failure hard) |

The scores bunch around 0.4–0.5, so in practice RouteLLM mostly marks clearly trivial
work as easy and rarely marks anything hard.

Limits to know about:
- RouteLLM was trained on single chat questions (GPT-4 vs Mixtral), not agent turns.
- The 0.3/0.7 thresholds are a first guess and need tuning on real runs.
- RouteLLM's last release was 0.2.0 (2024).

## Not built yet (from the spec)

- The lock toggles and the "Smart routing" switch in the account panel (the API already
  accepts them).
- Cross-provider fallback (Claude → ChatGPT and back).
- A "routing" section in the Metrics panel (calls stepped up/down, estimated saving).
- Detecting a retry after a failed turn.
