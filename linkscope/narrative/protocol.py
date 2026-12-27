# -*- coding: utf-8 -*-
"""Prepare / generate / validate / finalize narrative handoff artifacts."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Mapping

from linkscope.narrative.constants import (
    CODE_OWNED_BLOCK_CLAUSES,
    CODE_OWNED_MISSING,
    CODE_OWNED_SAMPLE,
    NARRATIVE_MAX_BLOCK_CHARS,
    EVIDENCE_NAME,
    FALLBACK_PROMPT_XML,
    GLOBAL_DEADLINE_SECONDS,
    IDENTITY_NAME,
    NARRATIVE_BUDGET_SECONDS,
    NARRATIVE_CALL_SECONDS,
    NARRATIVE_DOCUMENT_VERSION,
    NARRATIVE_MAX_ATTEMPTS,
    NARRATIVE_NAME,
    NARRATIVE_RETRY_PAUSE_SECONDS,
    PROMPT_NAME,
    PROMPT_VERSION,
    PROVIDER_MODELS,
    RESPONSE_NAME,
    RESPONSE_SCHEMA_VERSION,
    SCHEMA_NAME,
    USAGE_NAME,
    VALIDATION_NAME,
)
from linkscope.narrative.errors import (
    HostResponseMissing,
    NarrativeDeadlineExceeded,
    NarrativeError,
    NarrativeProviderDisabled,
    NarrativeValidationError,
    StaleNarrativeError,
)
from linkscope.narrative.evidence import anchor_plan_text, build_evidence_packet, facts_by_id, plan_anchor_sha256
from linkscope.narrative.io import (
    RESPONSE_SCHEMA_PATH,
    SKILL_PROMPT_PATH,
    canonical_json_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
    write_bytes_atomic,
    write_json_atomic,
)
from linkscope.narrative.providers import (
    DisabledLiveProvider,
    FakeNarrativeProvider,
    HostAgentProvider,
)
from linkscope.narrative.validate import validate_narrative_response
from linkscope.narrative import timing
from linkscope.pipeline._run_start import (
    RUN_START_NAME,
    RunStartError,
    _valid_start,
    read_run_start,
    require_run_start,
    run_start_matches,
    write_run_start,
)
from linkscope.pipeline.time_policy import remaining_deadline as _remaining_deadline

Clock = Callable[[], float]
_HOST_READER_GENERATE = HostAgentProvider.generate


def _advisory_host_authoring(identity: Mapping[str, Any], adapter: object) -> bool:
    """Only the unchanged canonical local reader receives advisory timing.

    An injected subclass or a class/instance override can perform generation,
    so its calls retain operational limits regardless of its HOST ancestry.
    """
    return (
        identity.get("clock_version") == "2.0.0"
        and type(adapter) is HostAgentProvider
        and getattr(adapter.generate, "__func__", None) is _HOST_READER_GENERATE
    )


class _BoundIdentity(dict[str, Any]):
    """Process-local evidence of a checked clock; never a persisted trust flag."""

    def __init__(self, identity: Mapping[str, Any], handoff: Path) -> None:
        super().__init__(identity)
        self.handoff = handoff


def _identity_clock(identity: Mapping[str, Any]) -> dict[str, Any]:
    # Old finite handoffs predate clock_version. Absence never admits null.
    version = identity.get("clock_version", "1.0.0")
    start = {"version": version, **{
        name: identity.get(name) for name in ("invocation_id", "started_unix", "deadline_unix")
    }}
    if any(name not in identity for name in ("invocation_id", "started_unix", "deadline_unix")) or not _valid_start(start):
        raise StaleNarrativeError("handoff invocation clock is malformed")
    expected_duration = None if start["deadline_unix"] is None else GLOBAL_DEADLINE_SECONDS
    if "duration_seconds" not in identity or isinstance(identity["duration_seconds"], bool) or identity["duration_seconds"] != expected_duration:
        raise StaleNarrativeError("handoff invocation duration does not match its clock")
    return start


def _plain_location(path: Path) -> Path:
    """Resolve lexical absolute locations only after rejecting symlink traversal."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    if any(part.is_symlink() or part.is_junction() for part in (*reversed(absolute.parents), absolute)):
        raise StaleNarrativeError("run-start binding must not traverse symlinks or junctions")
    return Path(os.path.abspath(absolute))


