# Plan: connect your Claude account so agents run on Claude models

Status: Path A approved and built (2026-11-29), on branch `ui/new-run-panel`. Not yet run against
the real Claude API (see CHANGELOG "Not verified"). Path B V1 built for the owner's personal
use (2026-11-29, see its update below). Path C is not built.

## Goal

From the office UI, the owner connects their Claude account once. After that every run
uses Claude models (Opus 5.5 for the CEO and tester, Haiku 5.5 or Sonnet 5.5 for the other
seats) without editing environment variables. Budgets, the forecast, the kill switch and the
audit log keep working exactly as they do with the fake LLM.

## The constraint that decides the design

Anthropic's terms (Claude Code "Legal and compliance" and the Agent SDK overview, read
2026-11-29) separate two kinds of credential:

- **Claude subscription plans (Free, Pro, Max, Ultra)** sign in with OAuth and are meant for
  ordinary use of Claude Code and Anthropic's own apps. Third-party developers may not offer
  Claude.ai login in their own apps, may not route requests through plan credentials, and may
  not collect, store or pass along Claude.ai credentials or session tokens.
- **Developers building products, including agents built on the Agent SDK,** must use API
  key authentication through the Claude Console (or a supported cloud provider).

AI Corporation is a multi-agent product. So **AI Corp must not ask for, store or reuse a
Pro/Max login.** Doing so would break the terms, and Anthropic says it may enforce that
without notice. "Connect your Claude plan" therefore means **connecting a Claude Console
(API) account**, which is billed per token to the owner. Path B below is the one narrow
exception the terms allow, and it stays out of scope until it has been confirmed.

## What exists today

- Model strings are `provider:model`, built by LangChain `init_chat_model`
  (`runtime/llm.py`). Role defaults are already `anthropic:claude-sonnet-5-5` and
  `anthropic:claude-haiku-5-5` (`config.py`).
- Prompt caching for Anthropic models, retries, a fallback model and per-call timeouts are
  already in place.
- **Gap 1:** `langchain-anthropic` is not a dependency, so a real Anthropic run fails at the
  first model call.
- **Gap 2:** the price table holds placeholder prices. Several are above the real per-million-
  token prices (Opus 5.5 $4/$20, Sonnet 5.5 $2/$10, Haiku 5.5 $0.10/$0.50), Haiku 10x over,
  so forecasts and budget reservations would be far off.
- **Gap 3:** the only way to set a key or a model is through environment variables.
  The UI has no account or settings screen.

## Path A (recommended): connect a Claude Console account

### Steps

**A1. Make real Claude calls work (backend only).**
- Add `langchain-anthropic` to `pyproject.toml`. Keep the LangChain layer so other
  providers still work.
- Correct the price table for the 5.5 models, and add a test that fails when a
  default role model has no price.
- Default role models: CEO and tester `anthropic:claude-opus-5-5`, everyone else
  `anthropic:claude-haiku-5-5`, with `aicorp routing` still able to change them per role.
- Handle the newer models' API rules in the request builder: no assistant prefill, adaptive
  thinking with an `effort` level per role (low for the cheap seats, high for the CEO and
  tester), and the `refusal` stop reason recorded as an event and treated like a failed call
  (the fallback model then answers).

**A2. Credentials without AI Corp holding a raw key where possible.**

Two ways to connect, in this order:
1. **`ant auth login` (preferred).** Anthropic's CLI signs the owner in to their Console
   organisation through Anthropic's own flow and stores the profile under
   `~/.config/anthropic/`. AI Corp never sees a secret; it only checks that a credential
   exists.
2. **Paste an API key.** The key is stored in the OS keyring (the `keyring` package:
   Windows Credential Manager or the macOS Keychain), never in the database, an event, a log
   or the browser. Fallback when no keyring exists: `<home>/secrets/anthropic.key` with
   owner-only permissions.

Precedence stays `ANTHROPIC_API_KEY` env > stored key > `ant` profile, so CI and
existing setups behave the same. The existing redaction already scrubs `sk-ant-` strings
from tool output; add a test that a planted key never reaches an event, a log line or a
sandbox (the same pattern as the V7 secrets test).

Check before building: does `langchain-anthropic` honour the Anthropic SDK's
credential chain, including `ant` profiles? If not, the Anthropic provider gets a thin
adapter on the official `anthropic` SDK behind the same `LLM` interface.

**A3. A "Claude account" panel in the UI** (home screen, and a rail button in the office):
- Status: not connected / connected (method, organisation name if the API exposes it, key
  shown only as `sk-ant-…last4`).
