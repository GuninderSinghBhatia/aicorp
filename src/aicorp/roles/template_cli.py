"""`aicorp template-export` / `aicorp template-import` (V6 S3). Bodies of the CLI commands
dispatched by cli._cmd_v6; the work is in templates_store.export_template /
import_template. TemplateError is an AicorpError, so the CLI prints it and exits 1."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def cmd_template_export(args: Any, settings: Any) -> int:
    """`aicorp template-export <name> <path> [--force]`."""
    from aicorp.cli import _offline_services
    from aicorp.roles.templates_store import export_template

    path = export_template(_offline_services(settings), args.name, Path(args.path),
                           force=bool(args.force))
    print(f"Exported template {args.name!r} to {path} (secrets scrubbed).")
    print(f"Import it elsewhere with: aicorp template-import {path}")
    return 0


def cmd_template_import(args: Any, settings: Any) -> int:
    """`aicorp template-import <path> [--name NAME] [--force]`."""
    from aicorp.cli import _offline_services
    from aicorp.roles.templates_store import import_template

    name = import_template(_offline_services(settings), Path(args.path),
                           name=args.name, force=bool(args.force))
    print(f"Imported template {name!r} from {args.path}"
          + (" (overwrote the previous one)." if args.force else "."))
    print("Its seat prompts are treated as untrusted data; ceo, tester and HR come from "
          "the built-in template.")
    print(f'Use it with: aicorp run "<goal>" --template {name}')
    return 0
