"""Scripted content studio for the V3 demo goal (Part D V3 demo):
"Create a content studio plan: 3 short-video scripts and a posting schedule for a
football-analytics channel".

`build_content_demo_llm()` returns a FakeLLM that plays the whole company on REAL
components with `--template auto`: the CEO's side identity "ceo@select" picks the
content_studio template, the CEO proposes the three content seats plus a rubric, the
script writer writes scripts/01.md..03.md, the video editor writes edit_notes.md, the social
manager writes schedule.md, each memos the CEO, the CEO declares done once the schedule is
in, and the rubric tester scores every rubric item high via its private `submit_scores`
tool {scores: [{item: n, score: 0-5, note}], failures: [str]}.

Agents are rule-based (demo.v2_script.Responder): each turn is planned from the inbox, so
the CEO declares done only after the social manager's final status memo. Tool argument
names follow the FROZEN list in aicorp.tools.base.
"""

from __future__ import annotations

from aicorp.demo.meeting_voices import add_meeting_voices
from aicorp.demo.v2_script import InboxMemo, Responder, Step
from aicorp.runtime.fake_llm import FakeLLM, ScriptItem, tool_call

CONTENT_DEMO_GOAL = (
    "Create a content studio plan: 3 short-video scripts and a posting schedule for a "
    "football-analytics channel"
)
CONTENT_TEMPLATE = "content_studio"
SELECT_KEY = "ceo@select"  # side identity of ceo.select_template
SUBMIT_SCORES_TOOL_NAME = "submit_scores"  # the rubric tester's private tool (stream S2)
SCHEDULE_DONE_SUBJECT = "Posting schedule ready"
SEATS = ("script_writer", "video_editor", "social_manager")
SCRIPT_PATHS = ("scripts/01.md", "scripts/02.md", "scripts/03.md")
DELIVERABLES = (*SCRIPT_PATHS, "edit_notes.md", "schedule.md")

SPEC = (
    "A content plan for a football-analytics short-video channel, as markdown files in the "
    "workspace: three short-video scripts (scripts/01.md, scripts/02.md, scripts/03.md), "
    "each with a title, a hook for the first 3 seconds, spoken lines with rough timings "
    "(30-60 seconds total) and a call to action; edit_notes.md with the shot list, "
    "on-screen text, pacing and sound cues for each video; and schedule.md, a posting "
    "schedule table (platform, day, time with time zone, video, caption, hashtags) for all "
    "three videos with a note on why each slot fits the audience."
)

ACCEPTANCE_CRITERIA = [
    "scripts/01.md, scripts/02.md and scripts/03.md exist, one script each.",
    "Every script opens with a hook in its first 3 seconds and ends with a call to action.",
    "Every script is 30-60 seconds read aloud and uses one clear analytics idea.",
    "edit_notes.md has shots, on-screen text and pacing for each of the three videos.",
    "schedule.md lists platform, day, time, caption and hashtags for every video.",
]

RUBRIC = [
    "Clarity: each script makes one clear analytics point a casual fan can follow.",
    "Hook in the first 3 seconds of every script.",
    "Fits the channel's audience: football fans curious about data, no heavy jargon.",
    "Each script fits a 30-60 second short video.",
    "Edit notes are concrete and match the scripts.",
    "The posting schedule is concrete: platform, day, time, caption for every video.",
]

ROLE_PROMPTS = {
    "script_writer": "You are the script writer. Write three short-video scripts as "
    "scripts/01.md..03.md, hand them to the video editor and report to the CEO.",
    "video_editor": "You are the video editor. Turn the scripts into edit_notes.md, hand "
    "over to the social manager and report to the CEO.",
    "social_manager": "You are the social manager. Write schedule.md, a concrete posting "
    "schedule for the three videos, and report to the CEO.",
}

ROLE_TOOLS_PROPOSED = {
    "script_writer": ["send_memo", "read_file", "write_file", "list_files"],
    "video_editor": ["send_memo", "read_file", "write_file", "list_files"],
    "social_manager": ["send_memo", "read_file", "write_file", "list_files"],
}

BUDGETS = {"script_writer": 0.2, "video_editor": 0.12, "social_manager": 0.12}

