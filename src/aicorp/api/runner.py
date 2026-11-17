"""ThreadRunController: the default RunController (api/contracts.py). Stream S1 implements.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aicorp.config import Settings


class ThreadRunController:
    def __init__(self, settings: "Settings", *, fake: bool = False,
                 demo: str | None = None) -> None:
        raise NotImplementedError
