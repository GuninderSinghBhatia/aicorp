"""Kill switch. S2 Governance implements governance.contracts.KillSwitch. Part C 2.8."""

from __future__ import annotations

import threading
from typing import Any

from aicorp.bus.contracts import Store
from aicorp.bus.live import kill_key


class DbKillSwitch:
    """The DB flag is the truth; the in-memory set only short-cuts the read once this
    process has seen a kill (a kill is a hard stop and is never undone). In the cloud stack
    a Redis key (bus/live.py) mirrors the flag so workers in other containers see a kill
    without a database read; without Redis the database answers."""

    def __init__(self, store: Store, *, live: Any = None) -> None:
        self.store = store
        self.live = live
        self._lock = threading.Lock()
        self._engaged: set[str] = set()

    def engage(self, run_id: str, *, actor_id: str = "owner", reason: str = "") -> None:
        # store.set_killed emits killswitch.engaged and is idempotent.
        self.store.set_killed(run_id, actor_id=actor_id, reason=reason)
        if self.live is not None:
            self.live.set_flag(kill_key(run_id), "1")
        with self._lock:
            self._engaged.add(run_id)

    def is_engaged(self, run_id: str) -> bool:
        if run_id in self._engaged:
            return True
        if self.live is not None and self.live.get_flag(kill_key(run_id)) == "1":
            with self._lock:
                self._engaged.add(run_id)
            return True
        if self.store.is_killed(run_id):  # fresh read: the kill may come from another process
            with self._lock:
                self._engaged.add(run_id)
            return True
        return False
