# -*- coding: utf-8 -*-
"""Lifecycle facade, durable transitions and markerless replay boundaries.

Synthetic upstream mappings are sufficient for a checkpoint: this does not
replace the complete stage/workbook validators or the SA-09 integration tests.
"""

from __future__ import annotations

import hashlib
import json
import socket
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline import manifest as manifests
from linkscope.pipeline import report_binding as reports


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("lifecycle tests must not open sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def _hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _identity() -> dict[str, Any]:
    settings = {"forecast": {"achievable_mode": "if"}}
    hashes = {key: _hash(key) for key in manifests.MANIFEST_HASH_KEYS}
    hashes["settings_sha256"] = _hash(settings)
    return {
        "manifest_version": "1.0.0",
        "fingerprint": _hash({"manifest_version": "1.0.0", "run_mode": "client", **hashes}),
        "created_by_run_id": "synthetic-lifecycle-run",
        "run_mode": "client",
        "input": {"settings": settings},
        "hashes": hashes,
        "unrelated_metadata": {"preserve": [1, 2, 3]},
    }


def _load(outdir: Path) -> dict[str, Any]:
    return json.loads((outdir / manifests.MANIFEST_NAME).read_text(encoding="utf-8"))


def _save(outdir: Path, document: dict[str, Any]) -> None:
    manifests.write_json_atomic(outdir / manifests.MANIFEST_NAME, document)


def _seed(outdir: Path) -> None:
    manifests.ensure_run_manifest(outdir, _identity(), force=False)
    for name in reports.UPSTREAM_JSON_NAMES:
        (outdir / name).write_text(json.dumps({"synthetic_stage": name}) + "\n", encoding="utf-8")


def _sealed(outdir: Path) -> None:
    _seed(outdir)
    manifests.clear_report_binding_lifecycle(outdir)
    reports.seal_pending_report_binding_checkpoint(outdir)
    assert _load(outdir)["report_binding_checkpoint"]["sealed"] is True


def test_lifecycle_transition_round_trip_preserves_manifest_identity(tmp_path: Path) -> None:
    _seed(tmp_path)
    initial = _load(tmp_path)
    assert manifests.report_binding_checkpoint_is_fresh(tmp_path)
    assert manifests.report_binding_checkpoint_is_declared(tmp_path)
    assert not manifests.report_binding_is_required(tmp_path)
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.REBUILD_REPORT

    manifests.declare_report_binding_required(tmp_path)
    assert manifests.report_binding_is_required(tmp_path)
    assert manifests.report_binding_checkpoint_is_fresh(tmp_path)
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.PROVENANCE_MISMATCH

    manifests.clear_report_binding_lifecycle(tmp_path)
    pending = _load(tmp_path)
    assert pending["report_binding_lifecycle"]["state"] == "unbound"
    assert pending["report_binding_checkpoint"]["sealed"] is False
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) is None
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.PROVENANCE_MISMATCH

    reports.seal_pending_report_binding_checkpoint(tmp_path)
    upstream = manifests.sealed_report_binding_checkpoint_upstream(tmp_path)
    assert upstream == {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in reports.UPSTREAM_JSON_NAMES
    }
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.REBUILD_REPORT
    assert not reports.is_valid_bound_report(tmp_path / "report.xlsx")

    manifests.declare_report_binding_required(tmp_path)
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) == upstream
    manifests.clear_report_binding_lifecycle(tmp_path)
    assert _load(tmp_path)["report_binding_checkpoint"]["sealed"] is False
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) is None
    final = _load(tmp_path)
    for key in _identity():
        assert final[key] == initial[key]
    assert manifests.verify_stored_manifest_identity(final)


def test_markerless_sealed_decision_reads_and_verifies_manifest_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sealed(tmp_path)
    reads: list[Path] = []
    verifications: list[dict[str, Any]] = []
    load = manifests.load_json
    verify = manifests.verify_stored_manifest_identity

    def counted_load(path: Path) -> Any:
        reads.append(path)
        return load(path)

    def counted_verify(document: dict[str, Any]) -> bool:
        verifications.append(document)
        return verify(document)

    monkeypatch.setattr(manifests, "load_json", counted_load)
    monkeypatch.setattr(manifests, "verify_stored_manifest_identity", counted_verify)
    result = reports.classify_report_binding(tmp_path / "report.xlsx")
    assert result is reports.ReportBindingState.REBUILD_REPORT
    assert reads == [tmp_path / manifests.MANIFEST_NAME]
    assert len(verifications) == 1


@pytest.mark.parametrize("name", reports.UPSTREAM_JSON_NAMES)
@pytest.mark.parametrize("mutation", ["changed", "missing"])
def test_sealed_rebuild_still_checks_every_upstream_byte(
    tmp_path: Path, name: str, mutation: str,
) -> None:
    _sealed(tmp_path)
    path = tmp_path / name
    if mutation == "missing":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b" ")  # Still the same JSON value.
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.PROVENANCE_MISMATCH


@pytest.mark.parametrize("checkpoint", [None, False, 0, {}, "fresh"])
def test_declared_accessor_remains_an_existence_query(
    tmp_path: Path, checkpoint: Any,
) -> None:
    # Even an invalid identity must retain the legacy existence-only result.
    _save(tmp_path, {"report_binding_checkpoint": checkpoint})
    assert manifests.report_binding_checkpoint_is_declared(tmp_path) is (checkpoint is not None)
    assert manifests.report_binding_is_required(tmp_path)
    assert not manifests.report_binding_checkpoint_is_fresh(tmp_path)
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) is None


