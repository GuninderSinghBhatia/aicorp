"""Scripted company for the V2 demo goal "Build a URL shortener API with tests".

`build_v2_demo_llm()` returns a FakeLLM that plays a whole V2 company (Part D V2 demo):

1. The CEO proposes planner, builder (can_hire, max_children 2) and fixer, then briefs
   the planner.
2. The planner writes SPEC.md and sends the builder a task memo referencing it.
3. The builder hits a missing detail and sends the planner a `spec_gap` memo
   ("what happens on duplicate URLs?", requires_response=True).
4. The planner updates SPEC.md and answers with kind `answer` IN THE SAME THREAD.
5. The builder hires an intern ("intern1", role intern, a subset of its tools, a small
   budget carved from its own) whose first task is to write the tests.
6. The intern writes test_shortener.py and reports to the builder in the hire's thread.
7. The builder reads the tests, writes shortener.py, runs the tests and asks the planner
   for a `review` of the code against SPEC.md; the planner replies in the same thread.
8. The builder tries to hire a second intern ("intern2") to write README.md.
   - Spend below 80% of the cap: intern2 is hired, writes README.md and reports; then
     the builder reports to the CEO.
   - HR froze hiring (spend passed 80% of the cap): the hire is denied with
     `hiring_freeze` and the builder reports to the CEO without a README.
9. The CEO declares done; the independent tester really runs the tests and passes.

If the first hire is refused (for example HR already froze hiring) the builder writes
the tests itself and carries on, so the run can still finish.

One run, every V2 demo beat (spec gap -> answer -> intern1 hired -> spend passes 80% ->
HR freeze.on -> intern2 denied with hiring_freeze -> tester passes): run it with a
company cap of FREEZE_DEMO_BUDGET_USD ($0.50):

    aicorp run "Build a URL shortener API with tests" --fake --demo shortener --yes --budget 0.5

Why one expensive call: every scripted call bills $0.002 (FakeLLM's fixed usage), while
each agent may only start a call when its budget still covers the worst-case reservation
(about $0.01: max_tokens_per_call output tokens). Agent budgets are shares of the cap
(CEO 15%, tester 10%, HR 5%, team 60%, 10% held back), so ordinary calls can never push
company spend to 80% of the cap: whatever the cap, agents run dry first. Spend passes
80% only when a call costs more than its reservation, as a real call can when its input
is far larger than estimated. So the planner's code review "reads the whole workspace":
the last call of its review turn bills REVIEW_USAGE (380k input tokens, $0.38 at fake
prices) via V2DemoLLM. With a $0.50 cap that lifts spend from about $0.06 to about $0.44
(>= $0.40) after intern1 was hired and before the builder's second hire; the remaining
calls (about $0.015 plus one reservation) still fit under the cap. With the default cap
($2.00, or about $0.55 and more) the review leaves spend below 80%: intern2 is hired.

Agents are rule-based responders, not fixed queues: each turn they read their inbox
(the human message built by roles/prompts.py) and pick steps from what arrived, so extra
memos (HR retirement summaries, nudges) or a different superstep order do not derail the
script. Thread ids are parsed from the inbox ("memo: <id> | thread: <thread>").

Tool argument names follow the FROZEN list in aicorp.tools.base. The embedded code and
tests are real and pass under the approved test command.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from aicorp.demo.meeting_voices import add_meeting_voices
from aicorp.models.budget import Usage
from aicorp.models.org import AgentSpec
from aicorp.runtime.fake_llm import FakeLLM, ScriptItem, text, tool_call
from aicorp.runtime.llm import LLMResponse

V2_DEMO_GOAL = "Build a URL shortener API with tests"

TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"

INTERN_NAME = "intern1"
INTERN_BUDGET_USD = 0.03
INTERN2_NAME = "intern2"
INTERN2_BUDGET_USD = 0.02
FREEZE_DEMO_BUDGET_USD = 0.5  # --budget for the one-run gap + hire + freeze demo
# The planner's whole-workspace review: $0.38 at FAKE_MODEL prices ($1 per 1M input).
REVIEW_USAGE = Usage(tokens_in=380_000, tokens_out=0)
REVIEW_SUBJECT = "Review shortener.py against SPEC.md"
INTERN_TOOLS = ["send_memo", "read_file", "write_file", "list_files"]
SPEC_GAP_SUBJECT = "Spec gap: duplicate URLs"
SPEC_GAP_BODY = (
    "SPEC.md does not say what happens on duplicate URLs: when the same URL is shortened "
    "twice, do we return the existing code or create a new one? Are hits shared?"
)
ANSWER_BODY = (
    "Return the existing code: one URL maps to exactly one code, shortening it again "
    "creates no new entry and the hit counter is shared. SPEC.md now says so."
)
DONE_SUBJECT = "URL shortener built, tests pass"

SPEC = (
    "A pure-Python URL shortener API in shortener.py (standard library only, in memory, "
    "no network). URLShortener().shorten(url) validates the URL (http or https with a "
    "host, else InvalidURL, a ValueError) and returns a 6-character base62 code; "
    "resolve(code) returns the original URL, counts a hit, and raises UnknownCode (a "
    "KeyError) for unknown codes; stats(code) returns {'url', 'hits'}; short_url(code) "
    "joins the base URL and the code. Tests live in test_shortener.py and run with pytest."
)

ACCEPTANCE_CRITERIA = [
    "shorten() returns a 6-character base62 code and resolve() returns the original URL.",
    "Invalid URLs (not http/https, or no host) raise InvalidURL.",
    "Unknown codes raise UnknownCode.",
    "resolve() counts hits and stats() reports them.",
    "test_shortener.py covers the API and the test command exits 0.",
]

SPEC_MD = """# SPEC: URL shortener API