def _binding_paths(handoff: Path, binding: Any) -> tuple[Path, Path]:
    if not isinstance(binding, dict) or set(binding) != {"root_relative_path", "record_relative_path", "sha256"}:
        raise StaleNarrativeError("run-start binding is malformed")
    root_text, record_text = binding["root_relative_path"], binding["record_relative_path"]
    _assert_normalized_relative_paths(root_text, record_text)
    root_parts = PurePosixPath(root_text).parts
    record_parts = PurePosixPath(record_text).parts
    if root_text != "." and (not root_parts or any(part != ".." for part in root_parts)):
        raise StaleNarrativeError("run-start binding root must be a handoff ancestor")
    if not record_parts or any(part in {".", ".."} for part in record_parts) or record_parts[-1] != RUN_START_NAME:
        raise StaleNarrativeError("run-start binding must name the admitted run-start.json")
    digest = binding["sha256"]
    if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise StaleNarrativeError("run-start binding hash is malformed")
    handoff_dir = _plain_location(handoff)
    root = handoff_dir
    for _ in root_parts:
        root = root.parent
    if root_text == ".":
        root = handoff_dir
    if root == root.parent:
        raise StaleNarrativeError("run-start binding cannot admit a filesystem root")
    record = _plain_location(root.joinpath(*record_parts))
    common = Path(os.path.commonpath((handoff_dir, record.parent)))
    if common != root:
        raise StaleNarrativeError("run-start binding root does not match the admitted locations")
    return root, record


def _assert_normalized_relative_paths(root_text: Any, record_text: Any) -> None:
    """Validate the binding paths in their persisted root-then-record order."""
    for value in (root_text, record_text):
        if not isinstance(value, str) or not value or "\\" in value or PureWindowsPath(value).drive or PurePosixPath(value).is_absolute():
            raise StaleNarrativeError("run-start binding requires normalized relative paths")
        if PurePosixPath(value).as_posix() != value:
            raise StaleNarrativeError("run-start binding requires normalized relative paths")


def _make_run_binding(outdir: Path, handoff: Path) -> dict[str, str]:
    out_dir, handoff_dir = _plain_location(outdir), _plain_location(handoff)
    root = Path(os.path.commonpath((out_dir, handoff_dir)))
    binding = {
        "root_relative_path": Path(os.path.relpath(root, handoff_dir)).as_posix(),
        "record_relative_path": (out_dir / RUN_START_NAME).relative_to(root).as_posix(),
        "sha256": sha256_file(out_dir / RUN_START_NAME),
    }
    _binding_paths(handoff_dir, binding)
    return binding


def _assert_bound_clock(identity: _BoundIdentity) -> Path:
    _, record = _binding_paths(identity.handoff, identity.get("run_start_binding"))
    try:
        data = record.read_bytes()
        start = json.loads(data)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StaleNarrativeError("bound run-start.json is missing or unreadable") from exc
    if sha256_bytes(data) != identity["run_start_binding"]["sha256"]:
        raise StaleNarrativeError("handoff invocation: bound run-start.json bytes changed")
    if not _valid_start(start) or start != _identity_clock(identity):
        raise StaleNarrativeError("handoff invocation does not match bound run-start.json")
    return record