SCRIPTS = {
    "scripts/01.md": """# Video 1: What is xG, in 45 seconds

**Hook (0-3s):** "This shot had a 3% chance. He scored it anyway."

| Time | Line |
|---|---|
| 0-3s | This shot had a 3% chance. He scored it anyway. |
| 3-15s | That 3% is expected goals, xG: how often a shot from that spot, that angle, that body part goes in. |
| 15-30s | Add up a team's xG and you see who made the better chances, not just who got lucky. |
| 30-40s | Over a season, teams drift back toward their xG. Finishing streaks rarely last. |
| 40-45s | **CTA:** Follow for one stat a week that changes how you watch football. |
""",
    "scripts/02.md": """# Video 2: Why pressing teams win the ball higher

**Hook (0-3s):** "Eight passes. That's all this team lets you make."

| Time | Line |
|---|---|
| 0-3s | Eight passes. That's all this team lets you make. |
| 3-18s | PPDA counts opponent passes per defensive action. Low PPDA means an intense press. |
| 18-35s | Teams with low PPDA win the ball closer to goal, so their shots come from better spots. |
| 35-50s | The cost: legs. Watch how PPDA climbs after the 70th minute. |
| 50-55s | **CTA:** Comment your team and we'll check their press next week. |
""",
    "scripts/03.md": """# Video 3: The pass that doesn't show up on the stat sheet

**Hook (0-3s):** "Zero assists. Still the most dangerous passer on the pitch."

| Time | Line |
|---|---|
| 0-3s | Zero assists. Still the most dangerous passer on the pitch. |
| 3-20s | Progressive passes move the ball at least 10 metres towards goal. They break lines. |
| 20-38s | Assists need a finish; progressive passes show who creates the chance before the chance. |
| 38-48s | Next match, watch the midfielder who keeps turning sideways play into forward play. |
| 48-52s | **CTA:** Save this and test it on your next match. |
""",
}

EDIT_NOTES_MD = """# Edit notes

## Video 1: What is xG
- Shots: freeze-frame of a long-range goal, shot map overlay, season xG vs goals line chart.
- On-screen text: "xG = chance a shot goes in", "3%" in large type during the hook.
- Pacing: hard cut on the hook, then a cut every 3-4 seconds; total 45s.
- Sound: crowd roar under the hook, light beat after.

## Video 2: Pressing and PPDA
- Shots: wide tactical cam of a press, animated arrows for pressing triggers, PPDA bar chart.
- On-screen text: "PPDA = opponent passes per defensive action", "lower = more pressing".
- Pacing: fast cuts in the first 20s, slower over the fatigue chart; total 55s.
- Sound: whistle sting on the hook, ticking clock over the late-game section.

## Video 3: Progressive passes
- Shots: midfielder clip with line-breaking pass highlighted, pitch graphic with 10m arrows.
- On-screen text: "progressive pass = 10m+ towards goal", player stat card at the end.
- Pacing: slow-motion on the key pass, then quick recap cuts; total 52s.
- Sound: low bass hit on each highlighted pass.
"""

SCHEDULE_MD = """# Posting schedule

| Video | Platform | Day | Time | Caption | Hashtags |
|---|---|---|---|---|---|
| 01 What is xG | TikTok, YouTube Shorts | Tuesday | 18:00 UK time | The 3% goal, explained | #xG #footballanalytics #football |
| 02 Pressing and PPDA | TikTok, Instagram Reels | Thursday | 19:00 UK time | Eight passes and it's gone | #pressing #tactics #footballanalytics |
| 03 Progressive passes | TikTok, YouTube Shorts | Saturday | 10:00 UK time | Zero assists, most dangerous passer | #passing #midfield #footballanalytics |

## Why these slots
- Tuesday and Thursday evenings: after work and before midweek fixtures, when fans browse football content.
- Saturday morning: matchday build-up; the progressive-pass tip is something viewers can try that afternoon.
- One video every two days keeps the channel active without repeating ideas.
"""


def proposal_args() -> dict:
    """Arguments of the CEO's propose_org call (OrgProposal fields, content domain)."""
    return {
        "roles": [
            {
                "name": seat,
                "role": seat,
                "team": "content",
                "system_prompt": ROLE_PROMPTS[seat],
                "tools": list(ROLE_TOOLS_PROPOSED[seat]),
                "budget_usd": BUDGETS[seat],
            }
            for seat in SEATS
        ],
        "spec": SPEC,
        "acceptance_criteria": list(ACCEPTANCE_CRITERIA),
        "rubric": list(RUBRIC),
    }


def _find(inbox: list[InboxMemo], sender: str, kind: str) -> InboxMemo | None:
    return next((m for m in inbox if m.sender == sender and m.kind == kind), None)


def _ceo_plan(inbox: list[InboxMemo]) -> list[Step]:
    steps: list[Step] = []
    if _find(inbox, "owner", "task"):
        steps.append(tool_call("send_memo", {
            "to": "script_writer",
            "kind": "task",
            "subject": "Write the three short-video scripts",
            "body": "Owner approved the plan. Write scripts/01.md, scripts/02.md and "
                    "scripts/03.md per the approved spec and rubric, then hand them to the "
                    "video editor.",
        }))
    if any(m.sender == "social_manager" and m.kind == "status"
           and m.subject == SCHEDULE_DONE_SUBJECT for m in inbox):
        steps.append(tool_call("declare_done", {
            "summary": "Three scripts (scripts/01.md..03.md), edit_notes.md and schedule.md "
                       "are in the workspace.",
        }))
    return steps