## Goal
An in-memory URL shortener API in pure Python (standard library only, no network).

## Files
- `shortener.py`: the API.
- `test_shortener.py`: pytest tests.

## API
| Call | Behaviour |
|---|---|
| `URLShortener(base_url="https://sho.rt/")` | New, empty shortener. |
| `shorten(url) -> str` | Validate, store, return a 6-character base62 code (`000001`, `000002`, ...). |
| `resolve(code) -> str` | Original URL; counts one hit. Unknown code: `UnknownCode` (a `KeyError`). |
| `stats(code) -> dict` | `{"url": ..., "hits": ...}`. Unknown code: `UnknownCode`. |
| `short_url(code) -> str` | `base_url + code`. |
| `len(shortener)` | Number of stored URLs. |

## Validation
Only `http` and `https` URLs with a host are accepted; anything else raises `InvalidURL`
(a `ValueError`). Surrounding whitespace is stripped.
"""

DUPLICATES_SECTION = """
## Duplicate URLs (answer to builder's spec gap)
Shortening a URL that is already stored returns the EXISTING code. No new entry is
created and the hit counter is shared.
"""

SHORTENER_PY = r'''"""URL shortener API: pure Python, in memory, standard library only."""

from __future__ import annotations

import string
from urllib.parse import urlsplit

ALPHABET = string.digits + string.ascii_letters  # base62
CODE_LENGTH = 6


class InvalidURL(ValueError):
    """The URL is not an http(s) URL with a host."""


class UnknownCode(KeyError):
    """No URL is stored under this code."""


def encode(number: int) -> str:
    """Base62 encoding of a non-negative integer, left-padded to CODE_LENGTH."""
    if number < 0:
        raise ValueError("number must be >= 0")
    digits = []
    while True:
        number, rest = divmod(number, len(ALPHABET))
        digits.append(ALPHABET[rest])
        if number == 0:
            break
    return "".join(reversed(digits)).rjust(CODE_LENGTH, ALPHABET[0])


def validate(url: str) -> str:
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise InvalidURL(f"not an http(s) URL: {url!r}")
    return url


class URLShortener:
    def __init__(self, base_url: str = "https://sho.rt/") -> None:
        self.base_url = base_url
        self._urls: dict[str, str] = {}  # code -> url
        self._codes: dict[str, str] = {}  # url -> code
        self._hits: dict[str, int] = {}  # code -> hits

    def __len__(self) -> int:
        return len(self._urls)

    def shorten(self, url: str) -> str:
        """Return the code for url. A URL that is already stored keeps its code."""
        url = validate(url)
        if url in self._codes:
            return self._codes[url]
        code = encode(len(self._urls) + 1)
        self._urls[code] = url
        self._codes[url] = code
        self._hits[code] = 0
        return code

    def resolve(self, code: str) -> str:
        if code not in self._urls:
            raise UnknownCode(code)
        self._hits[code] += 1
        return self._urls[code]

    def stats(self, code: str) -> dict:
        if code not in self._urls:
            raise UnknownCode(code)
        return {"url": self._urls[code], "hits": self._hits[code]}

    def short_url(self, code: str) -> str:
        return self.base_url + code
'''

TEST_SHORTENER_PY = r'''"""Tests for shortener.py (written by the intern)."""

from __future__ import annotations

import pytest

from shortener import ALPHABET, CODE_LENGTH, InvalidURL, UnknownCode, URLShortener, encode


def test_shorten_returns_base62_code():
    code = URLShortener().shorten("https://example.com/a")
    assert len(code) == CODE_LENGTH
    assert set(code) <= set(ALPHABET)


def test_round_trip():
    s = URLShortener()
    code = s.shorten("https://example.com/page?q=1")
    assert s.resolve(code) == "https://example.com/page?q=1"


def test_duplicate_url_returns_same_code():
    s = URLShortener()
    first = s.shorten("https://example.com/")
    assert s.shorten("https://example.com/") == first
    assert s.shorten("  https://example.com/  ") == first
    assert len(s) == 1


def test_distinct_urls_get_distinct_codes():
    s = URLShortener()
    assert s.shorten("http://a.example") != s.shorten("http://b.example")
    assert len(s) == 2


@pytest.mark.parametrize("bad", ["", "not a url", "ftp://example.com/x", "https://", "example.com"])
def test_invalid_urls_rejected(bad):
    with pytest.raises(InvalidURL):
        URLShortener().shorten(bad)
    assert issubclass(InvalidURL, ValueError)


def test_unknown_code_raises():
    s = URLShortener()
    with pytest.raises(UnknownCode):
        s.resolve("zzzzzz")
    with pytest.raises(KeyError):
        s.stats("zzzzzz")


def test_hits_are_counted_and_shared_for_duplicates():
    s = URLShortener()
    code = s.shorten("https://example.com/")
    s.resolve(code)
    s.resolve(s.shorten("https://example.com/"))
    assert s.stats(code) == {"url": "https://example.com/", "hits": 2}


def test_short_url_and_encoding():
    s = URLShortener(base_url="https://sho.rt/")
    code = s.shorten("https://example.com/")
    assert s.short_url(code) == "https://sho.rt/" + code
    assert encode(0) == "000000" and encode(61) == "00000Z" and encode(62) == "000010"
'''

# The independent tester's acceptance suite (tester@prepare), written from the frozen spec.
# Two files, so the visible and the hidden subset each get one.
ACCEPTANCE_TESTS = {
    "test_shortener_codes.py": r"""import shortener