def remaining_deadline(identity: Mapping[str, Any], *, now: float | None = None) -> float:
    """Keep finite legacy arithmetic; null requires the bound handoff loader.

    A raw deserialized v2 identity alone cannot certify its persisted clock.
    Internal consumers obtain the process-local binding from _load_identity.
    """
    expiry = identity.get("deadline_unix")
    if expiry is None:
        _identity_clock(identity)
        if not isinstance(identity, _BoundIdentity):
            raise StaleNarrativeError("unbounded handoff clock requires a validated run-start binding")
        _assert_bound_clock(identity)
    elif "deadline_unix" not in identity:
        raise StaleNarrativeError("handoff invocation clock is missing its expiry")
    try:
        return _remaining_deadline(expiry, now=now)
    except ValueError as exc:
        raise StaleNarrativeError(str(exc)) from exc


def _now(clock: Clock | None) -> float:
    return float(clock() if clock is not None else time.time())


def _run_anchor(outdir: Path, explicit: float | None) -> dict[str, Any]:
    """Use the actual persisted invocation, never stage completion timestamps.

    Explicit starts remain available to injected/offline API callers. They
    initialize a missing record only; an existing record always wins. The CLI
    has no explicit-start flag and must first run the canonical pipeline.
    """
    try:
        start = read_run_start(outdir)
        if start is not None:
            return start
        if explicit is None:
            return require_run_start(outdir)
        return write_run_start(outdir, explicit)
    except (RunStartError, OSError) as exc:
        raise NarrativeError(str(exc)) from exc


def _assert_run_anchor(outdir: Path, identity: Mapping[str, Any]) -> None:
    expected = _identity_clock(identity)
    try:
        start = require_run_start(outdir)
    except RunStartError as exc:
        raise StaleNarrativeError(str(exc)) from exc
    if not run_start_matches(start, identity) or start != expected:
        raise StaleNarrativeError(
            "handoff invocation does not match run-start.json; a fresh rebuild "
            "requires a new handoff, not a refreshed old response"
        )
    if isinstance(identity, _BoundIdentity) and _assert_bound_clock(identity).parent != _plain_location(outdir):
        raise StaleNarrativeError("handoff invocation binding names another output directory")


def _prompt_bytes() -> bytes:
    if SKILL_PROMPT_PATH.is_file():
        return SKILL_PROMPT_PATH.read_bytes()
    return FALLBACK_PROMPT_XML.encode("utf-8")


def _schema_bytes() -> bytes:
    if not RESPONSE_SCHEMA_PATH.is_file():
        raise NarrativeError(f"missing response schema {RESPONSE_SCHEMA_PATH}")
    return RESPONSE_SCHEMA_PATH.read_bytes()


def _load_stage(outdir: Path, name: str) -> dict[str, Any]:
    path = outdir / name
    if not path.is_file():
        raise NarrativeError(f"missing stage document {path}")
    payload = load_json(path)
    if not isinstance(payload, dict):
        raise NarrativeError(f"stage document must be an object: {path}")
    return payload


def _empty_usage(identity: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "attempts": 0,
        "elapsed_seconds": 0.0,
        "provider": identity.get("provider"),
        "model": identity.get("model"),
    }


def _load_usage(handoff: Path) -> dict[str, Any]:
    path = handoff / USAGE_NAME
    if not path.is_file():
        return {}
    payload = load_json(path)
    return payload if isinstance(payload, dict) else {}


def _budget_remaining(
    identity: Mapping[str, Any], usage: Mapping[str, Any], now: float
) -> float:
    global_left = remaining_deadline(identity, now=now)
    elapsed = float(usage.get("elapsed_seconds") or 0.0)
    budget_left = max(0.0, float(NARRATIVE_BUDGET_SECONDS) - elapsed)
    call_left = min(budget_left, float(NARRATIVE_CALL_SECONDS))
    return max(0.0, min(global_left, call_left))


def _assert_hashes(handoff: Path, identity: Mapping[str, Any]) -> None:
    checks = (
        (EVIDENCE_NAME, "evidence_sha256"),
        (PROMPT_NAME, "prompt_sha256"),
        (SCHEMA_NAME, "schema_sha256"),
    )
    for filename, field in checks:
        path = handoff / filename
        if not path.is_file():
            raise StaleNarrativeError(f"missing handoff file {filename}")
        if sha256_file(path) != identity.get(field):
            raise StaleNarrativeError(f"stale {field}")