def _script_writer_plan(inbox: list[InboxMemo]) -> list[Step]:
    if not _find(inbox, "ceo", "task"):
        return []
    return [
        *(tool_call("write_file", {"path": path, "content": SCRIPTS[path]})
          for path in SCRIPT_PATHS),
        tool_call("send_memo", {
            "to": "video_editor",
            "kind": "task",
            "subject": "Edit notes for the three scripts",
            "body": "Scripts are in scripts/01.md..03.md. Write edit_notes.md (shots, "
                    "on-screen text, pacing, sound) for each, then hand over to the social "
                    "manager.",
            "artifact_refs": list(SCRIPT_PATHS),
        }),
        tool_call("send_memo", {
            "to": "ceo",
            "kind": "status",
            "subject": "Scripts written",
            "body": "Three scripts with 3-second hooks and calls to action are in scripts/. "
                    "The video editor has them.",
            "artifact_refs": list(SCRIPT_PATHS),
        }),
    ]


def _video_editor_plan(inbox: list[InboxMemo]) -> list[Step]:
    if not _find(inbox, "script_writer", "task"):
        return []
    return [
        tool_call("read_file", {"path": "scripts/01.md"}),
        tool_call("write_file", {"path": "edit_notes.md", "content": EDIT_NOTES_MD}),
        tool_call("send_memo", {
            "to": "social_manager",
            "kind": "task",
            "subject": "Posting schedule for the three videos",
            "body": "Scripts are in scripts/ and edit notes in edit_notes.md. Write "
                    "schedule.md with platform, day, time, caption and hashtags per video.",
            "artifact_refs": ["edit_notes.md"],
        }),
        tool_call("send_memo", {
            "to": "ceo",
            "kind": "status",
            "subject": "Edit notes written",
            "body": "edit_notes.md covers shots, on-screen text, pacing and sound for all "
                    "three videos.",
            "artifact_refs": ["edit_notes.md"],
        }),
    ]


def _social_manager_plan(inbox: list[InboxMemo]) -> list[Step]:
    if not _find(inbox, "video_editor", "task"):
        return []
    return [
        tool_call("write_file", {"path": "schedule.md", "content": SCHEDULE_MD}),
        tool_call("send_memo", {
            "to": "ceo",
            "kind": "status",
            "subject": SCHEDULE_DONE_SUBJECT,
            "body": "schedule.md posts the three videos Tuesday, Thursday and Saturday with "
                    "platform, time, caption and hashtags. All deliverables are in.",
            "artifact_refs": ["schedule.md"],
        }),
    ]


def scores_args(rubric: list[str] | None = None) -> dict:
    """Arguments of the rubric tester's submit_scores call (roles.tester.SubmitScoresArgs):
    every rubric item, by 1-based number, scored 5 of 5."""
    items = rubric or RUBRIC
    return {"scores": [{"item": i + 1, "score": 5, "note": "meets the item"}
                       for i in range(len(items))],
            "failures": []}


def build_content_demo_llm(*, skip_planning: bool = False, turns: int = 40) -> FakeLLM:
    """FakeLLM scripting the V3 content studio demo, keyed by agent NAME (and the
    "ceo@select" side identity for template selection).

    skip_planning=True drops the template choice and the CEO's propose_org item (approve
    in a fresh process after planning already happened). `turns` bounds how many LLM calls
    each responder answers (generous)."""
    ceo: list[ScriptItem] = []
    scripts: dict[str, list[ScriptItem]] = {}
    if not skip_planning:
        scripts[SELECT_KEY] = [tool_call("choose_template", {
            "name": CONTENT_TEMPLATE,
            "reason": "The goal asks for video scripts and a posting schedule: content "
                      "deliverables, not code.",
        })]
        ceo.append(tool_call("propose_org", proposal_args()))
    brains = {
        "ceo": Responder(_ceo_plan),
        "script_writer": Responder(_script_writer_plan),
        "video_editor": Responder(_video_editor_plan),
        "social_manager": Responder(_social_manager_plan),
    }
    for name, brain in brains.items():
        scripts[name] = ([*ceo] if name == "ceo" else []) + [brain] * turns
    scripts["tester"] = [tool_call(SUBMIT_SCORES_TOOL_NAME, scores_args())]
    return add_meeting_voices(FakeLLM(scripts), ["ceo", *SEATS])
