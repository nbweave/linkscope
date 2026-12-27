"""Interactive nonsecret intake; host reasoning lives in the existing skill."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from linkscope.launch import runtime, security, spec, session, session_protocol
from linkscope.launch.inputs import LaunchError, domain, local_path, read_json, text

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's normal diagnostics can echo accidentally supplied credentials.
        raise LaunchError("Invalid command arguments. No credential argument is supported; see --help.")


def _intake_choice(data: dict, name: str) -> None:
    if name not in data:
        choices = " / ".join(spec.CHOICES[name]) if name in spec.CHOICES else "root DNS domain"
        data[name] = security.ask(name + " (" + choices + "): ")
    if name in spec.CHOICES:
        value = text(data[name], limit=32).lower()
        if name == "vertical" and _SLUG_RE.fullmatch(value):
            data[name] = value
            return
        if value not in spec.CHOICES[name]:
            raise LaunchError("Choose one unambiguous documented value for " + name + ".")
        data[name] = value


def _intake_currency(data: dict) -> None:
    if "currency" in data:
        currency = data["currency"]
        if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency.strip().upper()):
            raise LaunchError("Currency must be a 3-letter ISO-4217 code (e.g. USD, EUR, GBP).")
        data["currency"] = currency.strip().upper()


def _intake_competitors(data: dict) -> None:
    if "competitors" not in data:
        raw = security.ask("Competitor domains, comma-separated; blank requests later Ahrefs discovery: ")
        data["competitors"] = [item.strip() for item in raw.split(",") if item.strip()]


def _intake_ahrefs_depths(data: dict) -> None:
    if data["source"] != "ahrefs":
        return
    if "country_code" not in data:
        data["country_code"] = security.ask("Intended market country code (not site language or address): ")
    for name, cap in spec.DEPTH_CAPS.items():
        if name not in data:
            try:
                data[name] = int(security.ask(name + " (explicit depth, 1.." + str(cap) + "): "))
            except ValueError:
                raise LaunchError("Collection depth must be an integer.") from None


def _intake_tariff_targets(data: dict) -> None:
    if (
        data["output"] not in ("host", "fake")
        or "tariff_targets" in data
        or "client_budget" not in data
    ):
        return
    from linkscope.pipeline.settings import default_currency

    currency = data["currency"] if "currency" in data else default_currency(data["geo"])
    print("Supply four operator monetary targets in " + currency + "; these are not link counts or API spending limits.")
    data["tariff_targets"] = {
        name: security.ask(name + " monetary target: ")
        for name in ("starter", "standard", "growth", "scale")
    }


def intake(data: dict) -> dict:
    if not isinstance(data, dict) or set(data) - spec.FIELDS:
        raise LaunchError("Use only documented nonsecret launch fields.")
    data = dict(data)
    # Apply the SEO default only to new intake, never to saved run identities.
    data.setdefault("output", "host")
    for name in ("domain", *spec.CHOICES):
        _intake_choice(data, name)
    _intake_currency(data)
    _intake_competitors(data)
    _intake_ahrefs_depths(data)
    _intake_tariff_targets(data)
    return data


def _build_parser() -> Parser:
    parser = Parser(description="Backlink planning and budget modeling CLI. Never pass an API key on the command line.")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    automatic = commands.add_parser("automatic", help="Ordinary one-client automatic session; enter the key once in this local terminal.")
    automatic.add_argument("--input", type=Path)
    automatic.add_argument("--domain")
    automatic.add_argument("--outdir", type=Path)
    status = commands.add_parser("session-status", help="Read secret-free host actions while the trusted session is running.")
    status.add_argument("--run", type=Path, required=True)
    send = commands.add_parser("session-send", help="Send one bound secret-free host response; this command cannot restore a paid session.")
    send.add_argument("--run", type=Path, required=True)
    send.add_argument("--action", choices=sorted(session_protocol.ACTIONS), required=True)
    send.add_argument("--input", type=Path)
    prepare = commands.add_parser("prepare", help="Gather only missing essentials and save a new secret-free run.")
    prepare.add_argument("--input", type=Path)
    prepare.add_argument("--outdir", type=Path)
    for name in ("run", "finish", "review", "continue-classification"):
        command = commands.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "review":
            command.add_argument("--shortlist", type=Path, required=True)
    return parser


def _default_run() -> Path:
    return Path.home().resolve() / ".linkscope" / "runs" / ("run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8])


def _execute_automatic(args: argparse.Namespace) -> dict[str, Any]:
    data = read_json(args.input) if args.input else {}
    if not isinstance(data, dict):
        raise LaunchError("Automatic input must be one nonsecret request object.")
    if "version" in data:
        version = data["version"]
        if type(version) is not int or version not in {1, 2}:
            raise LaunchError("Unsupported launch input version; no automatic reinterpretation is permitted.")
        if version == 1:
            raise LaunchError("Version 1 uses the explicit prepare/run technical route; saved identity is never silently migrated.")
    if args.domain:
        if "domain" in data and domain(data["domain"]) != domain(args.domain):
            raise LaunchError("Client domain arguments disagree; resolve identity before paid work.")
        data["domain"] = args.domain
    if "domain" not in data:
        data["domain"] = security.ask("Client root domain: ")
    data.setdefault("version", 2)
    def emit(state):
        print(json.dumps(state, ensure_ascii=False, allow_nan=False), flush=True)
    return session.automatic(data, local_path(args.outdir or _default_run()),
                             base=local_path(args.input).parent if args.input else None, emit=emit)


def _execute_prepare(args: argparse.Namespace) -> dict[str, Any]:
    data = read_json(args.input) if args.input else {}
    data = intake(data)
    domain(data["domain"])
    default = (
        Path.home().resolve()
        / ".linkscope"
        / "runs"
        / ("run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8])
    )
    run = spec.save(data, local_path(args.outdir or default), base=local_path(args.input).parent if args.input else None)
    return {
        "status": "INPUT_SAVED_NOT_LAUNCHED",
        "launch_input": str(run / "launch-input.json"),
        "next_argv": [sys.executable, str(runtime.REPO_ROOT / "tools" / "launch.py"), "run", "--run", str(run)],
    }


def _dispatch_command(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "automatic":
        return _execute_automatic(args)
    if args.command == "session-status":
        return session_protocol.status(args.run)
    if args.command == "session-send":
        return session_protocol.send(args.run, args.action, read_json(args.input) if args.input else {})
    if args.command == "prepare":
        return _execute_prepare(args)
    if args.command == "review":
        return runtime.confirm_competitors(args.run, args.shortlist)
    if args.command == "finish":
        return runtime.finish(args.run)
    if args.command == "continue-classification":
        return runtime.continue_classification(args.run)
    return runtime.start(args.run)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        selected = list(sys.argv[1:] if argv is None else argv)
        # Ordinary invocation selects v2; old named technical commands stay exact.
        if not selected or (selected[0].startswith("-") and selected[0] not in {"--help", "-h"}):
            selected.insert(0, "automatic")
        args = _build_parser().parse_args(selected)
        if not (3, 13, 5) <= sys.version_info[:3] < (3, 14, 0):
            raise LaunchError("Use the project interpreter: Python >=3.13.5,<3.14 with installed project dependencies.")
        result = _dispatch_command(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("status") == "FAILED" or result.get("returncode", 0) else 0
    except KeyboardInterrupt:
        print("Cancelled. Existing outputs preserved; no automatic retry.", file=sys.stderr)
        return 130
    except LaunchError as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception:
        print("Launch failed; details withheld to protect credentials. Existing outputs preserved.", file=sys.stderr)
        return 2
