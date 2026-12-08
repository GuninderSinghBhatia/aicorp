"""Files the owner attaches to a new project's prompt (the prompt bar's "Attach files").

The browser reads each chosen file (any folder on the owner's PC, through the system's
own file picker or drag and drop) and sends its bytes; the server never opens a path the
browser names. Files wait under <home>/attachments/<id>/ until the run starts, then go
into the project folder as attachments/<name> in the first commit, and the goal tells
every agent they are there. Files waiting more than a day are removed.

Refused: names of secret files (.env, *.pem, id_rsa, ...), text holding a known key
format or one of AI Corp's own secrets, files over MAX_BYTES, more than MAX_FILES.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

from aicorp.errors import AicorpError

DIR = "attachments"  # under <home> while waiting, and in the project folder
MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 20
STALE_S = 24 * 3600
_ID_RE = re.compile(r"^[0-9A-Z]{26}$")  # a ULID
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


class AttachmentError(AicorpError):
    """A file the owner attached cannot be used (the reason is for the owner)."""


def safe_name(name: str) -> str:
    """The file's own name, safe on every OS: no folders, no reserved characters."""
    base = re.split(r"[\\/]", name or "")[-1]
    # Leading dots stay (".env" must still be seen as a secrets file); Windows drops
    # trailing dots and spaces itself.
    base = _BAD_CHARS.sub("_", base).strip(" ").rstrip(" .")
    if not base:
        raise AttachmentError("the file has no name")
    if base.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                      *(f"LPT{i}" for i in range(1, 10))}:
        base = f"_{base}"
    if len(base) > 120:
        stem, dot, ext = base.rpartition(".")
        base = (stem[:110] + dot + ext[:9]) if dot and len(ext) <= 9 else base[:120]
    return base


def _check(name: str, data: bytes) -> None:
    from aicorp.redact import find_secrets
    from aicorp.workspace.local import is_secret_name

    if is_secret_name(name):
        raise AttachmentError(f"{name} looks like a secrets file: AI Corp does not take those")
    if len(data) > MAX_BYTES:
        raise AttachmentError(f"{name} is over {MAX_BYTES // (1024 * 1024)} MB")
    if b"\x00" not in data[:8192]:  # text: look for keys
        kinds = find_secrets(data.decode("utf-8", errors="ignore"))
        if kinds:
            raise AttachmentError(f"{name} holds what looks like a secret ({', '.join(kinds)}): "
                                  "remove it and attach the file again")


def _root(home: Path) -> Path:
    return Path(home) / DIR


def prune(home: Path, *, now: float | None = None) -> None:
    """Remove files that waited more than STALE_S (a prompt never sent)."""
    root = _root(home)
    if not root.is_dir():
        return
    cutoff = (time.time() if now is None else now) - STALE_S
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue


def save(home: Path, name: str, data: bytes) -> dict[str, object]:
    """Keep one attached file until a run takes it. Returns {id, name, size}."""
    from aicorp.models.org import new_id

    clean = safe_name(name)
    _check(clean, data)
    prune(home)
    att_id = new_id()
    d = _root(home) / att_id
    d.mkdir(parents=True)
    (d / clean).write_bytes(data)
    return {"id": att_id, "name": clean, "size": len(data)}


def _file(home: Path, att_id: str) -> Path:
    if not _ID_RE.match(att_id or ""):
        raise AttachmentError(f"unknown attachment {att_id!r}")
    d = _root(home) / att_id
    files = [f for f in d.iterdir() if f.is_file()] if d.is_dir() else []
    if len(files) != 1:
        raise AttachmentError("an attached file is gone (attach it again)")
    return files[0]


def discard(home: Path, att_id: str) -> bool:
    """The owner removed the file from the prompt. False when it was not waiting."""
    try:
        f = _file(home, att_id)
    except AttachmentError:
        return False
    shutil.rmtree(f.parent, ignore_errors=True)
    return True


def validate(home: Path, ids: list[str]) -> None:
    """Raise AttachmentError unless every id is a waiting file (before a run exists)."""
    if len(ids) > MAX_FILES:
        raise AttachmentError(f"attach at most {MAX_FILES} files")
    for att_id in ids:
        _file(home, att_id)


def place(home: Path, ids: list[str], root: Path) -> list[str]:
    """Move the waiting files into <root>/attachments/ (a name already there gets a
    number). Returns their paths relative to root, with forward slashes."""
    validate(home, ids)
    dest = Path(root) / DIR
    placed: list[str] = []
    for att_id in ids:
        src = _file(home, att_id)
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / src.name
        n = 2
        while target.exists():
            stem, dot, ext = src.name.rpartition(".")
            target = dest / (f"{stem} ({n}).{ext}" if dot and stem else f"{src.name} ({n})")
            n += 1
        shutil.move(str(src), str(target))
        shutil.rmtree(src.parent, ignore_errors=True)
        placed.append(f"{DIR}/{target.name}")
    return placed


def goal_note(paths: list[str]) -> str:
    """The line added to the goal so every agent knows about the files."""
    if not paths:
        return ""
    return ("\n\nThe owner attached these files (in the project folder; read them before "
            "planning and building): " + ", ".join(paths))
