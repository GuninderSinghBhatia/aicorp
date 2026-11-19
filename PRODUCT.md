# Product
<!-- impeccable:product-schema 1 -->

Source: docs/MASTER_PROMPT.md Part B (owner-approved spec) and docs/decisions.md. No interview was run
for this file (the S6 brief said not to ask the owner); every line below is taken from those
documents, and inferences are marked "(inferred)".

## Platform
web

## Users

One person: the owner. They act as the client of an AI company. They type one goal, approve the
org chart the CEO proposes, take a seat in strategy meetings (typing or by voice), watch the
company work, and can stop everything with the kill switch. They run it locally on their own
machine (`aicorp serve`, bound to 127.0.0.1), usually with the office open in a browser tab beside
their editor or terminal while a run plays out (inferred from the local-only server and the
CLI-first build order).

## Product Purpose

AI Corporation turns one prompt into a deliverable by running a company of AI agents: a CEO
designs the org for the goal, teams hire sub-agents within limits, HR governs token spend, an
independent tester gives an objective verdict, and meetings bring the owner in at milestones.

It exists "for the love of the game": learning, craft, a system that feels alive. It is not a
product, not a startup, not a portfolio piece. Optimize for understanding and elegance over speed
to market. Success for the office UI: the owner can see at a glance who is working, who is
blocked, what it costs, what was decided, and can act (approve, speak, kill) without hunting.

## Positioning

Event-first: every action is one event on one log, and the office, replay, kill switch, HR and
tester all read that log. The office view is a literal fold of the event stream, so a replay of a
finished run looks exactly like the live run did. HR token governance and a tester nobody in the
company can overrule are first-class, and the human really sits in meetings, with voice.

Neighbours to know but not copy (code or branding): Paperclip, OneManCompany (which also has a
retro office UI), Boletus, MetaGPT, ChatDev.

## Operating Context

- A run: goal in, org proposal, owner approval gate, hiring, work (memos between agents, tool
  calls, artifacts), meetings at milestones (after planning, first working build, before
  delivery), tester verdict, finished / failed / halted.
- The owner's interrupts: approve or reject the org (with an optional note); speak or skip in a
  meeting seat; push-to-talk voice through the browser's Web Speech API.
- Spend: a company cap, per-agent budgets, a hiring freeze near the cap, budget warnings.
- Replay: any finished run can be scrubbed event by event with no LLM calls.
- Fake LLM mode (`--fake`) for demos and tests.

## Capabilities and Constraints

- UI is plain HTML + ES modules served by FastAPI from `src/aicorp/ui` (no npm, no build step).
- UI run state comes ONLY from folding the event stream (`ui/state.js`, frozen, parity-tested
  against the Python reducer). REST is for the run list, actions and voice config only.
- Live updates over Server-Sent Events; reconnects with `after_seq`.
- Must work offline: no CDN, fonts self-hosted or system.
- Limits: depth 2 below the CEO, 12 agents per company.
- Agent activity vocabulary: working, idle, blocked, retired. Run status: planning, awaiting
  approval, running, finished, failed, halted (and "stopping" once killed).
- Protected agents (independent tester, HR) report to the owner, not the CEO.

## Brand Commitments

- Working name "AI Corporation" (rename freely, per the spec).
- The owner asked (V5) for a pixel-art office restyle. Binding for the office UI.
- Red is the kill switch (incumbent convention, kept).

## Evidence on Hand

- Recorded event logs: `tests/fixtures/v4_*.events.json` (shortener, content studio, todo with
  meeting, malformed). Real runs land in `$AICORP_HOME`.
- No logos, mascots or illustrations exist; sprites must be drawn originally.

## Product Principles

1. The log is the truth: the UI shows what the events say, nothing invented.
2. Cost is never hidden: spend against cap is always on screen.
3. The owner is in the room: their seat, their turn, their kill switch are always findable.
4. Independence is visible: the tester and HR sit apart from the CEO's teams.
5. Alive, not busy: motion signals state (working, waiting), never decoration.

## Accessibility & Inclusion

WCAG AA contrast, full keyboard use, visible focus, real text (not text in images), works at
phone width, respects prefers-reduced-motion (inferred standard; set by the S6 brief).