def _load_identity(handoff: Path) -> dict[str, Any]:
    path = handoff / IDENTITY_NAME
    if not path.is_file():
        raise NarrativeError(f"missing {IDENTITY_NAME}")
    payload = load_json(path)
    if not isinstance(payload, dict):
        raise NarrativeError("identity.json must be an object")
    _identity_clock(payload)
    if payload.get("clock_version") == "2.0.0" or "run_start_binding" in payload:
        bound = _BoundIdentity(payload, handoff)
        _assert_bound_clock(bound)
        return bound
    return payload


def resolve_provider(provider: str | object) -> object:
    if not isinstance(provider, str):
        return provider
    if provider == "fake":
        return FakeNarrativeProvider()
    if provider == "host":
        return HostAgentProvider()
    if provider == "disabled":
        return DisabledLiveProvider()
    raise NarrativeError(f"unknown narrative provider {provider!r}")


def _append_sentence(text: str, sentence: str) -> str:
    body = text.rstrip()
    if not body:
        return sentence
    return f"{body} {sentence}"


def _conditional_risk_clauses(packet: Mapping[str, Any]) -> tuple[str, ...]:
    availabilities = {
        str(fact.get("availability")) for fact in facts_by_id(packet).values()
    }
    extra: list[str] = []
    if availabilities & {"missing", "unavailable"}:
        extra.append(CODE_OWNED_MISSING)
    if "sample" in availabilities:
        extra.append(CODE_OWNED_SAMPLE)
    return tuple(extra)


def _apply_code_owned_clauses(
    blocks: dict[str, str],
    packet: Mapping[str, Any],
    anchor_sentence: str | None = None,
) -> dict[str, str]:
    """Append the mandatory sentences editorial prose may never erase."""
    if anchor_sentence and "recommendations" in blocks:
        blocks["recommendations"] = _append_sentence(str(blocks["recommendations"] or ""), anchor_sentence)
        if len(blocks["recommendations"]) > NARRATIVE_MAX_BLOCK_CHARS:
            raise NarrativeValidationError(
                f"block recommendations exceeds {NARRATIVE_MAX_BLOCK_CHARS} characters after the anchor sentence"
            )
    for name, clauses in CODE_OWNED_BLOCK_CLAUSES.items():
        if name not in blocks:
            continue
        text = str(blocks.get(name) or "")
        for sentence in clauses:
            text = _append_sentence(text, sentence)
        if name == "risk":
            for sentence in _conditional_risk_clauses(packet):
                text = _append_sentence(text, sentence)
        if len(text) > NARRATIVE_MAX_BLOCK_CHARS:
            raise NarrativeValidationError(
                f"block {name} exceeds {NARRATIVE_MAX_BLOCK_CHARS} characters "
                "after code-owned clauses"
            )
        blocks[name] = text
    return blocks


def _pause(seconds: float, clock: Clock | None) -> None:
    if seconds <= 0:
        return
    if clock is None:
        time.sleep(seconds)