def test_round_trip():
    s = shortener.URLShortener()
    code = s.shorten("https://example.com/x")
    assert s.resolve(code) == "https://example.com/x"


def test_duplicate_url_same_code():
    s = shortener.URLShortener()
    assert s.shorten("https://example.com/") == s.shorten("https://example.com/")
""",
    "test_shortener_errors.py": r"""import pytest

import shortener


def test_invalid_url_rejected():
    with pytest.raises(shortener.InvalidURL):
        shortener.URLShortener().shorten("not a url")


def test_unknown_code_rejected():
    with pytest.raises(shortener.UnknownCode):
        shortener.URLShortener().resolve("zzzzzz")
""",
}

ROLE_PROMPTS = {
    "planner": "You are the planner and the author of SPEC.md. Turn the CEO's brief into "
    "SPEC.md, hand the builder a task memo, and answer spec_gap memos in their thread.",
    "builder": "You are the builder. Implement SPEC.md with tests, run them, and report "
    "status to the CEO. Ask the planner about spec gaps; hire an intern for separable work.",
    "fixer": "You are the fixer. When tests fail, find the bug, fix it and re-run the tests.",
}

ROLE_TOOLS_PROPOSED = {
    "planner": ["send_memo", "read_file", "write_file", "list_files"],
    "builder": ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests",
                "hire"],
    "fixer": ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests"],
}


def proposal_args() -> dict[str, Any]:
    """Arguments of the CEO's propose_org call (OrgProposal fields)."""
    budgets = {"planner": 0.10, "builder": 0.20, "fixer": 0.10}
    return {
        "roles": [
            {
                "name": role,
                "role": role,
                "team": "engineering",
                "system_prompt": ROLE_PROMPTS[role],
                "tools": list(ROLE_TOOLS_PROPOSED[role]),
                "budget_usd": budgets[role],
                "can_hire": role == "builder",
                "max_children": 2 if role == "builder" else 0,
            }
            for role in ("planner", "builder", "fixer")
        ],
        "spec": SPEC,
        "acceptance_criteria": list(ACCEPTANCE_CRITERIA),
        "test_command": TEST_COMMAND,
    }


