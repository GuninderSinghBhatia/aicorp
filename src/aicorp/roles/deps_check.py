"""Does every package a project declares really exist? (docs/software-factory.md)

LLM builders sometimes invent package names. The tester reads the declared dependencies
(requirements*.txt, pyproject.toml, package.json) and asks PyPI and npm whether each one
exists. Only a 404 counts as missing; a network error means "unknown" and is reported as
a check that could not run, never as a failure.
"""

from __future__ import annotations

import json
import re
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

MAX_NAMES = 40
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_NPM_LOCAL = ("file:", "link:", "workspace:", "git", "http", "github:", "npm:")
_CACHE: dict[str, int] = {}

Fetch = Callable[[str], int]


def pypi_name(name: str) -> str:
    """PEP 503 normalised name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _req_line(line: str) -> str | None:
    line = line.split("#", 1)[0].strip()
    if not line or line.startswith(("-", "git+", "http://", "https://", ".", "/")):
        return None
    m = _REQ_NAME.match(line)
    return pypi_name(m.group(1)) if m else None


def declared(root: Path) -> dict[str, list[str]]:
    """{"pypi": [...], "npm": [...]}: sorted, de-duplicated declared dependency names."""
    pypi: set[str] = set()
    npm: set[str] = set()
    for req in sorted(root.glob("requirements*.txt")):
        try:
            for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
                if (name := _req_line(line)) is not None:
                    pypi.add(name)
        except OSError:
            continue
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        project = data.get("project") or {}
        specs = list(project.get("dependencies") or [])
        for group in (project.get("optional-dependencies") or {}).values():
            specs += list(group or [])
        for spec in specs:
            if isinstance(spec, str) and (name := _req_line(spec)) is not None:
                pypi.add(name)
        poetry = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
        pypi.update(pypi_name(n) for n in poetry if n.lower() != "python")
    package = root / "package.json"
    if package.is_file():
        try:
            pkg = json.loads(package.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            pkg = {}
        if isinstance(pkg, dict):
            for key in ("dependencies", "devDependencies"):
                deps = pkg.get(key) or {}
                if isinstance(deps, dict):
                    npm.update(n for n, v in deps.items()
                               if not str(v).startswith(_NPM_LOCAL))
    return {"pypi": sorted(pypi), "npm": sorted(npm)}


def _url(registry: str, name: str) -> str:
    if registry == "pypi":
        return f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json"
    return "https://registry.npmjs.org/" + name.replace("/", "%2F")


def _default_fetch(timeout_s: float) -> Fetch:
    def fetch(url: str) -> int:
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "aicorp-deps-check"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
                return int(resp.status)
        except urllib.error.HTTPError as exc:
            return int(exc.code)
    return fetch


def check(names: dict[str, list[str]], *, fetch: Fetch | None = None,
          timeout_s: float = 5.0) -> tuple[list[str], list[str]]:
    """(missing, unknown) as "registry:name". At most MAX_NAMES are checked; results are
    cached per process."""
    get = fetch or _default_fetch(timeout_s)
    missing: list[str] = []
    unknown: list[str] = []
    todo = [(reg, n) for reg in ("pypi", "npm") for n in names.get(reg, [])][:MAX_NAMES]
    for reg, name in todo:
        url = _url(reg, name)
        try:
            code = _CACHE[url] if fetch is None and url in _CACHE else get(url)
        except Exception:  # noqa: BLE001 - offline, DNS, timeout: unknown, not missing
            unknown.append(f"{reg}:{name}")
            continue
        if fetch is None:
            _CACHE[url] = code
        if code == 404:
            missing.append(f"{reg}:{name}")
        elif code >= 400:
            unknown.append(f"{reg}:{name}")
    return missing, unknown
