"""Shared exceptions. FROZEN CONTRACT (Phase 0)."""

from __future__ import annotations


class AicorpError(Exception):
    """Base class for all aicorp errors."""


class GovernanceError(AicorpError):
    """Raised by the governance gate. Carries a machine-readable reason."""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


class Halted(GovernanceError):
    """The whole run must stop: kill switch engaged, or company spend reached the cap.

    Runtime catches this, stops dispatching, and routes to `finish` with phase "halted".
    reason is one of: "killswitch", "company_budget_exceeded".
    """


class TurnAborted(GovernanceError):
    """Only this agent's turn stops (agent retired, or agent budget exhausted).

    reason is one of: "agent_retired", "agent_budget_exceeded".
    """


class ToolDenied(AicorpError):
    """A tool call was refused (not in the allowlist, bad path, bad args). The agent sees
    the message as the tool result; the run continues."""


class HireDenied(ToolDenied):
    """A hire was refused by a denial rule (Part C 2.7). The registry turns it into a
    tool.denied event. reason is machine-readable, e.g. "max_agents", "hiring_freeze"."""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


class NotFound(AicorpError):
    """A row (agent, memo, run, artifact) does not exist."""
