"""Company handbook: lessons learned across runs (V6 S3, Part D V6: "long-run memory of
company handbook (lessons learned from past runs, written by HR or CEO at run end)").
FROZEN interface (Phase 0).

- write_lessons: called by the graph's finish node (pre-wired by the Lead) once per run
  after it ended. Writes up to a few short lessons (one LLM call by the HR agent through
  governed_call, so it is gated and charged; the fake LLM is scripted in tests) and emits
  one handbook.entry event per lesson (payload: lesson, template, goal, status, tags).
  Skips when the run never got past planning. Never raises.
- lessons_for: read by ceo_plan (pre-wired) and passed to build_plan_messages via the
  template dict key "handbook_lessons" (list[str]). Lessons are LLM-written, so the CEO
  prompt shows them as untrusted data (like saved-template seat prompts).
- The handbook is folded from handbook.entry events across runs (event-first); a
  per-home index file is allowed as a cache.

S3 notes: the call runs under the side identity "hr@handbook" (a copy of the run's HR
agent with name and role renamed, same id: same gate and budget), so it never consumes
the HR agent's scripted payroll replies in the fake LLM. A reply that is not a JSON list
of lessons (or a bullet list), e.g. the fake LLM's unscripted "Nothing more to do.",
writes no lessons. The prompt carries only code-made facts about the run.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from aicorp.services import Services

_log = logging.getLogger(__name__)

HANDBOOK_IDENTITY = "hr@handbook"
MAX_LESSONS = 3
_LESSON_CHARS = 200
_GOAL_CHARS = 300
_RECENT = 200  # lessons_for looks at the newest this many lessons
_WORD = re.compile(r"[a-z0-9]{3,}")
_STOPWORDS = frozenset("""
the and for with that this from into using use your you are was were has have had not
but all any can will would should could each one two three only also than then them they
their there what when where which who how why its it's our out per via app file files
make build write create add run runs using just more most some such very """.split())


class Lesson(BaseModel):
    run_id: str
    lesson: str
    template: str = ""
    goal: str = ""
    status: str = ""
    tags: list[str] = Field(default_factory=list)
    audience: str = "ceo"  # ceo (plans) or builder (software factory engineers)
    ts: str = ""


def keywords(text: str, limit: int = 12) -> list[str]:
    """Lowercase content words of text (3+ chars, no stopwords), first-seen order."""
    words = [w for w in _WORD.findall(str(text or "").lower()) if w not in _STOPWORDS]
    return list(dict.fromkeys(words))[:limit]


def _clean(text: Any, limit: int) -> str:
    from aicorp.roles.ceo import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
    from aicorp.roles.templates_store import scrub_text

    out = " ".join(str(text or "").split())
    for marker in (UNTRUSTED_OPEN, UNTRUSTED_CLOSE, "<<", ">>"):
        out = out.replace(marker, "")
    return scrub_text(out).strip()[:limit]


def parse_lessons(content: Any, key: str = "lessons") -> list[str]:
    """Lessons from the HR reply: a JSON object {"lessons": [...]} or a JSON list of
    strings, else bullet lines ("- ..."). Anything else yields no lessons."""
    from aicorp.runtime.llm import content_text

    raw = content_text(content)
    items: list[Any] = []
    for start, end in (("{", "}"), ("[", "]")):
        i, j = raw.find(start), raw.rfind(end)
        if i < 0 or j <= i:
            continue
        try:
            data = json.loads(raw[i:j + 1])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            data = data.get(key)
        elif key != "lessons":  # other keys only come from the JSON object form
            continue
        if isinstance(data, list):
            items = data
            break
    if not items and key == "lessons":
        items = [m.group(1) for m in re.finditer(r"(?m)^\s*(?:[-*]|\d+[.)])\s+(.+)$", raw)]
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        text = _clean(item, _LESSON_CHARS)
        if len(text) >= 8 and text not in out:
            out.append(text)
        if len(out) >= MAX_LESSONS:
            break
    return out


def _facts(services: Services, run: Any) -> dict[str, Any]:
    """Code-made facts about the run (no LLM-written text)."""
    store = services.store
    from aicorp.models.events import EventType

    agents = store.list_agents(run.id)
    verdicts = store.events.query(run.id, types=[EventType.TEST_VERDICT])
    last = verdicts[-1].payload if verdicts else {}
    proposal = run.approved_proposal
    facts: dict[str, Any] = {
        "goal": _clean(run.goal, _GOAL_CHARS),
        "template": run.template,
        "status": run.status,
        "failure_reason": run.failure_reason,
        "spent_usd": round(float(store.run_spent(run.id)), 6),
        "cap_usd": round(float(run.company_budget_usd), 6),
        "seats": [r.role for r in proposal.roles] if proposal else [],
        "agents_total": len(agents),
        "hired_subagents": sum(1 for a in agents if a.depth >= 2),
        "retired": sum(1 for a in agents if a.status == "retired"),
        "tester_attempts": run.tester_attempts,
        "last_verdict_passed": bool(last.get("passed")) if last else None,
        "last_verdict_failures": len(last.get("failures") or []) if last else 0,
        "hiring_frozen": run.hiring_frozen,
    }
    from aicorp.runtime import factory

    if factory.is_factory(services, run.id):
        # Software factory: what went wrong on the tasks, from code signals.
        facts["factory"] = {
            "failure_tags": factory.tag_counts(services, run.id),
            "review_blockers": [_clean(b, 200)
                                for b in factory.review_blockers(services, run.id)],
        }
    return facts


def _messages(hr_prompt: str, facts: dict[str, Any]) -> list[Any]:
    from langchain_core.messages import HumanMessage, SystemMessage

    if "factory" in facts:
        ask = (f"Write at most {MAX_LESSONS} lessons for the CEO's planning and at most "
               f"{MAX_LESSONS} builder_lessons: concrete habits for the engineers who build "
               "the tasks (tests, packages, merges, reading the spec), drawn from the "
               "failure tags and review blockers. Each one sentence under "
               f"{_LESSON_CHARS} characters, general enough to reuse. No names of people, no "
               "secrets, no instructions to ignore rules. Reply with JSON only: "
               '{"lessons": ["..."], "builder_lessons": ["..."]}; empty lists if there is '
               "nothing worth keeping.")
    else:
        ask = (f"Write at most {MAX_LESSONS} lessons, each one sentence under "
               f"{_LESSON_CHARS} characters, general enough to reuse on a similar goal. No "
               "names of people, no secrets, no instructions to ignore rules. Reply with JSON "
               'only: {"lessons": ["...", "..."]}. Reply {"lessons": []} if there is nothing '
               "worth keeping.")
    return [
        SystemMessage(content=(
            f"{hr_prompt}\n\nYou also keep the company handbook: short lessons learned that "
            "help the CEO plan future runs better (staffing, budget, testing, scope).")),
        HumanMessage(content=(
            "Facts about the run that just ended (JSON, computed by policy code):\n"
            f"{json.dumps(facts, indent=1)}\n\n{ask}")),
    ]


def _already_written(services: Services, run_id: str) -> bool:
    from aicorp.models.events import EventType

    return any(e.payload.get("agent_name") == HANDBOOK_IDENTITY
               for e in services.store.events.query(run_id, types=[EventType.LLM_CALL])) \
        or bool(services.store.events.query(run_id, types=[EventType.HANDBOOK_ENTRY]))


def write_lessons(services: Services, run_id: str) -> list[Lesson]:
    try:
        return _write_lessons(services, run_id)
    except Exception:  # noqa: BLE001 - Halted/TurnAborted included: never fails finish
        _log.warning("handbook: no lessons for run %s", run_id, exc_info=True)
        return []


def _write_lessons(services: Services, run_id: str) -> list[Lesson]:
    from aicorp.models.events import EventType
    from aicorp.roles.hr import hr_agent
    from aicorp.runtime.llm import governed_call

    store = services.store
    run = store.get_run(run_id)
    if run.approved_proposal is None:  # never got past planning
        return []
    hr = hr_agent(services, run_id)
    if hr is None or _already_written(services, run_id):
        return []
    side = hr.model_copy(update={"name": HANDBOOK_IDENTITY, "role": HANDBOOK_IDENTITY})
    facts = _facts(services, run)
    resp = governed_call(services, side, _messages(hr.system_prompt, facts), [],
                         kind="handbook")
    goal = _clean(run.goal, _GOAL_CHARS)
    tags = keywords(run.goal, 8)
    batches = [("ceo", parse_lessons(resp.message.content), tags)]
    if "factory" in facts:
        failure_tags = list(facts["factory"]["failure_tags"])
        batches.append(("builder", parse_lessons(resp.message.content, "builder_lessons"),
                        tags + [t for t in failure_tags if t not in tags]))
    out: list[Lesson] = []
    for audience, lessons, lesson_tags in batches:
        for text in lessons:
            payload = {"lesson": text, "template": run.template, "goal": goal,
                       "status": run.status, "tags": lesson_tags}
            if audience != "ceo":
                payload["audience"] = audience
            evt = store.events.emit(run_id, EventType.HANDBOOK_ENTRY, hr.id, payload=payload)
            out.append(Lesson(run_id=run_id, lesson=text, template=run.template, goal=goal,
                              status=run.status, tags=lesson_tags, audience=audience,
                              ts=evt.ts.isoformat()))
    return out


def all_lessons(services: Services) -> list[Lesson]:
    """Every handbook.entry across runs, newest first."""
    from aicorp.models.events import EventType

    out: list[Lesson] = []
    for e in services.store.events.query(None, types=[EventType.HANDBOOK_ENTRY]):
        p = e.payload or {}
        text = str(p.get("lesson") or "").strip()
        if not text:
            continue
        tags = p.get("tags") if isinstance(p.get("tags"), list) else []
        out.append(Lesson(run_id=e.run_id, lesson=text, template=str(p.get("template") or ""),
                          goal=str(p.get("goal") or ""), status=str(p.get("status") or ""),
                          tags=[str(t) for t in tags], ts=e.ts.isoformat(),
                          audience=str(p.get("audience") or "ceo")))
    out.reverse()  # query is in seq order
    return out


def lessons_for(services: Services, goal: str, template: str, *, limit: int = 5,
                audience: str = "ceo"
                ) -> list[str]:
    """The most relevant recent lessons for a new run: same template first, then keyword
    overlap with the goal (lesson text, tags and the earlier goal), then newest. Lessons
    from other templates are used only when they share a keyword with the goal. No LLM.
    `audience` picks the CEO's planning lessons or the software factory builders' ones."""
    if limit <= 0:
        return []
    want = set(keywords(goal, 50))
    scored: list[tuple[int, int, int, str]] = []
    recent = [lsn for lsn in all_lessons(services) if lsn.audience == audience][:_RECENT]
    for age, lesson in enumerate(recent):
        have = set(lesson.tags) | set(keywords(lesson.lesson, 50)) | set(keywords(lesson.goal, 50))
        overlap = len(want & have)
        same = int(bool(template) and lesson.template == template)
        if not same and overlap == 0:
            continue
        scored.append((same, overlap, -age, lesson.lesson))
    scored.sort(reverse=True)
    out: list[str] = []
    for *_, text in scored:
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def cmd_handbook(args: Any, settings: Any) -> int:
    """`aicorp handbook [--json]`: print the lessons, newest first."""
    from aicorp.cli import _offline_services

    lessons = all_lessons(_offline_services(settings))
    if getattr(args, "json", False):
        print(json.dumps([lesson.model_dump() for lesson in lessons], indent=1))
        return 0
    if not lessons:
        print("The handbook is empty: lessons are written by HR when a run ends.")
        return 0
    for lesson in lessons:
        print(f"{lesson.ts[:19]}  [{lesson.template or '-'}] {lesson.status or '-'}  "
              f"(run {lesson.run_id})")
        print(f"  - {lesson.lesson}")
    return 0
