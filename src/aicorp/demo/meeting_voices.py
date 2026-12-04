"""Scripted meeting speech for the fake demo companies (V3).

Meeting speech uses side identities ("<name>@meeting"), so it never consumes an agent's
main script. Without these lines every speaker would say the FakeLLM default, "Nothing
more to do.". Each speaker picks a line for its role and the meeting's milestone; the CEO
also closes the meeting with a decision that repeats the owner's words when they spoke.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage

from aicorp.models.org import AgentSpec
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call

_MILESTONES = ("kickoff", "first working build", "before delivery")

# role -> (kickoff, first build, before delivery)
_LINES: dict[str, tuple[str, str, str]] = {
    "ceo": (("The plan is approved; the planner owns the spec and the team builds from it. "
            "Raise spec gaps early instead of guessing."),
            ("We have a working build. Finish the remaining acceptance criteria and cut "
            "anything not in the spec."),
            "Everything in the spec is in. Hand it to the independent tester as is."),
    "planner": (("I will keep the spec short and list each acceptance criterion as a test "
                "the builder can run."),
                "The spec still holds; I will answer any spec_gap memo within one turn.",
                "No open spec gaps on my side."),
    "builder": (("I will build the smallest version that passes the acceptance criteria, "
                "with tests next to the code."),
                "The first build passes our own tests; error handling is next.",
                "Our tests pass locally; ready for the tester."),
    "fixer": ("I will stand by for failing tests and fix them without widening scope.",
              "Nothing failing yet; I will review the builder's error handling.",
              "No open failures."),
    "script_writer": (("I will write three scripts, each built around one analytics idea "
                      "with a hook in the first three seconds."),
                      "Drafts are in; I am tightening each to under a minute.",
                      "All three scripts are final."),
    "video_editor": (("I will turn each script into a shot list with on-screen text and "
                     "pacing cues."),
                     "Edit notes follow the scripts; sound cues are next.",
                     "Edit notes match the final scripts."),
    "social_manager": (("I will plan posting slots when football fans are most active, with "
                       "captions and hashtags per platform."),
                       "Draft schedule is in; times include the time zone.",
                       "Schedule is final for all three videos."),
}
_DEFAULT = ("I will do my part of the plan and flag blockers early.",
            "My part is on track.",
            "Nothing open on my side.")
_NOTES = ("Follow the approved plan; spec first, then build and test",
          "Finish the remaining acceptance criteria",
          "Hand the work to the independent tester as is")
_CUT = ("Anything not in the spec", "Extras beyond the spec", "")
_RISK = ("Spec gaps found late", "Error handling", "")
_WHO = {"planner": "spec", "builder": "code and tests", "fixer": "failing tests",
        "script_writer": "scripts", "video_editor": "edit notes",
        "social_manager": "posting schedule"}
_OWNER_RE = re.compile(r"OWNER \(the client\): (.+)")


def _milestone(system: str) -> int:
    agenda = system.lower()
    if "first working build" in agenda:
        return 1
    if "before delivery" in agenda:
        return 2
    return 0


def _speaker(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    system = str(messages[0].content) if messages else ""
    transcript = str(messages[-1].content) if messages else ""
    owner = [m.strip() for m in _OWNER_RE.findall(transcript)]
    stage = _milestone(system)
    role = agent.role.removesuffix("@meeting")
    if "closing a short strategy meeting" in system:  # the CEO's notes
        names = [ln.split(": ", 1)[0].split("] ", 1)[-1]
                 for ln in transcript.splitlines() if "] " in ln and ": " in ln]
        return tool_call("write_meeting_notes", {
            "decided": [_NOTES[stage]] + ([f"Owner: {owner[-1]}"] if owner else []),
            "who": [f"{n}: {_WHO.get(n, 'own part of the plan')}"
                    for n in dict.fromkeys(names) if n != "ceo"][:4],
            "cut": [_CUT[stage]] if _CUT[stage] else [],
            "risks": [_RISK[stage]] if _RISK[stage] else [],
        })
    line = _LINES.get(role, _DEFAULT)[stage]
    if owner and role != "ceo":
        line += f" Noted the owner's point: {owner[-1]}"
    return text(line)


def add_meeting_voices(llm: FakeLLM, names: Sequence[str], *, calls: int = 40) -> FakeLLM:
    """Script "<name>@meeting" for each seat name (enough items for every meeting)."""
    for name in names:
        llm.add(f"{name}@meeting", *([_speaker] * calls))
    return llm