- Connect: a button that shows the `ant auth login` command to run, or a key field. The key
  field is only offered on a loopback bind or with `AICORP_API_TOKEN` set, and it posts
  over the same authenticated API.
- **Test connection:** one tiny call to Haiku 5.5, which shows the latency and its real cost
  (a fraction of a cent).
- Models per role: dropdowns filled from the Models API (`GET /v1/models`), so new models
  appear without a release. Saved to `<home>/settings.json` below env variables, like
  `routing.json`.
- A spending note: "Runs are billed to your Claude Console account per token. Each run is
  capped by its budget."
- Disconnect: removes the stored key or forgets the profile choice.

**A4. Turn off `--fake` by default once connected.** `aicorp serve` without `--fake` and
without a credential shows the connect panel instead of failing the first run.

**A5. Verification.**
- Unit tests with a fake transport for every new code path. CI makes no real calls.
- One real smoke run per model tier with a $0.50 cap, run by the owner, with the cost
  shown in the version report. Compare the forecast against actual spend.
- Eval smoke: the five cheapest golden tasks on real models, to set the first real baseline.

### Out of scope for Path A
Billing, invoices and top-ups stay in the Claude Console. AI Corp only shows spend that it
measured itself.

## Path B (personal use only; needs confirmation first): an agent backend on Claude Code

The terms allow one thing for plan users: an end user signing in to the **unmodified Claude
Code binary** with their own subscription. A backend could run each agent turn through
`claude -p --output-format json` on the owner's machine, after the owner has signed in to
Claude Code themselves. AI Corp would never touch the token.

Why this is not in the build plan yet:
- Whether a multi-agent company driving Claude Code is "ordinary, individual usage" under
  the plan's usage limits is Anthropic's call, not ours. **The owner should confirm it with
  Anthropic (support or sales) before anyone builds it.**
- It cannot be offered to anyone else. It would have to refuse non-loopback binds, queued
  workers with `--parallel` above 1, and any shared deployment.
- Claude Code runs its own tools. They would all have to be off so that every action still
  passes AI Corp's governance gate, and the tester stays independent.
- Plan usage has no per-token price. Budgets would need a notional dollar figure from the
  price table, and the plan's own limits could stop a run part-way.

If confirmed, it becomes a separate, opt-in version. It must not change Path A.

**Update 2026-11-29: built V1 at the owner's request, without Anthropic's confirmation.** The
owner believed open-source apps were allowed; Anthropic's Agent SDK page (read live that day)
still says "Unless previously approved, Anthropic does not allow third party developers to
offer claude.ai login or rate limits for their products". The open-source rule the owner
had in mind is OpenAI's (Sign in with ChatGPT), not Anthropic's. The owner chose to use it
for personal use only, at their own risk. Built as described above: `claude-plan:<model>`
seats (`src/aicorp/claude_plan.py`, `src/aicorp/runtime/claude_plan_llm.py`), loopback only,
one call at a time, Claude Code's own tools off, budgets at API list prices, Path A
unchanged. **Do not offer this to anyone else or turn it on in a shared deployment.** Still
open from the owner's plan: a Codex app-server provider (the ChatGPT sign-in already exists),
an HR budget of messages and sessions per plan account, pausing agents and freezing hiring on
a usage-limit event, and several accounts through separate `CLAUDE_CONFIG_DIR`s.

## Path C (later, cheap to add): cloud providers

Amazon Bedrock, Google Vertex AI and Microsoft Foundry give access to the same models
through the owner's cloud account. With the LangChain layer this is mostly a matter of the
`provider:model` string, prices and a credential check in the same panel. Do it after
Path A if the owner asks.

## Build order and size

| Step | What | Size |
|---|---|---|
| A1 | Dependency, prices, new-model request rules, refusal handling | small |
| A2 | Credential chain, keyring storage, leak tests | small–medium |
| A3 | Claude account panel, test call, models per role | medium |
| A4 | Fake off by default once connected | small |
| A5 | Fake-transport tests, owner-run smoke runs, first real eval baseline | small, plus about $1–3 in real calls |

It follows the usual workflow: frozen contracts first (the `LLM` interface is unchanged,
plus a new `credentials` module and settings file), then parallel streams (S1 backend
A1–A2, S2 UI A3–A4), integration, a fresh reviewer, then the version report and the owner's
approval.

## Questions for the owner

1. Approve Path A as the way to "connect Claude"? (Billing is per token on your Console
   account, not your Pro/Max plan.)
2. Default models: Opus 5.5 for the CEO and tester, and Haiku 5.5 for everyone else, or
   Sonnet 5.5 for builders and fixers?
3. Do you want to ask Anthropic about Path B, or drop it?
