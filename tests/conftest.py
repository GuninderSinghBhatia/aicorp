"""Shared fixtures. FROZEN (Phase 0)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aicorp.config import FAKE_MODEL, Settings
from aicorp.models.org import Limits


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Isolated settings: everything under tmp_path, every role on the fake model,
    company cap $1.00 (one fake call costs $0.002)."""
    s = Settings(
        home=tmp_path / "home",
        limits=Limits(company_budget_usd=1.0),
        role_models={"ceo": FAKE_MODEL, "tester": FAKE_MODEL, "default": FAKE_MODEL},
        meeting_triggers=[],  # V3: tests opt in to meetings explicitly
    )
    s.ensure_dirs()
    return s
