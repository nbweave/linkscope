# -*- coding: utf-8 -*-
"""Host authoring timing: a write-once start record and append-only receipts.

Measurement only. The 60-second total, 25-second per call and two-attempt
allowance is advisory for host authoring, and nothing here refuses output.
The validated invocation clock determines whether a global expiry exists.
Values are wall-clock seconds. A negative, missing or implausible gap is
reported as unmeasured, never as compliance.

What the records cannot see is stated in NOTES: a response composed before the
handoff was ready, a response written but never validated, and a refusal inside
the report stage's own adapter call. An identical response validated again is
counted as a recheck, which does not prove that no model attempt happened.

The start record is bound to the handoff identity and written only when that
identity is first created. Each receipt records the exact bytes validate read,
before the report stage rewrites response.json, so its mtime is the host's write
time unless the host touched the file again.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Mapping

from linkscope.narrative.constants import (
    NARRATIVE_BUDGET_SECONDS,
    NARRATIVE_CALL_SECONDS,
    NARRATIVE_MAX_ATTEMPTS,
)

TIMING_VERSION = 1
AUTHORING_START_NAME = "authoring-start.json"
RECEIPTS_NAME = "validation-receipts.jsonl"
# Created when a receipt could not be appended, so a lost receipt is never silent.
LOST_NAME = "validation-receipts.lost"
# Gaps beyond this are treated as a clock problem rather than a measurement.
_PLAUSIBLE_SECONDS = 24 * 3600.0
_BOUND_FIELDS = ("run_id", "invocation_id", "evidence_sha256", "prompt_sha256")
NOTES = (
    "Wall-clock seconds; a clock step between records can distort them.",
    "A response composed before the handoff was ready is not detectable here.",
    "Only validated responses are seen: a response written but never validated is invisible, "
    "so validated_attempts can undercount real attempts.",
    "An identical response validated again counts as a recheck; that does not prove no model attempt happened.",
    "A refusal inside the report stage's own adapter call leaves no receipt.",
    "A receipt that could not be written marks the summary unmeasured; if even that marker "
    "could not be written, only the validate warning shows the loss, and finish does not "
    "show the warning of the validate it runs.",
    "Measurement only: these records enforce no limit; host authoring's 25 s per call and 60 s total are advisory. "
    "Validate and finalize enforce the bound invocation's expiry when one exists; fresh v2 runs have no global expiry.",
)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def record_authoring_start(handoff: Path, identity: Mapping[str, Any], *, now: float) -> bool:
    """Write the start record once and atomically; False when it already exists."""
    document = {"version": TIMING_VERSION, "clock": "wall", "handoff_ready_unix": float(now)}
    document.update({name: identity.get(name) for name in _BOUND_FIELDS})
    target = handoff / AUTHORING_START_NAME
    fd, tmp_name = tempfile.mkstemp(dir=handoff, prefix=".authoring-start.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(document, sort_keys=True).encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(handoff)
    return True


def observe_response(handoff: Path, response_name: str) -> tuple[bytes | None, str | None, float | None]:
    """The bytes, hash and mtime validate sees, read once before any rewrite."""
    path = handoff / response_name
    try:
        # One descriptor for both, so a replaced file cannot pair one file's hash
        # with another's mtime. The mtime is taken after the read, never before it.
        with path.open("rb") as handle:
            data = handle.read()
            mtime = os.fstat(handle.fileno()).st_mtime_ns / 1e9
    except OSError:
        return None, None, None
    return data, hashlib.sha256(data).hexdigest(), mtime


def append_receipt(
    handoff: Path,
    identity: Mapping[str, Any],
    *,
    received_unix: float,
    finished_unix: float,
    response_sha256: str | None,
    response_mtime_unix: float | None,
    ok: bool,
    reasons: list[str],
) -> bool:
    """Append one receipt as a single fsynced line. A write failure only warns."""
    receipt = {
        "version": TIMING_VERSION,
        "received_unix": float(received_unix),
        "finished_unix": float(finished_unix),
        "response_sha256": response_sha256,
        "response_mtime_unix": response_mtime_unix,
        "ok": bool(ok),
        "reasons": [str(reason) for reason in reasons],
    }
    receipt.update({name: identity.get(name) for name in ("run_id", "invocation_id")})
    line = (json.dumps(receipt, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        fd = os.open(handoff / RECEIPTS_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        _mark_lost(handoff)
        print(f"warning: timing receipt not recorded ({type(exc).__name__})", file=sys.stderr)
        return False
    return True


def _mark_lost(handoff: Path) -> None:
    try:
        os.close(os.open(handoff / LOST_NAME, os.O_WRONLY | os.O_CREAT, 0o644))
    except OSError:
        pass


def read_receipts(handoff: Path) -> tuple[list[dict[str, Any]], int]:
    """Valid receipts in file order, and the number of unreadable lines."""
    path = handoff / RECEIPTS_NAME
    try:
        raw_lines = path.read_bytes().split(b"\n") if path.is_file() else []
    except OSError:
        return [], 1
    receipts: list[dict[str, Any]] = []
    unreadable = 0
    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            item = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            unreadable += 1
            continue
        if isinstance(item, dict) and item.get("version") == TIMING_VERSION:
            receipts.append(item)
        else:
            unreadable += 1
    return receipts, unreadable


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _load_start(handoff: Path, identity: Mapping[str, Any]) -> tuple[float | None, str | None]:
    path = handoff / AUTHORING_START_NAME
    if not path.is_file():
        return None, "no authoring start record (handoff prepared before timing receipts existed)"
    try:
        start = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "authoring start record is unreadable"
    if not isinstance(start, dict) or start.get("version") != TIMING_VERSION:
        return None, "authoring start record has an unknown version"
    if any(start.get(name) != identity.get(name) for name in _BOUND_FIELDS):
        return None, "authoring start record belongs to another handoff identity"
    ready = _number(start.get("handoff_ready_unix"))
    if ready is None:
        return None, "authoring start record has no ready time"
    return ready, None


def _gap(later: Any, earlier: Any) -> float | None:
    a, b = _number(later), _number(earlier)
    if a is None or b is None:
        return None
    value = a - b
    return round(value, 3) if 0.0 <= value <= _PLAUSIBLE_SECONDS else None


def _calls(submissions: list[dict[str, Any]], receipts: list[dict[str, Any]], ready: float) -> list[float | None]:
    """Each submission's gap from the previous validation's end, or from ready."""
    gaps: list[float | None] = []
    for receipt in submissions:
        index = next(i for i, r in enumerate(receipts) if r is receipt)
        anchor = receipts[index - 1].get("finished_unix") if index else ready
        gaps.append(_gap(receipt.get("response_mtime_unix"), anchor))
    return gaps


def _verdict(total: float | None, calls: list[float | None], attempts: int) -> str:
    if total is None or any(call is None for call in calls):
        return "unmeasured"
    within = (total <= NARRATIVE_BUDGET_SECONDS and attempts <= NARRATIVE_MAX_ATTEMPTS
              and all(call <= NARRATIVE_CALL_SECONDS for call in calls))
    return "true" if within else "false"


def _summarize(handoff: Path, identity: Mapping[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    ready, problem = _load_start(handoff, identity)
    receipts, unreadable = read_receipts(handoff)
    receipts = [r for r in receipts if r.get("invocation_id") == identity.get("invocation_id")
                and r.get("run_id") == identity.get("run_id")]
    seen = [r for r in receipts if isinstance(r.get("response_sha256"), str)]
    lost = (handoff / LOST_NAME).exists()
    summary.update(receipts=len(receipts), receipts_without_response=len(receipts) - len(seen),
                   unreadable_receipt_lines=unreadable, receipts_lost=lost)
    if problem is None and (lost or unreadable):
        problem = "a validation receipt was lost or is unreadable, so an attempt may be missing"
    if problem is None and not seen:
        problem = "no validation receipt with a response"
    if problem is not None:
        return {**summary, "within_allowance": "unmeasured", "reason": problem}
    # A submission starts wherever the validated hash changes; a repeat of the
    # previous hash is a recheck. A, B, A counts as three submissions.
    submissions = [r for i, r in enumerate(seen) if i == 0 or r["response_sha256"] != seen[i - 1]["response_sha256"]]
    last = submissions[-1]
    last_run = seen[next(i for i, r in enumerate(seen) if r is last):]
    accepted = any(r.get("ok") for r in last_run)
    validation = [_gap(r.get("finished_unix"), r.get("received_unix")) for r in receipts]
    calls = _calls(submissions, receipts, ready)
    summary.update(
        handoff_ready_unix=ready,
        first_composition_seconds=_gap(submissions[0].get("response_mtime_unix"), ready),
        call_seconds=calls,
        validated_attempts=len(submissions),
        distinct_responses=len({r["response_sha256"] for r in seen}),
        rechecks=len(seen) - len(submissions),
        validation_seconds=None if any(v is None for v in validation) else round(sum(validation), 3),
        accepted=accepted,
    )
    if not accepted:
        return {**summary, "within_allowance": "unmeasured", "reason": "the last validated submission was not accepted"}
    total = _gap(last.get("response_mtime_unix"), ready)
    summary["authoring_seconds"] = total
    summary["within_allowance"] = _verdict(total, calls, len(submissions))
    if summary["within_allowance"] == "unmeasured":
        summary["reason"] = "a response write time is missing, negative or implausible"
    return summary


def authoring_summary(handoff: Path, identity: Mapping[str, Any]) -> dict[str, Any]:
    """Observed host timing for one handoff; unmeasured rather than guessed. Never raises."""
    summary: dict[str, Any] = {"version": TIMING_VERSION, "notes": list(NOTES)}
    try:
        return _summarize(Path(handoff), identity if isinstance(identity, Mapping) else {}, summary)
    except Exception as exc:  # noqa: BLE001 - damaged records must never break finish
        return {**summary, "within_allowance": "unmeasured",
                "reason": f"timing records could not be read ({type(exc).__name__})"}
