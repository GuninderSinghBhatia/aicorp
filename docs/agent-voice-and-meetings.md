# Agent voice, personas and listening in

Agents sound like coworkers, but their personality never changes the work. Meetings run
silently unless you open a room to listen.

## Personas

Every agent has a persona, stored with its row in the org chart (`agents.persona_json`):

```json
{
  "name": "Maya",
  "voice": "calm, dry humor, thinks out loud",
  "quirks": ["says 'okay so' before a plan", "hates vague specs"],
  "tone_with_peers": "casual, direct",
  "tone_with_human": "friendly, brief, no jargon",
  "catchphrase_limit": 20,
  "inherited_from": null,
  "tts_pitch": 1.1,
  "tts_rate": 0.95
}
```

- **Who writes it.** The CEO can give each seat a persona in its org proposal
  (`RoleProposal.persona`) and give a hire one (`HireRequest.persona`), in the same model
  call that does the work, so there's no extra call or cost.
- **HR checks it** (`roles/personas.py`, `personas.hire`). HR fills in any missing persona
  from its pool. It replaces a near-duplicate (the same name, or almost the same voice,
  quirks and tone as a colleague) and records why in a `persona.updated` event. It also
  gives every agent its own read-aloud pitch and rate. The pool choice is seeded by run and
  agent name, so a resumed run hires the same people.
- **Sub-agents** get a toned-down version of their parent's style ("a quieter take on: …"),
  with their own name, one quirk of their own, and `inherited_from` set to the parent's name.
- **Saved and traceable.** The persona survives restarts, and the `agent.hired` event
  carries it. You can edit it from the office (select a person, then **Persona**) or with
  `PUT /api/runs/{id}/agents/{agent_id}/persona`. Each edit is a `persona.updated` event.
  An edit that makes two agents sound alike is allowed, but you get a warning.

### Style only

A persona reaches two prompts and nothing else:

1. The agent's turn, as a separate block at the end of the system prompt. It only shapes
   the optional `say` line of `send_memo`. The task (inbox and files) stays in its own
   message.
2. Its speech in meetings.

Both prompts state that a persona never changes facts, decisions, code, files, tool
arguments, memo subjects or bodies, reports or verdicts. The tester's verdict, reports and
README come from code paths that never see a persona.

## Two layers in every handoff

| Part | What it is | Where it shows |
|---|---|---|
| payload | the memo (`memo.sent`: subject, body, refs), unchanged | traces, Memos panel |
| say | `send_memo(say=…)`, a short line in the agent's voice | the **Team chat** room, only if you open it |

A `say` line becomes an `agent.said` event (room `team`, speaker, persona name,
recipients and the memo ids it went with). It is capped at 2 sentences and 200
characters. A catchphrase used again within `catchphrase_limit` lines is cut out. It costs
a few output tokens in the agent's own call, which the agent's budget (and HR's
payroll) already counts. A memo with no `say` adds nothing.

## Meetings are optional to listen to

- **Silent by default.** The office's event stream, `/events` and `/snapshot` carry
  `meeting.message` and `agent.said` without their `text`. The office still knows a
  meeting is in session and who is speaking (bubbles show "…"), but no words reach the
  browser.
- **Open a room to listen.** The Meeting panel lists the rooms: each meeting, plus Team
  chat. A green dot marks one that's in progress. Opening a room loads its transcript and
  streams new lines from `/api/runs/{id}/rooms/{room}/stream`. Closing the panel or
  switching rooms closes that connection.
- **Listening changes nothing.** Meetings run the same either way, and nothing is
  generated for listeners.
- **Replay.** Every line stays in the event log, so a past room replays from
  `/rooms/{room}/transcript`.
- **Your seat.** When a meeting needs you, that room opens with the reply box. This is one
  of the three alerts.
- **Voice is opt-in.** Read-aloud is off until you turn it on (Settings, or "Read this room
  aloud" in the panel). It reads only new lines of the room you have open, in each
  persona's own voice. It never reads the backlog and never reads a room you haven't
  opened. `AICORP_MEETINGS_VOICE=off` turns it off entirely.
- **Alerts.** Chimes, which are off until you turn them on, sound only when a decision is
  needed (org approval or your meeting seat), on a budget block (hiring freeze), and when
  the task is done (the run ends). New memos no longer chime.

### Settings

`GET /api/meetings/settings`:

```yaml
listen_default: false        # AICORP_MEETINGS_LISTEN_DEFAULT=1 pushes chatter to every open office page
stream_on_room_click: true
voice_playback: opt_in       # or "off" (AICORP_MEETINGS_VOICE=off)
transcript_store: true       # always: the event log keeps every line
notify_human_only_on: [decision_needed, budget_block, task_done]
```

## API

| method | path | notes |
|---|---|---|
| GET | /api/meetings/settings | as above |
| GET | /api/runs/{id}/rooms | rooms with `live` and line counts, no words |
| GET | /api/runs/{id}/rooms/{room}/transcript | every line: speaker, persona name, text, round or recipients, voice |
| GET | /api/runs/{id}/rooms/{room}/stream | SSE: `line`, then `closed` (meeting over) or `end` (run over) |
| GET / PUT | /api/runs/{id}/agents/{agent_id}/persona | read or replace a persona; PUT answers with a `warning` if it sounds like a colleague |

## Spec vs. built

| Spec (owner's upload, 2026-12-04) | Built |
|---|---|
| Persona card per agent, generated by the CEO at hiring, stored by HR | Yes. The CEO writes it in the proposal or hire request, and HR fills, checks and stores it |
| Persona in the system prompt, task prompt separate | Yes |
| HR checks for near-duplicate personas | Yes: name, voice, and a similarity check on voice, quirks and tone |
| Personality is style only | Yes, in the prompts. The persona can't reach verdicts or reports in code, but the model *could* still let style leak into a memo body. Nothing checks for that |
| 1–2 sentences of chatter, no repeated catchphrases | Capped in code; catchphrase limit enforced |
| Sub-agents inherit a toned-down style | Yes |
| Persona stored, survives restarts, editable by the human | Yes |
| `{payload, say}` on every message | On memos (`send_memo`), the only agent-to-agent message. Meeting speech is all `say` |
| `say` in a `meeting_log` channel keyed by meeting id | Event log, keyed by room (meeting id, or `team`) |
| Redis pub/sub, UI subscribes only when the room is open | No Redis. The room's own SSE connection opens only while the room is open, and the main stream carries no words |
| Postgres transcript per meeting | The event log (SQLite or Postgres) is the transcript |
| Client-side TTS, distinct voice per persona | Yes: browser speech with each persona's own pitch and rate |
| `say` counted by HR's token budget | Yes, since it's part of the agent's own call |
| Trace metadata for `say` | `agent.said` carries the memo ids it went with |
| Notify only on decision / budget block / task done | Chimes yes. "Budget block" means the hiring freeze; a run halted on budget alerts as "task done" (run ended) |
| Room indicator dot, no auto-popups | Yes. The one automatic opening is your own meeting seat, which is a decision you have to make |
