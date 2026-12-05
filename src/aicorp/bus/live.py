"""Live layer for the cloud stack (docs/cloud.md): Redis fan-out on top of the event log.

Redis is never the source of truth. It carries only:

- `aicorp:run:<run_id>` (pub/sub): "the run has events up to seq N". Streams then re-read
  the event log by seq, so a lost or duplicated message can never skip or repeat an event.
- `aicorp:kill:<run_id>` (key): a mirror of the kill switch, checked before the database.
- `aicorp:jobs` (list): wake-up tokens for workers after a job is queued.

Every Redis error is caught and logged at most once a minute; the caller then behaves as
with NullLive (polling the event log, reading the kill flag from the database, polling the
queue). After an error, Redis is left alone for a few seconds so a dead server never slows
every event append down with connection timeouts.

open_live(settings) returns RedisLive when `settings.redis_url` is set and the `redis`
package (the optional `cloud` extra) imports; NullLive otherwise.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from aicorp.config import Settings

_log = logging.getLogger(__name__)

RUN_CHANNEL = "aicorp:run:"
KILL_KEY = "aicorp:kill:"
JOBS_KEY = "aicorp:jobs"
_JOBS_CAP = 100  # wake-up tokens kept while no worker is listening
_BACKOFF_S = 5.0  # leave Redis alone this long after an error
_LOG_EVERY_S = 60.0


def kill_key(run_id: str) -> str:
    return KILL_KEY + run_id


class Live(Protocol):
    def publish(self, run_id: str, seq: int) -> None: ...
    def latest(self, run_id: str) -> int: ...
    def wait(self, run_id: str, after_seq: int, timeout_s: float) -> bool: ...
    async def wait_async(self, run_id: str, after_seq: int, timeout_s: float) -> bool: ...
    def set_flag(self, key: str, value: str) -> None: ...
    def get_flag(self, key: str) -> str | None: ...
    def notify_job(self) -> None: ...
    def wait_job(self, timeout_s: float) -> bool: ...
    def close(self) -> None: ...


class NullLive:
    """No Redis: waits are plain sleeps, flags and wake-ups are no-ops."""

    active = False

    def publish(self, run_id: str, seq: int) -> None:
        return None

    def latest(self, run_id: str) -> int:
        return 0

    def wait(self, run_id: str, after_seq: int, timeout_s: float) -> bool:
        time.sleep(max(timeout_s, 0.0))
        return False

    async def wait_async(self, run_id: str, after_seq: int, timeout_s: float) -> bool:
        await asyncio.sleep(max(timeout_s, 0.0))
        return False

    def set_flag(self, key: str, value: str) -> None:
        return None

    def get_flag(self, key: str) -> str | None:
        return None

    def notify_job(self) -> None:
        return None

    def wait_job(self, timeout_s: float) -> bool:
        time.sleep(max(timeout_s, 0.0))
        return False

    def close(self) -> None:
        return None


def _redis_from_url(url: str) -> Any:
    import redis

    return redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1.0,
                                socket_timeout=5.0, health_check_interval=30)


class RedisLive:
    active = True

    def __init__(self, client: Any) -> None:
        self._client = client
        self._latest: dict[str, int] = {}
        self._cond = threading.Condition()
        self._listener: threading.Thread | None = None
        self._closed = threading.Event()
        self._down_until = 0.0
        self._last_log = 0.0

    # ---- errors -------------------------------------------------------------------------

    def _usable(self) -> bool:
        return time.monotonic() >= self._down_until

    def _failed(self, what: str, exc: BaseException) -> None:
        now = time.monotonic()
        self._down_until = now + _BACKOFF_S
        if now - self._last_log >= _LOG_EVERY_S or self._last_log == 0.0:
            self._last_log = now
            _log.warning("Redis unavailable (%s: %s); falling back to the event log",
                         what, type(exc).__name__)

    # ---- event fan-out ------------------------------------------------------------------

    def publish(self, run_id: str, seq: int) -> None:
        if not self._usable():
            return
        try:
            self._client.publish(RUN_CHANNEL + run_id, str(int(seq)))
        except Exception as exc:  # noqa: BLE001 - Redis is optional
            self._failed("publish", exc)

    def latest(self, run_id: str) -> int:
        """The newest seq published for the run that this process has heard of."""
        return self._latest.get(run_id, 0)

    def _seen(self, run_id: str, seq: int) -> None:
        with self._cond:
            if seq > self._latest.get(run_id, 0):
                self._latest[run_id] = seq
                self._cond.notify_all()

    def _listen(self) -> None:
        while not self._closed.is_set():
            pubsub = None
            try:
                pubsub = self._client.pubsub(ignore_subscribe_messages=True)
                pubsub.psubscribe(RUN_CHANNEL + "*")
                while not self._closed.is_set():
                    msg = pubsub.get_message(timeout=1.0)
                    if not msg or msg.get("type") != "pmessage":
                        continue
                    channel = str(msg.get("channel") or "")
                    try:
                        seq = int(msg.get("data"))
                    except (TypeError, ValueError):
                        continue
                    self._seen(channel[len(RUN_CHANNEL):], seq)
            except Exception as exc:  # noqa: BLE001 - reconnect after a pause
                self._failed("subscribe", exc)
                self._closed.wait(_BACKOFF_S)
            finally:
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except Exception:  # noqa: BLE001
                        pass

    def _ensure_listener(self) -> None:
        if self._listener is not None:
            return
        with self._cond:
            if self._listener is None:
                self._listener = threading.Thread(target=self._listen, daemon=True,
                                                  name="aicorp-live-listener")
                self._listener.start()

    def wait(self, run_id: str, after_seq: int, timeout_s: float) -> bool:
        """True as soon as a seq newer than after_seq was published for the run; False
        after timeout_s (the caller re-reads the event log either way)."""
        self._ensure_listener()
        with self._cond:
            return self._cond.wait_for(lambda: self._latest.get(run_id, 0) > after_seq,
                                       timeout=max(timeout_s, 0.0))

    async def wait_async(self, run_id: str, after_seq: int, timeout_s: float) -> bool:
        """wait() for the event loop: checks the in-memory latest seq every 50 ms, so an
        open SSE stream never holds a thread."""
        self._ensure_listener()
        deadline = time.monotonic() + max(timeout_s, 0.0)
        while True:
            if self._latest.get(run_id, 0) > after_seq:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            await asyncio.sleep(min(0.05, left))

    # ---- flags --------------------------------------------------------------------------

    def set_flag(self, key: str, value: str) -> None:
        if not self._usable():
            return
        try:
            self._client.set(key, value)
        except Exception as exc:  # noqa: BLE001
            self._failed("set", exc)

    def get_flag(self, key: str) -> str | None:
        if not self._usable():
            return None
        try:
            value = self._client.get(key)
        except Exception as exc:  # noqa: BLE001
            self._failed("get", exc)
            return None
        return None if value is None else str(value)

    # ---- worker wake-ups ----------------------------------------------------------------

    def notify_job(self) -> None:
        if not self._usable():
            return
        try:
            pipe = self._client.pipeline()
            pipe.rpush(JOBS_KEY, "1")
            pipe.ltrim(JOBS_KEY, -_JOBS_CAP, -1)
            pipe.execute()
        except Exception as exc:  # noqa: BLE001
            self._failed("notify_job", exc)

    def wait_job(self, timeout_s: float) -> bool:
        """Block up to timeout_s (capped at 4 s, under the socket timeout) for a wake-up."""
        if not self._usable():
            time.sleep(max(timeout_s, 0.0))
            return False
        try:
            got = self._client.blpop([JOBS_KEY], timeout=max(min(timeout_s, 4.0), 0.01))
        except Exception as exc:  # noqa: BLE001
            self._failed("wait_job", exc)
            time.sleep(max(min(timeout_s, _BACKOFF_S), 0.0))
            return False
        return got is not None

    def close(self) -> None:
        self._closed.set()
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass


def open_live(settings: Settings) -> NullLive | RedisLive:
    url = getattr(settings, "redis_url", None)
    if not url:
        return NullLive()
    try:
        client = _redis_from_url(url)
    except ImportError:
        _log.warning("AICORP_REDIS_URL is set but the redis package is missing "
                     "(uv sync --extra cloud); running without Redis")
        return NullLive()
    except Exception as exc:  # noqa: BLE001 - a bad URL must not stop the server
        _log.warning("cannot use AICORP_REDIS_URL (%s); running without Redis",
                     type(exc).__name__)
        return NullLive()
    return RedisLive(client)


__all__ = ["JOBS_KEY", "KILL_KEY", "Live", "NullLive", "RUN_CHANNEL", "RedisLive",
           "kill_key", "open_live"]
