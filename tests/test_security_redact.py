"""V5 S2: secrets come from the environment only, and redaction keeps every API key, token
and database password out of events, logs and tool output."""

from __future__ import annotations

import logging

import pytest

from aicorp.redact import MASK, find_secrets, redact, register_secret, secret_env_names


@pytest.mark.parametrize("secret", [
    "sk-ant-api03-" + "A" * 40,
    "sk-proj-" + "b" * 30,
    "ghp_" + "c" * 36,
    "github_pat_" + "D" * 30,
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "xoxb-123456789012-abcdefghijkl",
    "hf_" + "e" * 34,
    "AIza" + "f" * 35,
    "gsk_" + "g" * 30,
    "sk_live_" + "h" * 24,
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
])
def test_known_key_formats_are_masked(secret: str) -> None:
    out = redact(f"value: {secret} end")
    assert secret not in out and MASK in out and out.endswith(" end")
    assert find_secrets(f"x {secret} y")


def test_db_url_password_is_masked_but_url_kept() -> None:
    out = redact("connect postgresql://aicorp:hunter2pass@db.local:5432/aicorp now")
    assert "hunter2pass" not in out
    assert "postgresql://aicorp:" in out and "@db.local:5432/aicorp" in out


def test_private_key_block_is_masked() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow" + "x" * 64 + "\n-----END RSA PRIVATE KEY-----"
    out = redact(f"a\n{pem}\nb")
    assert "MIIEow" not in out and out.startswith("a\n") and out.endswith("\nb")


def test_quoted_config_values_are_masked() -> None:
    out = redact('{"api_key": "abcd1234efgh5678", "password": \'s3cr3t-pass\', "n": 3}')
    assert "abcd1234efgh5678" not in out and "s3cr3t-pass" not in out and '"n": 3' in out


def test_basic_auth_header_is_masked() -> None:
    out = redact("Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==")
    assert "dXNlcjpwYXNzd29yZDEyMw" not in out


def test_env_secret_values_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-SECRET123")
    monkeypatch.setenv("AICORP_DATABASE_URL", "postgresql://u:dbpassw0rd@h/db")
    out = redact("k=sk-test-SECRET123 url=postgresql://u:dbpassw0rd@h/db")
    assert "SECRET123" not in out and "dbpassw0rd" not in out
    assert find_secrets("sk-test-SECRET123")


def test_database_url_is_a_secret_env_name() -> None:
    names = secret_env_names({"AICORP_DATABASE_URL": "x", "DATABASE_URL": "y",
                              "PATH": "/bin", "SENTRY_DSN": "z"})
    assert names == {"AICORP_DATABASE_URL", "DATABASE_URL", "SENTRY_DSN"}


def test_registered_values_are_masked() -> None:
    register_secret("owner-api-token-xyz-0001")
    assert "owner-api-token-xyz-0001" not in redact("tok owner-api-token-xyz-0001")
    register_secret("")  # ignored
    register_secret("short")  # too short to mask safely: ignored
    assert redact("short") == "short"


def test_ordinary_text_is_untouched() -> None:
    text = ("def main():\n    max_retries = 3\n    print('Added 1: buy milk')\n"
            "exit_code=0\ntests_ok=yes\nhttp://localhost:8765/api/runs")
    assert redact(text) == text
    assert find_secrets(text) == []


def test_find_secrets_names_kinds_not_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-OTHERSECRET9")
    kinds = find_secrets("a sk-test-OTHERSECRET9 b ghp_" + "z" * 36)
    assert kinds and all("OTHERSECRET9" not in k for k in kinds)


def test_log_formatter_redacts(monkeypatch: pytest.MonkeyPatch) -> None:
    from aicorp.cli import JsonLogFormatter

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-SECRET123")
    rec = logging.LogRecord("x", logging.INFO, __file__, 1,
                            "key %s url %s", ("sk-test-SECRET123", "postgres://a:pw12345678@h/d"),
                            None)
    line = JsonLogFormatter().format(rec)
    assert "SECRET123" not in line and "pw12345678" not in line
