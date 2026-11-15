"""Secret redaction for anything that is stored or shown (events, memos, logs, verdicts).
FROZEN CONTRACT (V1 fix phase). Part C 2.15 V1 hygiene.

Two layers: (1) the exact values of secret-looking environment variables of this process,
(2) common key/token patterns. Redaction is best effort; the real fix is never giving
agent code the secrets in the first place (tools/shell.py runs with an allowlisted env).
"""

from __future__ import annotations

import os
import re

MASK = "[REDACTED]"

_SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.I)
_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),  # OpenAI / Anthropic style
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),  # Google API keys
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),  # Groq
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*)=\S+"),
)


def secret_env_names(environ: dict[str, str] | None = None) -> set[str]:
    env = os.environ if environ is None else environ
    return {k for k in env if _SECRET_NAME.search(k)}


def _secret_values() -> list[str]:
    vals = [os.environ[k] for k in secret_env_names() if len(os.environ.get(k, "")) >= 8]
    return sorted(vals, key=len, reverse=True)


def redact(text: str) -> str:
    """Mask secret env values and known key patterns in text."""
    if not text:
        return text
    for v in _secret_values():
        text = text.replace(v, MASK)
    for pat in _PATTERNS:
        if pat.groups:
            text = pat.sub(lambda m: f"{m.group(1)}={MASK}" if "=" in m.group(0) else f"{m.group(1)} {MASK}", text)
        else:
            text = pat.sub(MASK, text)
    return text
