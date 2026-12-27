# -*- coding: utf-8 -*-
"""Closed provenance marker for a resumable ``report.xlsx``.

The workbook is the only non-JSON stage artifact, so its structural XLSX
postconditions cannot prove that it was rendered from the JSON documents that
are currently beside it.  ``report-binding.json`` is published atomically
*after* the workbook and commits to those exact bytes and to the accepted run
manifest.  It is an internal resume/delivery guard, not a published schema.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from linkscope.pipeline._binding_lifecycle import (
    BindingLifecycle as _BindingLifecycle,
    CheckpointState as _CheckpointState,
)
from linkscope.pipeline.io import (
    is_valid_report_xlsx,
    is_valid_stage_json,
    load_json,
    write_json_atomic,
)
# Same-name aliases preserve the existing imported compatibility attributes.
from linkscope.pipeline.manifest import (
    MANIFEST_NAME,
    BindingLifecycleError,
    _read_binding_lifecycle,
    clear_report_binding_lifecycle,
    declare_report_binding_required,
    report_binding_checkpoint_is_declared,
    report_binding_checkpoint_is_fresh as report_binding_checkpoint_is_fresh,
    report_binding_is_required as report_binding_is_required,
    seal_report_binding_checkpoint,
    sealed_report_binding_checkpoint_upstream as sealed_report_binding_checkpoint_upstream,
    verify_stored_manifest_identity,
)

REPORT_BINDING_NAME = "report-binding.json"
REPORT_BINDING_VERSION = "1.0.0"
REPORT_NAME = "report.xlsx"
NARRATIVE_DOCUMENT_NAME = "narrative.json"
NARRATIVE_MARKER_FIELDS: tuple[str, ...] = (
    "schema_version",
    "prompt_version",
    "evidence_sha256",
    "narrative_sha256",
    "provider",
    "model",
)
UPSTREAM_JSON_NAMES: tuple[str, ...] = (
    "raw.json",
    "classified.json",
    "analysis.json",
    "tariffs.json",
    "forecast.json",
    "plan.json",
)
_UPSTREAM_STAGE_BY_NAME = {
    "raw.json": "collect",
    "classified.json": "classify",
    "analysis.json": "analyze",
    "tariffs.json": "tariffs",
    "forecast.json": "forecast",
    "plan.json": "plan",
}
_SHA256_LENGTH = 64


class ReportBindingError(RuntimeError):
    """The report provenance basis is absent, invalid or changed."""


class ReportBindingState(str, Enum):
    """Resume decision for the saved workbook and its provenance marker."""

    VALID = "valid"
    REBUILD_REPORT = "rebuild_report"
    PROVENANCE_MISMATCH = "provenance_mismatch"


@dataclass(frozen=True)
class ReportBindingBasis:
    """Immutable manifest and upstream-byte identity captured before render."""

    manifest_fingerprint: str
    manifest_created_by_run_id: str
    upstream_sha256: tuple[tuple[str, str], ...]


def binding_path(report_path: Path) -> Path:
    """Return the fixed sibling commit-marker path for ``report.xlsx``."""
    return report_path.parent / REPORT_BINDING_NAME


def invalidate_report_binding(
    report_path: Path,
    *,
    allow_rebind: bool = False,
) -> None:
    """Remove marker authority, granting rebind only to an explicit caller.

    Ordinary cleanup keeps the lifecycle ``required`` so marker loss cannot
    authorize changed upstream bytes.  Only an explicit force/force-from path
    may set ``allow_rebind`` and durably enter the permissive ``unbound`` state.
    The unbind is recorded before marker deletion; a failed lifecycle write
    therefore remains strict.
    """
    if allow_rebind:
        clear_report_binding_lifecycle(report_path.parent)
    marker = binding_path(report_path)
    marker.unlink(missing_ok=True)
    marker.with_name(marker.name + ".tmp").unlink(missing_ok=True)


def abort_report_artifacts(report_path: Path) -> None:
    """Remove a report publication, its marker and their named temp files."""
    report_path.unlink(missing_ok=True)
    report_path.with_name(report_path.name + ".tmp").unlink(missing_ok=True)
    invalidate_report_binding(report_path)


def capture_report_basis(outdir: Path) -> ReportBindingBasis:
    """Capture a verified manifest and all six upstream JSON byte hashes."""
    manifest = _load_mapping(outdir / MANIFEST_NAME)
    if not verify_stored_manifest_identity(manifest):
        raise ReportBindingError("run-manifest.json identity is invalid")
    fingerprint = manifest.get("fingerprint")
    created_by = manifest.get("created_by_run_id")
    if not _is_sha256(fingerprint):
        raise ReportBindingError("run-manifest.json fingerprint is invalid")
    if not isinstance(created_by, str) or not created_by:
        raise ReportBindingError("run-manifest.json lineage is missing")

    upstream: list[tuple[str, str]] = []
    for name in UPSTREAM_JSON_NAMES:
        path = outdir / name
        # Parse once as a closed guard against binding arbitrary bytes under a
        # JSON stage filename. Stage-specific semantics remain owned by resume.
        _load_mapping(path)
        try:
            digest = _sha256_file(path)
        except OSError as exc:
            raise ReportBindingError(f"{name} cannot be hashed") from exc
        upstream.append((name, digest))
    return ReportBindingBasis(
        manifest_fingerprint=fingerprint,
        manifest_created_by_run_id=created_by,
        upstream_sha256=tuple(upstream),
    )


def publish_report_binding(
    report_path: Path,
    basis: ReportBindingBasis,
    narrative: Mapping[str, Any] | None = None,
) -> Path:
    """Verify the pre-render basis and atomically publish the marker last."""
    if report_path.name != REPORT_NAME or not report_path.is_file():
        raise ReportBindingError("report.xlsx is missing after publication")
    if capture_report_basis(report_path.parent) != basis:
        raise ReportBindingError("report provenance changed during rendering")

    destination = binding_path(report_path)
    try:
        # Durable first, marker second.  A publication that dies in between
        # must leave a fail-closed required state, never a permissive one.
        declare_report_binding_required(report_path.parent)
        report_digest = _sha256_file(report_path)
        upstream = dict(basis.upstream_sha256)
        marker: dict[str, Any] = {
            "binding_version": REPORT_BINDING_VERSION,
            "report": {
                "name": REPORT_NAME,
                "sha256": report_digest,
            },
            "upstream_sha256": upstream,
            "manifest": {
                "fingerprint": basis.manifest_fingerprint,
                "created_by_run_id": basis.manifest_created_by_run_id,
            },
        }
        if narrative is not None:
            marker["narrative"] = dict(narrative)
        write_json_atomic(destination, marker)
    except (OSError, BindingLifecycleError) as exc:
        _cleanup_marker_publication(destination)
        raise ReportBindingError(
            "report-binding.json publication failed"
        ) from exc
    if not _binding_matches_current_files(report_path, marker):
        destination.unlink(missing_ok=True)
        raise ReportBindingError("published report binding failed verification")
    return destination


def is_valid_bound_report(report_path: Path) -> bool:
    """Fail closed unless workbook, marker, manifest and upstream bytes agree."""
    return classify_report_binding(report_path) is ReportBindingState.VALID


def report_artifact_matches_marker(report_path: Path) -> bool:
    """Return whether the saved workbook is the one committed by its marker.

    This deliberately ignores current manifest and upstream bytes.  It answers
    only whether an implicit upstream repair still has a valid previously
    accepted report bundle worth preserving until replacement succeeds.
    """
    if report_path.name != REPORT_NAME or not report_path.is_file():
        return False
    try:
        marker = _load_mapping(binding_path(report_path))
    except ReportBindingError:
        return False
    if not _canonical_marker_shape(marker) or not is_valid_report_xlsx(report_path):
        return False
    try:
        return _sha256_file(report_path) == marker["report"]["sha256"]
    except OSError:
        return False


def prepare_report_resume(
    report_path: Path,
    *,
    allow_rebind: bool,
) -> bool:
    """Apply the binding preflight and report whether an old bundle is safe.

    Explicit force authority enters the durable unbound state.  Ordinary
    resume may repair invalid upstream stages while retaining the last valid
    report bundle, but it may not adopt valid-looking changed business data.
    """
    if allow_rebind:
        invalidate_report_binding(report_path, allow_rebind=True)
        return False
    if classify_report_binding(report_path) is not ReportBindingState.PROVENANCE_MISMATCH:
        return False
    if not provenance_mismatch_is_repairable(report_path):
        raise ReportBindingError(
            "report provenance does not match the accepted manifest or upstream "
            "JSON; use explicit --force-from or a new outdir"
        )
    return report_artifact_matches_marker(report_path)


def classify_report_binding(report_path: Path) -> ReportBindingState:
    """Classify whether resume may skip, rebuild only XLSX, or must stop.

    A missing or malformed marker is read against the manifest lifecycle.  In a
    directory that never declared a binding it has no provenance claim and
    permits rebuilding only the workbook from already accepted stage files; in
    a directory whose manifest still requires one it is exactly as strong a
    signal as a wrong digest, because deleting or corrupting the marker would
    otherwise convert a mismatch into a permissive rebuild.  Once a marker has
    the canonical wire shape, a manifest or upstream-byte mismatch is evidence
    that those accepted inputs changed behind resume's back; normal resume must
    not bless them by silently issuing a new marker.
    """
    if report_path.name != REPORT_NAME:
        return ReportBindingState.REBUILD_REPORT
    marker_path = binding_path(report_path)
    try:
        marker = _load_mapping(marker_path)
    except (OSError, json.JSONDecodeError, ReportBindingError):
        return _unusable_marker_state(report_path.parent)
    if not _canonical_marker_shape(marker):
        return _unusable_marker_state(report_path.parent)
    if not _marker_provenance_matches_current_files(report_path, marker):
        return ReportBindingState.PROVENANCE_MISMATCH
    if not is_valid_report_xlsx(report_path):
        return ReportBindingState.REBUILD_REPORT
    try:
        if _sha256_file(report_path) != marker["report"]["sha256"]:
            return ReportBindingState.REBUILD_REPORT
    except OSError:
        return ReportBindingState.REBUILD_REPORT
    return ReportBindingState.VALID


def _unusable_marker_state(outdir: Path) -> ReportBindingState:
    """Classify an absent or noncanonical marker against the manifest state.

    An intact fresh sentinel permits progressive, never-forced builds. An
    explicitly invalidated binding owes a checkpoint: only an exact, sealed
    match against the current six upstream files may rebuild without force.
    Lifecycle and checkpoint are interpreted from the same manifest read. The
    seal keeps an authorized partial rerun's durable unbound interval from
    silently absorbing bytes written outside that authorized run.
    """
    lifecycle = _read_binding_lifecycle(outdir)
    if lifecycle.required:
        return ReportBindingState.PROVENANCE_MISMATCH
    if _checkpoint_permits_rebuild(outdir, lifecycle):
        return ReportBindingState.REBUILD_REPORT
    return ReportBindingState.PROVENANCE_MISMATCH


def _checkpoint_permits_rebuild(outdir: Path, lifecycle: _BindingLifecycle) -> bool:
    if lifecycle.checkpoint is _CheckpointState.FRESH:
        return True
    upstream = lifecycle.upstream_sha256
    if upstream is None or set(upstream) != set(UPSTREAM_JSON_NAMES):
        return False
    for name in UPSTREAM_JSON_NAMES:
        expected = upstream.get(name)
        if not _is_sha256(expected):
            return False
        try:
            if _sha256_file(outdir / name) != expected:
                return False
        except OSError:
            return False
    return True


def seal_pending_report_binding_checkpoint(outdir: Path) -> None:
    """Seal a pending checkpoint with the bytes a clean invocation leaves.

    No-op unless a pending checkpoint is currently owed for this manifest
    identity. Called at the tail of any invocation that completed without
    error and did not itself publish the report, so a later ordinary resume
    can prove nothing upstream changed since this exact moment.
    """
    if not report_binding_checkpoint_is_declared(outdir):
        return
    try:
        basis = capture_report_basis(outdir)
    except ReportBindingError:
        # Upstream is incomplete or unreadable right now; leave the
        # checkpoint pending so a later resume still fails closed instead of
        # sealing a basis that was never actually accepted.
        return
    seal_report_binding_checkpoint(outdir, dict(basis.upstream_sha256))


def provenance_mismatch_is_repairable(report_path: Path) -> bool:
    """Allow normal repair only when every changed upstream is invalid.

    A structurally valid changed stage may contain altered business values and
    therefore needs explicit force-from authority. A truncated file or a file
    copied from another stage cannot be resumed as that stage; the existing
    dependency planner can safely regenerate it from the earliest invalid node.
    Manifest identity changes are never repaired implicitly.
    """
    try:
        marker = _load_mapping(binding_path(report_path))
    except ReportBindingError:
        return False
    if not _canonical_marker_shape(marker):
        return False
    try:
        manifest = _load_mapping(report_path.parent / MANIFEST_NAME)
    except ReportBindingError:
        return False
    manifest_ref = marker["manifest"]
    if (
        not verify_stored_manifest_identity(manifest)
        or manifest_ref.get("fingerprint") != manifest.get("fingerprint")
        or manifest_ref.get("created_by_run_id")
        != manifest.get("created_by_run_id")
    ):
        return False

    changed: list[tuple[Path, str]] = []
    upstream = marker["upstream_sha256"]
    for name, stage in _UPSTREAM_STAGE_BY_NAME.items():
        path = report_path.parent / name
        try:
            matches = _sha256_file(path) == upstream.get(name)
        except OSError:
            matches = False
        if not matches:
            changed.append((path, stage))
    return bool(changed) and all(
        not is_valid_stage_json(path, stage) for path, stage in changed
    )


def _binding_matches_current_files(
    report_path: Path,
    marker: Mapping[str, Any],
) -> bool:
    if not _canonical_marker_shape(marker):
        return False
    if not _marker_provenance_matches_current_files(report_path, marker):
        return False
    try:
        return _sha256_file(report_path) == marker["report"]["sha256"]
    except OSError:
        return False


def _canonical_narrative_identity(payload: Any) -> bool:
    if not isinstance(payload, Mapping) or set(payload) != set(NARRATIVE_MARKER_FIELDS):
        return False
    for key in ("schema_version", "prompt_version", "provider", "model"):
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            return False
    return _is_sha256(payload.get("evidence_sha256")) and _is_sha256(
        payload.get("narrative_sha256")
    )


def _canonical_marker_shape(marker: Mapping[str, Any]) -> bool:
    allowed = {"binding_version", "report", "upstream_sha256", "manifest"}
    keys = set(marker)
    if keys != allowed and keys != allowed | {"narrative"}:
        return False
    if "narrative" in marker and not _canonical_narrative_identity(marker.get("narrative")):
        return False
    if marker.get("binding_version") != REPORT_BINDING_VERSION:
        return False

    report = marker.get("report")
    if not isinstance(report, Mapping) or set(report) != {"name", "sha256"}:
        return False
    report_hash = report.get("sha256")
    if report.get("name") != REPORT_NAME or not _is_sha256(report_hash):
        return False

    manifest_ref = marker.get("manifest")
    if not isinstance(manifest_ref, Mapping) or set(manifest_ref) != {
        "fingerprint",
        "created_by_run_id",
    }:
        return False
    if not _is_sha256(manifest_ref.get("fingerprint")):
        return False
    created_by = manifest_ref.get("created_by_run_id")
    if not isinstance(created_by, str) or not created_by:
        return False

    upstream = marker.get("upstream_sha256")
    if not isinstance(upstream, Mapping) or set(upstream) != set(
        UPSTREAM_JSON_NAMES
    ):
        return False
    return all(_is_sha256(upstream.get(name)) for name in UPSTREAM_JSON_NAMES)


def _marker_provenance_matches_current_files(
    report_path: Path,
    marker: Mapping[str, Any],
) -> bool:
    manifest_ref = marker["manifest"]
    upstream = marker["upstream_sha256"]
    try:
        manifest = _load_mapping(report_path.parent / MANIFEST_NAME)
    except ReportBindingError:
        return False
    if not verify_stored_manifest_identity(manifest):
        return False
    if manifest_ref.get("fingerprint") != manifest.get("fingerprint"):
        return False
    if manifest_ref.get("created_by_run_id") != manifest.get("created_by_run_id"):
        return False
    for name in UPSTREAM_JSON_NAMES:
        expected = upstream.get(name)
        try:
            if _sha256_file(report_path.parent / name) != expected:
                return False
        except OSError:
            return False
    return _narrative_sidecar_matches(report_path.parent, marker.get("narrative"))


def _narrative_sidecar_matches(outdir: Path, narrative: Any) -> bool:
    if not isinstance(narrative, Mapping):
        return True
    expected = narrative.get("narrative_sha256")
    try:
        return _sha256_file(outdir / NARRATIVE_DOCUMENT_NAME) == expected
    except OSError:
        return False


def _cleanup_marker_publication(destination: Path) -> None:
    """Best-effort cleanup without masking the original publication error."""
    for path in (destination, destination.with_name(destination.name + ".tmp")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _load_mapping(path: Path) -> dict[str, Any]:
    try:
        value = load_json(path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReportBindingError(f"{path.name} is unreadable") from exc
    if not isinstance(value, dict):
        raise ReportBindingError(f"{path.name} is not a JSON object")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == _SHA256_LENGTH
        and all(character in "0123456789abcdef" for character in value)
    )
