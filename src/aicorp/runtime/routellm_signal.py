"""Optional learned routing signal: RouteLLM's local BERT router (lm-sys/RouteLLM).

`strong_win_rate(settings, text)` returns RouteLLM's estimate, in [0, 1], that a strong
model would answer `text` better than a weak one, or None when the signal is off, the
package is not installed, or anything goes wrong. It never raises: routing then falls back
to the rules alone (runtime/router.py).

Only the BERT router is used: it runs on this computer. RouteLLM's `mf` and `sw_ranking`
routers send every prompt to OpenAI's embeddings API and are deliberately not offered.

Install: `uv sync --extra routellm` (PyTorch + transformers, about 1.3 GB on Windows). The checkpoint
(routellm/bert_gpt4_augmented, ~400 MB) downloads from Hugging Face on first use.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Protocol

_log = logging.getLogger(__name__)

BERT_CHECKPOINT = "routellm/bert_gpt4_augmented"
# RouteLLM builds an OpenAI client when its routers module is imported, which fails
# without OPENAI_API_KEY even for the local BERT router (upstream PR #91, unmerged). This
# placeholder is set for the import only and never used for a request.
_IMPORT_PLACEHOLDER_KEY = "routellm-import-placeholder"
MAX_CHARS = 2000


class _Scorer(Protocol):
    def calculate_strong_win_rate(self, prompt: str) -> float: ...


_lock = threading.Lock()
_scorer: _Scorer | None = None
_tried = False
_warned = False


def strong_win_rate(settings: Any, text: str) -> float | None:
    if getattr(settings, "routing_learned", "off") != "bert" or not text.strip():
        return None
    scorer = _get()
    if scorer is None:
        return None
    try:
        with _lock:  # the BERT router is not thread-safe (NO_PARALLEL upstream)
            score = float(scorer.calculate_strong_win_rate(text[:MAX_CHARS]))
    except Exception as exc:  # noqa: BLE001 - a scoring failure must never stop a turn
        _warn_once("RouteLLM scoring failed (%s); routing by rules only", type(exc).__name__)
        return None
    return min(1.0, max(0.0, score))


def _get() -> _Scorer | None:
    global _scorer, _tried
    with _lock:
        if not _tried:
            _tried = True
            try:
                _scorer = _load_bert()
            except Exception as exc:  # noqa: BLE001
                _scorer = None
                _warn_once("RouteLLM could not load (%s); routing by rules only",
                           type(exc).__name__)
            if _scorer is None:
                _warn_once("RouteLLM is not installed (uv sync --extra routellm); "
                           "routing by rules only")
        return _scorer


def _load_bert() -> _Scorer | None:
    try:
        import routellm  # noqa: F401
    except ImportError:
        return None
    placed = "OPENAI_API_KEY" not in os.environ
    if placed:
        os.environ["OPENAI_API_KEY"] = _IMPORT_PLACEHOLDER_KEY
    try:
        from routellm.routers.routers import BERTRouter
    finally:
        if placed and os.environ.get("OPENAI_API_KEY") == _IMPORT_PLACEHOLDER_KEY:
            del os.environ["OPENAI_API_KEY"]
    return BERTRouter(checkpoint_path=BERT_CHECKPOINT)


def _warn_once(msg: str, *args: Any) -> None:
    global _warned
    if not _warned:
        _warned = True
        _log.warning(msg, *args)


def _reset() -> None:
    """Tests: forget the loaded scorer so the next call loads again."""
    global _scorer, _tried, _warned
    with _lock:
        _scorer, _tried, _warned = None, False, False