def hire_args() -> dict[str, Any]:
    """The builder's hire call (HireRequest fields)."""
    return {
        "name": INTERN_NAME,
        "role": "intern",
        "team": "engineering",
        "system_prompt": "You are an intern on the engineering team. Do exactly the task in "
        "your first memo, then report to whoever hired you with a status memo.",
        "tools": list(INTERN_TOOLS),
        "budget_usd": INTERN_BUDGET_USD,
        "can_hire": False,
        "max_children": 0,
        "model": "",
        "task_subject": "Write tests for the URL shortener",
        "task_body": "Write test_shortener.py (pytest) for shortener.py as SPEC.md describes: "
        "round trip, duplicate URLs return the same code, invalid URLs raise InvalidURL, "
        "unknown codes raise UnknownCode, hits are counted. Send me a status memo when done.",
    }


def hire2_args() -> dict[str, Any]:
    """The builder's second hire (denied once HR has frozen hiring)."""
    return {
        "name": INTERN2_NAME,
        "role": "intern",
        "team": "engineering",
        "system_prompt": "You are an intern on the engineering team. Do exactly the task in "
        "your first memo, then report to whoever hired you with a status memo.",
        "tools": list(INTERN_TOOLS),
        "budget_usd": INTERN2_BUDGET_USD,
        "can_hire": False,
        "max_children": 0,
        "model": "",
        "task_subject": "Write README.md for the URL shortener",
        "task_body": "Write README.md: what shortener.py does, a usage example and how to "
        "run the tests. Send me a status memo when done.",
    }


README_MD = """# URL shortener

In-memory URL shortener API (`shortener.py`, standard library only).

```python
from shortener import URLShortener
s = URLShortener()
code = s.shorten("https://example.com/")
s.resolve(code)  # "https://example.com/"
```

Run the tests: `python -m pytest -q`
"""


# ---- inbox parsing (format produced by roles/prompts.py) -------------------------------

_HEADER_RE = re.compile(r"^- from (\S+) \[(\w+)\] (.*)$")
_META_RE = re.compile(r"^\s+memo: (\S+) \| thread: (\S+)")


@dataclass
class InboxMemo:
    sender: str
    kind: str
    subject: str
    memo_id: str = ""
    thread_id: str = ""
    lines: list[str] = field(default_factory=list)


