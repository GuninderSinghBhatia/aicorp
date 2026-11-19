"""Secret redaction for anything that is stored or shown (events, memos, logs, verdicts).
FROZEN CONTRACT (V1 fix phase). Part C 2.15 V1 hygiene; extended in V5 (stream S2).

Layers: (1) the exact values of secret-looking environment variables of this process
(names with KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL/AUTH, and connection strings: *_DATABASE_URL,
DATABASE_URL, *_DSN), plus any value registered at runtime with register_secret (e.g. the
API token from settings); (2) common key/token formats (OpenAI/Anthropic, GitHub, Google,
Groq, AWS, Slack, Hugging Face, Stripe, JWTs, PEM private keys); (3) credentials inside
text: the password of a URL (`scheme://user:PASSWORD@host`), quoted config values of
secret-named keys (`"api_key": "..."`), `NAME=value` for secret names, Bearer / Basic auth.

Redaction is best effort; the real fix is never giving agent code the secrets in the first
place (tools/shell.py runs with an allowlisted env, the docker sandbox gets no host env).
V5: find_secrets() reports (by kind, never by value) high-confidence secrets in a text, so
security/policy.py can refuse tool calls whose arguments carry one.
"""

from __future__ import annotations

import os
import re
import threading

MASK = "[REDACTED]"
_MIN_SECRET_LEN = 8

_SECRET_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DATABASE_URL|_DSN$|^DSN$)", re.I)

# High-confidence key formats: (kind, pattern). A match is a secret wherever it appears.
_KEY_FORMATS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key", re.compile(r"sk-[A-Za-z0-9_\-]{16,}")),  # OpenAI / Anthropic style
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}")),
    ("groq_key", re.compile(r"gsk_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("stripe_key", re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("private_key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
)

_SECRET_WORDS = r"(?:api[_-]?key|secret|password|passwd|token|access[_-]?key|private[_-]?key|auth|credential)"
# Contextual credentials: replaced keeping the surrounding syntax.
_URL_PASSWORD = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]+)(@)")
_QUOTED_VALUE = re.compile(
    r"(?i)([\"']?[A-Za-z0-9_\-]*" + _SECRET_WORDS + r"[A-Za-z0-9_\-]*[\"']?\s*[:=]\s*)"
    r"([\"'])([^\"'\s]{" + str(_MIN_SECRET_LEN) + r",})\2")
_ASSIGNMENT = re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*)=\S+")
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{16,}")
_BASIC = re.compile(r"(?i)\b(authorization:\s*basic)\s+[A-Za-z0-9+/=]{8,}")

_registered: set[str] = set()
_lock = threading.Lock()


def secret_env_names(environ: dict[str, str] | None = None) -> set[str]:
    env = os.environ if environ is None else environ
    return {k for k in env if _SECRET_NAME.search(k)}


def register_secret(value: str | None) -> None:
    """Mask this exact value from now on (e.g. the API token from settings, which is not
    in the environment). Values shorter than 8 characters are ignored (too short to mask
    without mangling ordinary text)."""
    if value and len(value) >= _MIN_SECRET_LEN:
        with _lock:
            _registered.add(value)


def _url_passwords(value: str) -> list[str]:
    return [m.group(2) for m in _URL_PASSWORD.finditer(value) if len(m.group(2)) >= _MIN_SECRET_LEN]


def _secret_values() -> list[str]:
    vals: set[str] = set()
    for k in secret_env_names():
        v = os.environ.get(k, "")
        if len(v) >= _MIN_SECRET_LEN:
            vals.add(v)
        vals.update(_url_passwords(v))  # the password alone, wherever it shows up
    with _lock:
        vals.update(_registered)
    return sorted(vals, key=len, reverse=True)


def find_secrets(text: str) -> list[str]:
    """Kinds of HIGH-CONFIDENCE secrets in text (exact secret values from the environment
    or registered, and known key formats). Never returns the values themselves. The
    contextual rules of redact() (NAME=value, quoted config values) are not used here:
    they match ordinary code such as `max_tokens=5`."""
    if not text:
        return []
    kinds: list[str] = []
    if any(v in text for v in _secret_values()):
        kinds.append("secret_value")
    for kind, pat in _KEY_FORMATS:
        if kind not in kinds and pat.search(text):
            kinds.append(kind)
    return kinds


def redact(text: str) -> str:
    """Mask secret values, known key formats and credentials in text."""
    if not text:
        return text
    for v in _secret_values():
        text = text.replace(v, MASK)
    for _kind, pat in _KEY_FORMATS:
        text = pat.sub(MASK, text)
    text = _URL_PASSWORD.sub(lambda m: f"{m.group(1)}{MASK}{m.group(3)}", text)
    text = _QUOTED_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}{m.group(2)}", text)
    text = _ASSIGNMENT.sub(lambda m: f"{m.group(1)}={MASK}", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} {MASK}", text)
    text = _BASIC.sub(lambda m: f"{m.group(1)} {MASK}", text)
    return text