@pytest.mark.parametrize("upstream", [{}, {"raw.json": "bad"}, {"unexpected.json": "a" * 64}])
def test_loose_sealed_accessor_is_not_rebuild_authority(tmp_path: Path, upstream: Any) -> None:
    _sealed(tmp_path)
    document = _load(tmp_path)
    document["report_binding_checkpoint"]["upstream_sha256"] = upstream
    _save(tmp_path, document)
    observed = manifests.sealed_report_binding_checkpoint_upstream(tmp_path)
    assert isinstance(observed, dict)
    assert observed == upstream
    observed["caller_change"] = "does-not-mutate-persistence"
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) == upstream
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.PROVENANCE_MISMATCH


@pytest.mark.parametrize("wire", ["fresh", True, 0, 1, None, "false"])
def test_only_exact_pending_boolean_may_be_sealed(tmp_path: Path, wire: Any) -> None:
    _seed(tmp_path)
    document = _load(tmp_path)
    document["report_binding_checkpoint"]["sealed"] = wire
    _save(tmp_path, document)
    before = (tmp_path / manifests.MANIFEST_NAME).read_bytes()
    manifests.seal_report_binding_checkpoint(tmp_path, {"raw.json": "a" * 64})
    assert (tmp_path / manifests.MANIFEST_NAME).read_bytes() == before


@pytest.mark.parametrize("field", ["manifest_fingerprint", "created_by_run_id", "checkpoint_version"])
def test_pending_checkpoint_with_foreign_identity_cannot_be_sealed(
    tmp_path: Path, field: str,
) -> None:
    _seed(tmp_path)
    manifests.clear_report_binding_lifecycle(tmp_path)
    document = _load(tmp_path)
    document["report_binding_checkpoint"][field] = "foreign"
    _save(tmp_path, document)
    before = (tmp_path / manifests.MANIFEST_NAME).read_bytes()
    manifests.seal_report_binding_checkpoint(tmp_path, {"raw.json": "a" * 64})
    assert (tmp_path / manifests.MANIFEST_NAME).read_bytes() == before


def test_pending_seal_does_not_depend_on_lifecycle_state(tmp_path: Path) -> None:
    _seed(tmp_path)
    manifests.clear_report_binding_lifecycle(tmp_path)
    manifests.declare_report_binding_required(tmp_path)
    reports.seal_pending_report_binding_checkpoint(tmp_path)
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) is not None
    # A seal cannot override a required marker, even in this transitional pair.
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.PROVENANCE_MISMATCH


def test_unbind_and_pending_checkpoint_share_one_atomic_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sealed(tmp_path)
    writes: list[dict[str, Any]] = []
    write = manifests.write_json_atomic

    def observed_write(path: Path, document: dict[str, Any]) -> None:
        writes.append(deepcopy(document))
        write(path, document)

    monkeypatch.setattr(manifests, "write_json_atomic", observed_write)
    manifests.clear_report_binding_lifecycle(tmp_path)
    assert len(writes) == 1
    assert writes[0]["report_binding_lifecycle"]["state"] == "unbound"
    assert writes[0]["report_binding_checkpoint"]["sealed"] is False
    assert writes[0]["report_binding_checkpoint"]["upstream_sha256"] is None
    assert writes[0]["unrelated_metadata"] == _identity()["unrelated_metadata"]


@pytest.mark.parametrize("operation", ["require", "unbind", "seal"])
def test_write_failure_retains_existing_bytes_and_error_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    _seed(tmp_path)
    manifests.clear_report_binding_lifecycle(tmp_path)
    before = (tmp_path / manifests.MANIFEST_NAME).read_bytes()

    def fail_write(*args: Any, **kwargs: Any) -> None:
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(manifests, "write_json_atomic", fail_write)
    if operation == "require":
        with pytest.raises(manifests.BindingLifecycleError, match="lifecycle write failed") as error:
            manifests.declare_report_binding_required(tmp_path)
        assert isinstance(error.value.__cause__, OSError)
    elif operation == "unbind":
        manifests.clear_report_binding_lifecycle(tmp_path)
    else:
        manifests.seal_report_binding_checkpoint(tmp_path, {"raw.json": "a" * 64})
    assert (tmp_path / manifests.MANIFEST_NAME).read_bytes() == before


@pytest.mark.parametrize("payload", [b"{", b"[]", b"null", b"\xff", None])
def test_missing_or_unreadable_manifest_fails_closed(tmp_path: Path, payload: bytes | None) -> None:
    if payload is not None:
        (tmp_path / manifests.MANIFEST_NAME).write_bytes(payload)
    assert manifests.report_binding_is_required(tmp_path)
    assert not manifests.report_binding_checkpoint_is_fresh(tmp_path)
    assert not manifests.report_binding_checkpoint_is_declared(tmp_path)
    assert manifests.sealed_report_binding_checkpoint_upstream(tmp_path) is None
    assert reports.classify_report_binding(tmp_path / "report.xlsx") is reports.ReportBindingState.PROVENANCE_MISMATCH
    with pytest.raises(manifests.BindingLifecycleError, match="cannot record"):
        manifests.declare_report_binding_required(tmp_path)
    manifests.clear_report_binding_lifecycle(tmp_path)
    manifests.seal_report_binding_checkpoint(tmp_path, {})


def test_compatibility_exports_are_preserved() -> None:
    assert reports.report_binding_is_required is manifests.report_binding_is_required
    assert reports.report_binding_checkpoint_is_fresh is manifests.report_binding_checkpoint_is_fresh
    assert reports.sealed_report_binding_checkpoint_upstream is manifests.sealed_report_binding_checkpoint_upstream
    assert tuple(state.value for state in reports.ReportBindingState) == (
        "valid", "rebuild_report", "provenance_mismatch",
    )