def parse_inbox(messages: Sequence[BaseMessage]) -> list[InboxMemo]:
    """Memos in the turn's human message (the last HumanMessage)."""
    human = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
    if human is None:
        return []
    content = str(human.content)
    section = content.split("\n\nWorkspace files:", 1)[0]
    memos: list[InboxMemo] = []
    for line in section.splitlines():
        if m := _HEADER_RE.match(line):
            memos.append(InboxMemo(sender=m.group(1), kind=m.group(2), subject=m.group(3)))
        elif memos:
            if meta := _META_RE.match(line):
                memos[-1].memo_id, memos[-1].thread_id = meta.group(1), meta.group(2)
            else:
                memos[-1].lines.append(line)
    return memos


def _find(inbox: list[InboxMemo], sender: str, kind: str) -> InboxMemo | None:
    return next((m for m in inbox if m.sender == sender and m.kind == kind), None)


def _last_tool_failed(messages: Sequence[BaseMessage]) -> bool:
    last = messages[-1] if messages else None
    return isinstance(last, ToolMessage) and (
        last.status == "error" or str(last.content).startswith(("denied:", "error:"))
    )


# ---- rule-based agents ------------------------------------------------------------------

Step = AIMessage | Callable[[Sequence[BaseMessage]], list[AIMessage]]
Planner = Callable[[list[InboxMemo]], list[Step]]


