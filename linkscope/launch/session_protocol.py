"""Strict, local, secret-free file IPC for a single foreground launch process.

The descriptor is an identity binding, not reusable paid authority. Only the
live process retains paid capability; reopening these files never restores it.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any

from linkscope.launch.inputs import LaunchError, _constant, _pairs, domain, local_path, new_directory
from linkscope.launch.spec import context_record, fingerprint, note
from linkscope.pipeline.outdir_lock import OutdirBusyError, WRITER_CLAIM_NAME, claim_outdir_writer

CONTRACT = {"id": "linkscope-automatic-session", "version": 2}
MAX_BYTES = 65_536
MAX_COMMANDS = 256
MAX_STATUSES = 1024
ACTIONS = {"resolve-context", "select-peers", "continue", "cancel", "close"}
_NAME = re.compile(r"(?:command|reply|status)-([0-9]{4})\.json\Z")


def strict_json(path: Path, *, max_bytes: int = MAX_BYTES) -> Any:
    """Read one stable, nonaliased regular file; refuse links and JSON ambiguity."""
    try:
        path = local_path(path)
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > max_bytes:
            raise ValueError
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            payload = stream.read(max_bytes + 1)
            after = os.fstat(stream.fileno())
        def signature(value):
            return (value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
                    value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if len(payload) != before.st_size or signature(before) != signature(opened) or signature(before) != signature(after) or signature(after) != signature(path.stat()):
            raise ValueError
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
        json.dumps(value, allow_nan=False)
        return value
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise LaunchError("Session artifact is missing, aliased, oversized, invalid or changed.") from None


def new_record(path: Path, value: Any) -> None:
    """Exclusive write with durable bytes; no overwrite, force or credentials."""
    try:
        path = local_path(path)
        payload = (json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False) + "\n").encode()
        if len(payload) > MAX_BYTES:
            raise ValueError
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # A zero-byte readiness marker becomes visible atomically only after
        # the JSON has closed and synced. Readers never consume a partial write.
        ready_fd = os.open(str(path) + ".ready", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fsync(ready_fd)
        finally:
            os.close(ready_fd)
    except (OSError, ValueError, TypeError):
        raise LaunchError("Cannot create bounded session record; existing records are preserved.") from None


@contextmanager
def locked(directory: Path):
    directory = local_path(directory)
    marker = local_path(directory / WRITER_CLAIM_NAME)
    if marker.exists() and (not stat.S_ISREG(marker.stat().st_mode) or marker.stat().st_nlink != 1):
        raise LaunchError("Session writer lock is aliased or invalid.")
    try:
        with claim_outdir_writer(directory) as claim:
            local_path(marker)
            if marker.stat().st_nlink != 1:
                raise LaunchError("Session writer lock changed.")
            yield claim
    except (OutdirBusyError, OSError):
        raise LaunchError("Session directory is busy or cannot enforce a local writer lock.") from None


def descriptor(run: Path) -> dict[str, Any]:
    run = local_path(run)
    row = strict_json(run / "session.json")
    if not isinstance(row, dict) or set(row) != {"contract", "session_id", "request_sha256", "request_file_sha256", "run_directory", "control_directory"} or row["contract"] != CONTRACT or not isinstance(row["session_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", row["session_id"]) or row["run_directory"] != str(run) or row["control_directory"] != str(run / ".session-control"):
        raise LaunchError("Session descriptor is invalid or belongs to another directory.")
    request = strict_json(run / "launch-input.json")
    if row["request_sha256"] != fingerprint(request) or row["request_file_sha256"] != file_hash(run / "launch-input.json"):
        raise LaunchError("Original automatic request changed.")
    return row


def file_hash(path: Path, *, max_bytes: int = MAX_BYTES) -> str:
    # strict_json performs all alias, size and stability checks before hashing.
    strict_json(path, max_bytes=max_bytes)
    try:
        path = local_path(path)
        before = path.stat()
        def signature(value):
            return (value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
                    value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            payload = stream.read(max_bytes + 1)
            after = os.fstat(stream.fileno())
        if before.st_nlink != 1 or not stat.S_ISREG(before.st_mode) or len(payload) > max_bytes or len(payload) != before.st_size or signature(before) != signature(opened) or signature(opened) != signature(after) or signature(after) != signature(path.stat()):
            raise ValueError
        return hashlib.sha256(payload).hexdigest()
    except (OSError, ValueError):
        raise LaunchError("Session bytes changed while hashing.") from None


def create(run: Path, request: dict[str, Any], session_id: str) -> dict[str, Any]:
    control = new_directory(run / ".session-control")
    os.chmod(control, 0o700)
    row = {"contract": CONTRACT, "session_id": session_id, "request_sha256": fingerprint(request),
           "request_file_sha256": file_hash(run / "launch-input.json"),
           "run_directory": str(run), "control_directory": str(control)}
    new_record(run / "session.json", row)
    return row


def binding(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ("contract", "session_id", "request_sha256")}


def _paths(control: Path, prefix: str, limit: int) -> list[Path]:
    paths = sorted(control.glob(prefix + "-*.json"))
    if len(paths) > limit or any(not _NAME.fullmatch(path.name) for path in paths):
        raise LaunchError("Session record limit or filename contract was violated.")
    return paths


def _ready(path: Path) -> bool:
    marker = local_path(str(path) + ".ready")
    if not marker.exists():
        return False
    info = marker.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0:
        raise LaunchError("Session readiness marker is invalid or aliased.")
    return True


def _context_payload(value: dict[str, Any]) -> None:
    if set(value) - {"domain", "geo", "vertical", "country_code", "language_code", "region", "context"}:
        raise LaunchError("Context accepts factual identity fields only; credentials and commands are forbidden.")
    domain(value.get("domain"))
    for field in ("geo", "vertical", "country_code", "language_code", "region"):
        if field in value:
            note(value[field])
    context_record(value.get("context", {}), version=2)


def _peer_payload(value: dict[str, Any]) -> None:
    if set(value) != {"client_domain", "country_code", "pool_sha256", "recommendations"}:
        raise LaunchError("Peer selection accepts its documented data envelope only.")
    domain(value["client_domain"])
    note(value["country_code"])
    if not isinstance(value["pool_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["pool_sha256"]):
        raise LaunchError("Peer selection checkpoint hash is invalid.")
    rows = value["recommendations"]
    if not isinstance(rows, list) or len(rows) != 3:
        raise LaunchError("Automatic selection requires exactly three peer data rows.")
    from linkscope.launch.automatic_selection import _evidence

    for row in rows:
        if not isinstance(row, dict) or set(row) != {"domain", "business_model_fit", "market_fit", "rationale", "evidence"} or type(row["business_model_fit"]) is not bool or type(row["market_fit"]) is not bool:
            raise LaunchError("Peer rows accept bounded identity, fit and evidence fields only.")
        host = domain(row["domain"])
        note(row["rationale"])
        _evidence(row["evidence"], host)


def _payload(action: str, value: dict[str, Any]) -> None:
    """Reject credential/argument envelopes BEFORE persisting any host command."""
    if action in {"continue", "cancel", "close"}:
        if value:
            raise LaunchError("This session control accepts no arguments or paths.")
        return
    if action == "resolve-context":
        _context_payload(value)
        return
    _peer_payload(value)


def send(run: Path, action: str, payload: Any = None) -> dict[str, Any]:
    row = descriptor(run)
    if not isinstance(action, str) or action not in ACTIONS or not isinstance(payload if payload is not None else {}, dict):
        raise LaunchError("Unsupported session action or payload.")
    _payload(action, payload or {})
    state = status(run)
    if state["status"] in {"CLOSED", "CANCELLED", "FAILED", "FINISHED"}:
        raise LaunchError("This session is terminal; cached files cannot reopen paid work.")
    control = Path(row["control_directory"])
    with locked(control):
        # Terminal publication takes this same lock. A pre-lock status read
        # cannot authorize a stale command after the session has finished.
        if status(run)["status"] in {"CLOSED", "CANCELLED", "FAILED", "FINISHED"}:
            raise LaunchError("This session is terminal; cached files cannot reopen paid work.")
        paths = _paths(control, "command", MAX_COMMANDS)
        if len(paths) >= MAX_COMMANDS:
            raise LaunchError("Session command limit reached.")
        sequence = len(paths) + 1
        envelope = dict(binding(row), sequence=sequence, action=action, payload=payload or {})
        target = control / f"command-{sequence:04d}.json"
        new_record(target, envelope)
        if action in {"cancel", "close"} and not (control / "cancel.json").exists():
            new_record(control / "cancel.json", envelope)
    return {"status": "SESSION_COMMAND_QUEUED", "command": str(target),
            "reply": str(control / f"reply-{sequence:04d}.json"), "paid_authority": False}


def validate_command(row: dict[str, Any], path: Path) -> dict[str, Any]:
    command = strict_json(path)
    fields = {"contract", "session_id", "request_sha256", "sequence", "action", "payload"}
    if not isinstance(command, dict) or set(command) != fields or any(command.get(key) != value for key, value in binding(row).items()) or type(command["sequence"]) is not int or not 1 <= command["sequence"] <= MAX_COMMANDS or not isinstance(command["action"], str) or command["action"] not in ACTIONS or not isinstance(command["payload"], dict):
        raise LaunchError("Session command has a foreign or invalid identity.")
    _payload(command["action"], command["payload"])
    return command


def next_command(row: dict[str, Any], processed: set[int]) -> tuple[Path, dict[str, Any]] | None:
    for path in _paths(Path(row["control_directory"]), "command", MAX_COMMANDS):
        number = int(_NAME.fullmatch(path.name)[1])
        if number not in processed and _ready(path):
            command = validate_command(row, path)
            if command["sequence"] != number:
                raise LaunchError("Session command sequence changed.")
            return path, command
    return None


def _control_identity(row: dict[str, Any]) -> tuple[int, int]:
    control = local_path(row["control_directory"])
    try:
        info = control.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError
        return info.st_dev, info.st_ino
    except (OSError, ValueError):
        raise LaunchError("Session control directory is missing or invalid; no continuation admitted.")


def cancelled(row: dict[str, Any]) -> bool:
    _control_identity(row)
    path = Path(row["control_directory"]) / "cancel.json"
    if not path.exists() or not _ready(path):
        return False
    return validate_command(row, path)["action"] in {"cancel", "close"}


def publish(row: dict[str, Any], number: int, result: dict[str, Any]) -> dict[str, Any]:
    if not 1 <= number <= MAX_STATUSES:
        raise LaunchError("Session status limit reached.")
    state = dict(binding(row), **result, sequence=number, observed_unix=time.time(),
                 run_directory=row["run_directory"], paid_authority=False)
    # Detach nested scope/context data from the live process before publication.
    state = json.loads(json.dumps(state, ensure_ascii=True, allow_nan=False))
    new_record(Path(row["control_directory"]) / f"status-{number:04d}.json", state)
    return state


def status(run: Path) -> dict[str, Any]:
    row = descriptor(run)
    paths = [path for path in _paths(Path(row["control_directory"]), "status", MAX_STATUSES) if _ready(path)]
    if not paths:
        raise LaunchError("Session has not yet published a status.")
    result = strict_json(paths[-1])
    if not isinstance(result, dict) or any(result.get(key) != value for key, value in binding(row).items()) or result.get("sequence") != int(_NAME.fullmatch(paths[-1].name)[1]):
        raise LaunchError("Session status changed or belongs to another request.")
    return result


def command_argv(run: Path, action: str | None = None) -> list[str]:
    tool = str(Path(__file__).resolve().parents[2] / "tools" / "launch.py")
    return [sys.executable, tool, "session-send" if action else "session-status", "--run", str(run), *(["--action", action] if action else [])]