def _write_validation(
    handoff: Path,
    *,
    ok: bool,
    reasons: list[str],
    attempts: int,
    result: Mapping[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"ok": ok, "reasons": reasons, "attempts": attempts}
    if result is not None:
        payload["blocks"] = result.get("blocks")
        payload["fact_ids_used"] = result.get("fact_ids_used")
        payload["run_id"] = result.get("run_id")
        payload["evidence_sha256"] = result.get("evidence_sha256")
        payload["prompt_sha256"] = result.get("prompt_sha256")
        payload["schema_sha256"] = result.get("schema_sha256")
    write_json_atomic(handoff / VALIDATION_NAME, payload)


def _require_time(
    identity: Mapping[str, Any],
    usage: Mapping[str, Any],
    now: float,
    *,
    late: bool = False,
    host_authoring: bool = False,
) -> None:
    remaining = (remaining_deadline(identity, now=now) if host_authoring
                 else _budget_remaining(identity, usage, now))
    if late or remaining <= 0:
        raise NarrativeDeadlineExceeded(
            "narrative deadline exceeded before accepting output"
        )


def _require_global_time(identity: Mapping[str, Any], clock: Clock | None) -> None:
    """Late validation or finalization is refused; the clock is never reset."""
    if remaining_deadline(identity, now=_now(clock)) <= 0:
        raise NarrativeDeadlineExceeded(
            "narrative deadline exceeded before accepting output"
        )


def _record_attempt(
    handoff: Path,
    identity: Mapping[str, Any],
    usage: dict[str, Any],
    adapter: object,
    started: float,
    finished: float,
) -> None:
    usage["attempts"] = int(usage.get("attempts") or 0) + 1
    usage["elapsed_seconds"] = float(usage.get("elapsed_seconds") or 0.0) + max(
        0.0, finished - started
    )
    usage["provider"] = identity.get("provider")
    usage["model"] = getattr(adapter, "model", identity.get("model"))
    write_json_atomic(handoff / USAGE_NAME, usage)


def _repair_or_raise(
    handoff: Path,
    identity: Mapping[str, Any],
    usage: dict[str, Any],
    error: Exception,
    clock: Clock | None,
    *,
    host_authoring: bool = False,
) -> None:
    attempts = int(usage.get("attempts") or 0)
    if attempts >= NARRATIVE_MAX_ATTEMPTS:
        raise error
    pause = min(
        float(NARRATIVE_RETRY_PAUSE_SECONDS),
        remaining_deadline(identity, now=_now(clock)),
    )
    leftover = max(
        0.0, float(NARRATIVE_BUDGET_SECONDS) - float(usage.get("elapsed_seconds") or 0.0)
    )
    if not host_authoring:
        pause = min(pause, leftover)
    if pause <= 0:
        raise NarrativeDeadlineExceeded("no time left for narrative repair") from error
    _pause(pause, clock)
    usage["elapsed_seconds"] = float(usage.get("elapsed_seconds") or 0.0) + pause
    write_json_atomic(handoff / USAGE_NAME, usage)


def _call_provider(
    adapter: object,
    packet: Mapping[str, Any],
    identity: Mapping[str, Any],
    handoff: Path,
    response_path: Path | str | None,
) -> Mapping[str, Any]:
    response = adapter.generate(  # type: ignore[attr-defined]
        packet,
        identity,
        handoff=handoff,
        response_path=response_path,
    )
    if not isinstance(response, Mapping):
        raise NarrativeValidationError("provider response must be an object")
    return response


def _attempt_generate(
    handoff: Path,
    identity: Mapping[str, Any],
    packet: Mapping[str, Any],
    usage: dict[str, Any],
    adapter: object,
    response_path: Path | str | None,
    clock: Clock | None,
) -> Path:
    # HOST reads local, already authored bytes. Fresh HOST timing is advisory;
    # an adapter that performs generation retains its bounded call allowance.
    host_authoring = _advisory_host_authoring(identity, adapter)
    started = _now(clock)
    _require_time(identity, usage, started, host_authoring=host_authoring)
    try:
        response = _call_provider(adapter, packet, identity, handoff, response_path)
    except (HostResponseMissing, NarrativeProviderDisabled):
        # Waiting for a host file / an inactive adapter is not model generation.
        raise
    except BaseException:
        # A refused/failed/cancelled attempt still consumes the shared budget.
        _record_attempt(handoff, identity, usage, adapter, started, _now(clock))
        raise
    finished = _now(clock)
    _record_attempt(handoff, identity, usage, adapter, started, finished)
    over_call = (finished - started) > float(NARRATIVE_CALL_SECONDS)
    _require_time(
        identity,
        usage,
        finished,
        late=bool(getattr(adapter, "late", False) or over_call) and not host_authoring,
        host_authoring=host_authoring,
    )
    write_json_atomic(handoff / RESPONSE_NAME, dict(response))
    try:
        result = validate_narrative_response(response, packet, identity=identity)
    except NarrativeValidationError as exc:
        _write_validation(
            handoff,
            ok=False,
            reasons=[str(exc)],
            attempts=int(usage["attempts"]),
        )
        raise
    _require_global_time(identity, clock)
    _write_validation(
        handoff,
        ok=True,
        reasons=[],
        attempts=int(usage["attempts"]),
        result=result,
    )
    return handoff / RESPONSE_NAME


def _first_identity(
    run_id: str,
    provider: str,
    evidence_sha: str,
    prompt_sha: str,
    schema_sha: str,
    start: Mapping[str, Any],
    plan_anchor_sha: str,
) -> dict[str, Any]:
    return {
        "plan_anchor_sha256": plan_anchor_sha,
        "run_id": run_id,
        "invocation_id": start["invocation_id"],
        "started_unix": start["started_unix"],
        "deadline_source": "run_start_record",
        "deadline_unix": start["deadline_unix"],
        "clock_version": start["version"],
        "duration_seconds": None if start["deadline_unix"] is None else GLOBAL_DEADLINE_SECONDS,
        "evidence_sha256": evidence_sha,
        "prompt_sha256": prompt_sha,
        "prompt_version": PROMPT_VERSION,
        "schema_sha256": schema_sha,
        "schema_version": RESPONSE_SCHEMA_VERSION,
        "provider": provider,
        "model": PROVIDER_MODELS[provider],
    }


def _stage_bindings(out_dir: Path, run_id: str) -> tuple[str, str, Mapping[str, Any]]:
    """The evidence hash and anchor digest the current stage files give, as prepare computes
    them, and the plan they were computed from."""
    plan = _load_stage(out_dir, "plan.json")
    packet = build_evidence_packet(
        _load_stage(out_dir, "analysis.json"),
        _load_stage(out_dir, "tariffs.json"),
        _load_stage(out_dir, "forecast.json"),
        plan,
        run_id=run_id,
    )
    return sha256_bytes(canonical_json_bytes(packet)), plan_anchor_sha256(plan), plan


def prepare_handoff(
    outdir: Path | str,
    handoff: Path | str,
    *,
    run_id: str,
    provider: str,
    run_started_unix: float | None = None,
    clock: Clock | None = None,
) -> Path:
    """Write identity once. Existing clocks cannot be restarted by prepare.

    ``clock`` stamps the write-once authoring start record; prepare does not
    accept output or enforce expiry. Generate/validate/finalize enforce the
    persisted versioned clock. Fresh clocks have no global expiry.
    """
    out_dir = _plain_location(Path(outdir))
    handoff_dir = _plain_location(Path(handoff))
    handoff_dir.mkdir(parents=True, exist_ok=True)
    analysis = _load_stage(out_dir, "analysis.json")
    tariffs = _load_stage(out_dir, "tariffs.json")
    forecast = _load_stage(out_dir, "forecast.json")
    plan = _load_stage(out_dir, "plan.json")
    resolved_run = run_id or str(analysis.get("run_id") or "")
    if not resolved_run:
        raise NarrativeError("run_id is required")
    if provider not in PROVIDER_MODELS:
        raise NarrativeError(f"unknown narrative provider {provider!r}")
    packet = build_evidence_packet(
        analysis, tariffs, forecast, plan, run_id=resolved_run
    )
    evidence_bytes = canonical_json_bytes(packet)
    prompt_bytes = _prompt_bytes()
    schema_bytes = _schema_bytes()
    evidence_sha = sha256_bytes(evidence_bytes)
    prompt_sha = sha256_bytes(prompt_bytes)
    schema_sha = sha256_bytes(schema_bytes)
    anchor_sha = plan_anchor_sha256(plan)
    identity_path = handoff_dir / IDENTITY_NAME
    if identity_path.is_file():
        identity = _load_identity(handoff_dir)
        expected = {
            "run_id": resolved_run,
            "evidence_sha256": evidence_sha,
            "prompt_sha256": prompt_sha,
            "schema_sha256": schema_sha,
            "provider": provider,
            "model": PROVIDER_MODELS[provider],
            # A handoff from before this binding has no value here and is stale.
            "plan_anchor_sha256": anchor_sha,
        }
        for field, value in expected.items():
            if identity.get(field) != value:
                raise StaleNarrativeError(f"stale {field} on prepare")
        _assert_run_anchor(out_dir, identity)
        _assert_hashes(handoff_dir, identity)
        created = False
    else:
        start = _run_anchor(out_dir, run_started_unix)
        identity = _first_identity(
            resolved_run, provider, evidence_sha, prompt_sha, schema_sha, start, anchor_sha
        )
        identity["run_start_binding"] = _make_run_binding(out_dir, handoff_dir)
        bound = _BoundIdentity(identity, handoff_dir)
        _assert_bound_clock(bound)
        _assert_run_anchor(out_dir, bound)
        write_json_atomic(identity_path, identity)
        if not (handoff_dir / USAGE_NAME).is_file():
            write_json_atomic(handoff_dir / USAGE_NAME, _empty_usage(identity))
        created = True
    if created:
        write_bytes_atomic(handoff_dir / EVIDENCE_NAME, evidence_bytes)
        write_bytes_atomic(handoff_dir / PROMPT_NAME, prompt_bytes)
        write_bytes_atomic(handoff_dir / SCHEMA_NAME, schema_bytes)
    if provider == "host" and created:
        # Stamped only when the identity is first created, so an older handoff
        # never gets a late start; write-once, so nothing restamps it.
        timing.record_authoring_start(handoff_dir, identity, now=_now(clock))
    return handoff_dir


def generate_handoff(
    handoff: Path | str,
    *,
    provider: str | object,
    response_path: Path | str | None = None,
    clock: Clock | None = None,
) -> Path:
    """Produce response.json within the shared adapter attempt/time budget."""
    handoff_dir = Path(handoff)
    identity = _load_identity(handoff_dir)
    _assert_hashes(handoff_dir, identity)
    packet = load_json(handoff_dir / EVIDENCE_NAME)
    if not isinstance(packet, dict):
        raise NarrativeError("evidence.json must be an object")
    usage = _load_usage(handoff_dir) or _empty_usage(identity)
    adapter = resolve_provider(provider)
    last_error: Exception | None = None
    while int(usage.get("attempts") or 0) < NARRATIVE_MAX_ATTEMPTS:
        try:
            return _attempt_generate(
                handoff_dir, identity, packet, usage, adapter, response_path, clock
            )
        except (HostResponseMissing, NarrativeProviderDisabled, NarrativeDeadlineExceeded):
            raise
        except NarrativeError as exc:
            last_error = exc
            _repair_or_raise(
                handoff_dir, identity, usage, exc, clock,
                host_authoring=_advisory_host_authoring(identity, adapter),
            )
    if last_error is not None:
        raise last_error
    raise NarrativeError("narrative generate produced no response")


def validate_handoff(handoff: Path | str, *, clock: Clock | None = None) -> Path:
    """Validate response.json and append a timing receipt for every outcome."""
    handoff_dir = Path(handoff)
    identity = _load_identity(handoff_dir)
    received = _now(clock)
    # One read: the receipt and the validation see the same bytes.
    response_bytes, response_sha, response_mtime = timing.observe_response(handoff_dir, RESPONSE_NAME)
    try:
        path = _validate_handoff(handoff_dir, identity, clock, response_bytes)
    except Exception as exc:
        timing.append_receipt(
            handoff_dir, identity, received_unix=received, finished_unix=_now(clock),
            response_sha256=response_sha, response_mtime_unix=response_mtime,
            ok=False, reasons=[type(exc).__name__, str(exc)],
        )
        raise
    timing.append_receipt(
        handoff_dir, identity, received_unix=received, finished_unix=_now(clock),
        response_sha256=response_sha, response_mtime_unix=response_mtime, ok=True, reasons=[],
    )
    return path


def _validate_handoff(
    handoff_dir: Path, identity: Mapping[str, Any], clock: Clock | None, response_bytes: bytes | None
) -> Path:
    _assert_hashes(handoff_dir, identity)
    _require_global_time(identity, clock)
    response_path = handoff_dir / RESPONSE_NAME
    if response_bytes is None:
        raise HostResponseMissing("response.json is missing")
    packet = load_json(handoff_dir / EVIDENCE_NAME)
    try:
        response = json.loads(response_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise NarrativeError(f"cannot read JSON {response_path}: {exc}") from exc
    usage = _load_usage(handoff_dir)
    attempts = int(usage.get("attempts") or 1)
    try:
        result = validate_narrative_response(response, packet, identity=identity)
    except NarrativeValidationError as exc:
        _write_validation(handoff_dir, ok=False, reasons=[str(exc)], attempts=attempts)
        raise
    _require_global_time(identity, clock)
    _write_validation(handoff_dir, ok=True, reasons=[], attempts=attempts, result=result)
    return handoff_dir / VALIDATION_NAME


def finalize_handoff(
    outdir: Path | str,
    handoff: Path | str,
    *,
    clock: Clock | None = None,
) -> Path:
    """Write narrative.json into its invocation. Never edit report.xlsx."""
    out_dir = Path(outdir)
    handoff_dir = Path(handoff)
    identity = _load_identity(handoff_dir)
    _assert_hashes(handoff_dir, identity)
    _assert_run_anchor(out_dir, identity)
    _require_global_time(identity, clock)
    # The stage files may have changed after prepare (a new plan, other anchors):
    # a narrative bound to the old evidence or anchors is never published here.
    evidence_sha, anchor_sha, stage_plan = _stage_bindings(out_dir, str(identity.get("run_id") or ""))
    if evidence_sha != identity.get("evidence_sha256") or anchor_sha != identity.get("plan_anchor_sha256"):
        raise StaleNarrativeError("stale evidence or plan anchors on finalize: the stage files changed after prepare")
    validation_path = handoff_dir / VALIDATION_NAME
    if not validation_path.is_file():
        raise NarrativeValidationError("validation.json is missing")
    validation = load_json(validation_path)
    if not isinstance(validation, Mapping) or validation.get("ok") is not True:
        raise NarrativeValidationError("narrative validation is not successful")
    packet = load_json(handoff_dir / EVIDENCE_NAME)
    response = load_json(handoff_dir / RESPONSE_NAME)
    result = validate_narrative_response(response, packet, identity=identity)
    # The same plan whose digest was just checked, never a second read.
    anchor_sentence = anchor_plan_text(stage_plan)
    blocks = _apply_code_owned_clauses(dict(result["blocks"]), packet, anchor_sentence)
    _require_global_time(identity, clock)
    _assert_run_anchor(out_dir, identity)
    document = {
        "document_version": NARRATIVE_DOCUMENT_VERSION,
        "run_id": identity.get("run_id"),
        "evidence_sha256": identity.get("evidence_sha256"),
        "prompt_sha256": identity.get("prompt_sha256"),
        "schema_sha256": identity.get("schema_sha256"),
        "provider": identity.get("provider"),
        "model": identity.get("model"),
        "blocks": blocks,
    }
    handoff_path = handoff_dir / NARRATIVE_NAME
    published = out_dir / NARRATIVE_NAME
    write_json_atomic(handoff_path, document)
    if published.resolve() != handoff_path.resolve():
        write_json_atomic(published, document)
    return published