class Responder:
    """One agent's brain. At the start of a turn (last message is the inbox) it plans the
    turn's steps from the inbox; each later call returns the next step. A step is an
    AIMessage, or a callable that sees the turn so far and returns the next messages to
    queue (used to react to a tool result). Out of steps -> a short text ends the turn."""

    def __init__(self, plan: Planner) -> None:
        self.plan = plan
        self.queue: list[Step] = []

    def __call__(self, agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        if messages and isinstance(messages[-1], HumanMessage):
            self.queue = list(self.plan(parse_inbox(messages)))
        while self.queue:
            step = self.queue.pop(0)
            if isinstance(step, AIMessage):
                return step.model_copy(deep=True)
            self.queue[:0] = step(messages)
        return text("Nothing more to do this turn.")


def _ceo_plan(inbox: list[InboxMemo]) -> list[Step]:
    steps: list[Step] = []
    if _find(inbox, "owner", "task"):
        steps.append(tool_call("send_memo", {
            "to": "planner",
            "kind": "task",
            "subject": "Write SPEC.md for the URL shortener",
            "body": "Owner approved the plan. Write SPEC.md from the approved spec and "
                    "acceptance criteria, then send the builder a task memo to implement it.",
        }))
    done = next((m for m in inbox if m.sender == "builder" and m.kind == "status"
                 and m.subject == DONE_SUBJECT), None)
    if done:
        steps.append(tool_call("declare_done", {
            "summary": "shortener.py implements the URL shortener API (duplicates keep their "
                       "code); test_shortener.py passes.",
        }))
    return steps


def _planner_plan(inbox: list[InboxMemo]) -> list[Step]:
    steps: list[Step] = []
    if _find(inbox, "ceo", "task"):
        steps += [
            tool_call("write_file", {"path": "SPEC.md", "content": SPEC_MD}),
            tool_call("send_memo", {
                "to": "builder",
                "kind": "task",
                "subject": "Implement shortener.py per SPEC.md",
                "body": "Implement shortener.py with pytest tests in test_shortener.py exactly "
                        "as SPEC.md describes, run the tests, then send the CEO a status memo.",
                "artifact_refs": ["SPEC.md"],
            }),
        ]
    review = _find(inbox, "builder", "review")
    if review:
        steps += [
            tool_call("read_file", {"path": "shortener.py"}),
            tool_call("send_memo", {
                "to": "builder",
                "kind": "review",
                "subject": "Re: " + review.subject,
                "body": "Reviewed: shortener.py matches SPEC.md, duplicates keep their code.",
                "artifact_refs": ["shortener.py"],
                "thread_id": review.thread_id,
            }),
        ]
    gap = _find(inbox, "builder", "spec_gap")
    if gap:
        steps += [
            tool_call("write_file", {"path": "SPEC.md", "content": SPEC_MD + DUPLICATES_SECTION}),
            tool_call("send_memo", {
                "to": "builder",
                "kind": "answer",
                "subject": "Re: " + gap.subject,
                "body": ANSWER_BODY,
                "artifact_refs": ["SPEC.md"],
                "thread_id": gap.thread_id,
            }),
        ]
    return steps


def _report_done(*, readme: bool) -> list[Step]:
    refs = ["shortener.py", "test_shortener.py"] + (["README.md"] if readme else [])
    note = "" if readme else " No README: the second hire was refused."
    return [tool_call("send_memo", {
        "to": "ceo",
        "kind": "status",
        "subject": DONE_SUBJECT,
        "body": "shortener.py implements SPEC.md (duplicate URLs keep their code) and "
                "test_shortener.py covers it. The test command exits 0." + note,
        "artifact_refs": refs,
    })]


def _write_code_and_report(*, tests_too: bool) -> list[Step]:
    """Fallback when the first hire is refused: tests, code, run, report."""
    steps: list[Step] = []
    if tests_too:
        steps.append(tool_call("write_file", {"path": "test_shortener.py",
                                              "content": TEST_SHORTENER_PY}))
    steps += [
        tool_call("write_file", {"path": "shortener.py", "content": SHORTENER_PY}),
        tool_call("run_tests", {"target": ""}),
    ]
    return steps + _report_done(readme=False)


def _builder_plan(inbox: list[InboxMemo]) -> list[Step]:
    steps: list[Step] = []
    task = _find(inbox, "planner", "task")
    if task:
        steps += [
            tool_call("read_file", {"path": "SPEC.md"}),
            tool_call("send_memo", {
                "to": "planner",
                "kind": "spec_gap",
                "subject": SPEC_GAP_SUBJECT,
                "body": SPEC_GAP_BODY,
                "artifact_refs": ["SPEC.md"],
                "requires_response": True,
                "thread_id": task.thread_id,
            }),
        ]
    if _find(inbox, "planner", "answer"):

        def after_hire(messages: Sequence[BaseMessage]) -> list[AIMessage]:
            # Hire refused (freeze, limits): write the tests myself and carry on.
            return _write_code_and_report(tests_too=True) if _last_tool_failed(messages) else []  # type: ignore[return-value]

        steps += [tool_call("hire", hire_args()), after_hire]
    if _find(inbox, INTERN_NAME, "status"):
        steps += [
            tool_call("read_file", {"path": "test_shortener.py"}),
            tool_call("write_file", {"path": "shortener.py", "content": SHORTENER_PY}),
            tool_call("run_tests", {"target": ""}),
            tool_call("send_memo", {
                "to": "planner",
                "kind": "review",
                "subject": REVIEW_SUBJECT,
                "body": "shortener.py is written and test_shortener.py passes. Please check "
                        "it against SPEC.md, including the duplicate-URL rule.",
                "artifact_refs": ["shortener.py", "SPEC.md"],
            }),
        ]
    if _find(inbox, "planner", "review"):

        def after_hire2(messages: Sequence[BaseMessage]) -> list[AIMessage]:
            # Refused (HR hiring freeze): skip the README and report now. Hired: wait
            # for intern2's status memo.
            return _report_done(readme=False) if _last_tool_failed(messages) else []  # type: ignore[return-value]

        steps += [tool_call("hire", hire2_args()), after_hire2]
    if _find(inbox, INTERN2_NAME, "status"):
        steps += _report_done(readme=True)
    return steps


def _intern_plan(inbox: list[InboxMemo]) -> list[Step]:
    task = _find(inbox, "builder", "task")
    if not task:
        return []
    return [
        tool_call("read_file", {"path": "SPEC.md"}),
        tool_call("write_file", {"path": "test_shortener.py", "content": TEST_SHORTENER_PY}),
        tool_call("send_memo", {
            "to": "builder",
            "kind": "status",
            "subject": "Tests written: test_shortener.py",
            "body": "test_shortener.py covers round trip, duplicate URLs, invalid URLs, "
                    "unknown codes, hit counting and short_url.",
            "artifact_refs": ["test_shortener.py"],
            "thread_id": task.thread_id,
        }),
    ]


def _intern2_plan(inbox: list[InboxMemo]) -> list[Step]:
    task = _find(inbox, "builder", "task")
    if not task:
        return []
    return [
        tool_call("write_file", {"path": "README.md", "content": README_MD}),
        tool_call("send_memo", {
            "to": "builder",
            "kind": "status",
            "subject": "README.md written",
            "body": "README.md describes the API, a usage example and how to run the tests.",
            "artifact_refs": ["README.md"],
            "thread_id": task.thread_id,
        }),
    ]


def _sent_review(messages: Sequence[BaseMessage]) -> bool:
    """The turn so far contains a send_memo of kind review and its tool result."""
    return bool(messages) and isinstance(messages[-1], ToolMessage) and any(
        isinstance(m, AIMessage) and any(
            tc["name"] == "send_memo" and tc["args"].get("kind") == "review"
            for tc in m.tool_calls)
        for m in messages)


class V2DemoLLM(FakeLLM):
    """FakeLLM whose planner bills `review_usage` once: on the last call of the turn in
    which it sent its code review (the call right after the review memo went out), so the
    planner has nothing left to do when it runs over its own budget. See the module
    docstring for why the one-run freeze demo needs one call above its reservation."""

    def __init__(self, scripts: dict[str, list[ScriptItem]], *,
                 review_usage: Usage | None) -> None:
        super().__init__(scripts)
        self.review_usage = review_usage
        self.used_review_usage = False

    def call(self, agent: AgentSpec, messages: Sequence[BaseMessage],
             tools: Sequence[dict[str, Any]]) -> LLMResponse:
        resp = super().call(agent, messages, tools)
        if (self.review_usage is not None and not self.used_review_usage
                and agent.name == "planner" and _sent_review(messages)):
            self.used_review_usage = True
            return resp.model_copy(update={"usage": self.review_usage})
        return resp


def build_v2_demo_llm(*, skip_planning: bool = False, turns: int = 60,
                      review_usage: Usage | None = REVIEW_USAGE) -> V2DemoLLM:
    """FakeLLM scripting the V2 demo company, keyed by agent NAME.

    skip_planning=True drops the CEO's propose_org item (approve in a fresh process).
    `turns` bounds how many LLM calls each responder answers (generous).
    `review_usage` is billed once for the planner's code review (None: every call bills
    the fixed FakeLLM usage)."""
    ceo: list[ScriptItem] = []
    if not skip_planning:
        ceo.append(tool_call("propose_org", proposal_args()))
    brains = {
        "ceo": Responder(_ceo_plan),
        "planner": Responder(_planner_plan),
        "builder": Responder(_builder_plan),
        INTERN_NAME: Responder(_intern_plan),
        INTERN2_NAME: Responder(_intern2_plan),
    }
    scripts: dict[str, list[ScriptItem]] = {
        name: ([*ceo] if name == "ceo" else []) + [brain] * turns
        for name, brain in brains.items()
    }
    scripts["tester"] = [tool_call("submit_review", {"passed": True, "failures": []})]
    scripts["tester@prepare"] = [tool_call("write_acceptance_tests",
                                           {"files": dict(ACCEPTANCE_TESTS)})]
    llm = V2DemoLLM(scripts, review_usage=review_usage)
    return add_meeting_voices(llm, list(brains))  # type: ignore[return-value]
