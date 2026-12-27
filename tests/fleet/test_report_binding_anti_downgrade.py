# -*- coding: utf-8 -*-
"""DR-02: the report-binding lifecycle may not be downgraded by file removal.

A modern bound run records ``report_binding_lifecycle`` in the accepted run
manifest.  Deleting or corrupting ``report-binding.json`` afterwards used to
turn a provenance mismatch into a permissive report-only rebuild, which adopted
stage-valid changed upstream bytes without any explicit force.  These tests pin
the closed state machine: a required binding fails closed, an explicitly
unbound directory still completes, and each lifecycle transition is proven
load-bearing by removing it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from linkscope.pipeline import manifest as manifest_module
from linkscope.pipeline import report_binding
from linkscope.pipeline import steps as steps_module
from linkscope.pipeline.io import is_valid_stage_json
from linkscope.pipeline.manifest import MANIFEST_NAME, REPORT_BINDING_LIFECYCLE_KEY
from linkscope.pipeline.report_binding import (
    REPORT_BINDING_NAME,
    REPORT_NAME,
    UPSTREAM_JSON_NAMES,
    is_valid_bound_report,
)
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.pipeline.status import ResultStatus
from linkscope.reporting.errors import ReportError
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets
from tests.test_pipeline import CLIENT, RIVALS3, _settings

pytestmark = pytest.mark.e2e

FORCE_REQUIRED = "--force-from or a new outdir"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _pipeline(outdir: Path, **kwargs: Any) -> PipelineResult:
    """Run exactly as production does: no test-only manifest is ever seeded."""
    return run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=outdir,
        source=FixtureSource(),
        **kwargs,
    )


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _lifecycle(outdir: Path) -> dict[str, Any] | None:
    return _load(outdir / MANIFEST_NAME).get(REPORT_BINDING_LIFECYCLE_KEY)


def _seed_bound(outdir: Path) -> tuple[Path, Path]:
    result = _pipeline(outdir)
    report = outdir / REPORT_NAME
    marker = outdir / REPORT_BINDING_NAME
    assert result.status is not ResultStatus.FAILED, result.error
    assert is_valid_bound_report(report)
    assert _lifecycle(outdir)["state"] == "required"
    return report, marker


def _tamper_upstream(outdir: Path) -> bytes:
    """Change a report-visible business value while staying stage-valid."""
    path = outdir / "analysis.json"
    document = _load(path)
    document["averages"]["backlinks"]["value"] = 987654
    _write(path, document)
    assert is_valid_stage_json(path, "analyze")
    return path.read_bytes()


# --- marker corruption matrix ----------------------------------------------

def _delete(marker: Path) -> None:
    marker.unlink()


def _truncate(marker: Path) -> None:
    marker.write_bytes(b"{\n")


def _empty(marker: Path) -> None:
    marker.write_bytes(b"")


def _array(marker: Path) -> None:
    marker.write_bytes(b"[]\n")


def _unknown_version(marker: Path) -> None:
    document = _load(marker)
    document["binding_version"] = "9.9.9"
    _write(marker, document)


def _missing_key(marker: Path) -> None:
    document = _load(marker)
    document.pop("upstream_sha256")
    _write(marker, document)


def _extra_key(marker: Path) -> None:
    document = _load(marker)
    document["unexpected"] = True
    _write(marker, document)


@pytest.mark.parametrize(
    "corrupt",
    (_delete, _truncate, _empty, _array, _unknown_version, _missing_key, _extra_key),
    ids=(
        "deleted",
        "truncated",
        "empty",
        "array",
        "unknown_version",
        "missing_key",
        "extra_key",
    ),
)
def test_tampered_upstream_with_unusable_marker_fails_closed(
    tmp_path: Path,
    corrupt: Callable[[Path], None],
) -> None:
    """The DR-02 counterexample, once per way of losing the marker."""
    report, marker = _seed_bound(tmp_path)
    workbook_before = report.read_bytes()
    tampered = _tamper_upstream(tmp_path)
    corrupt(marker)
    marker_before = marker.read_bytes() if marker.is_file() else None

    result = _pipeline(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert FORCE_REQUIRED in (result.error or "")
    assert result.report_path is None
    assert result.provisional_report_path is None
    # Nothing was adopted, republished or rewritten on the tampered basis.
    assert (marker.read_bytes() if marker.is_file() else None) == marker_before
    assert (tmp_path / "analysis.json").read_bytes() == tampered
    assert report.read_bytes() == workbook_before
    assert _lifecycle(tmp_path)["state"] == "required"


def test_deleted_marker_alone_still_requires_explicit_authority(
    tmp_path: Path,
) -> None:
    """Fail-closed does not depend on proving that a tamper also happened."""
    report, marker = _seed_bound(tmp_path)
    marker.unlink()

    blocked = _pipeline(tmp_path)
    assert blocked.status is ResultStatus.FAILED
    assert FORCE_REQUIRED in (blocked.error or "")

    adopted = _pipeline(tmp_path, force_from="report")
    assert adopted.status is not ResultStatus.FAILED
    assert adopted.ran == ("report",)
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"


def test_workbook_only_corruption_rebuilds_report_with_intact_provenance(
    tmp_path: Path,
) -> None:
    """A required binding still permits the repair it was designed to permit."""
    report, marker = _seed_bound(tmp_path)
    upstream_before = {
        name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }
    report.write_bytes(b"not an xlsx")

    result = _pipeline(tmp_path)

    assert result.status is not ResultStatus.FAILED
    assert result.ran == ("report",)
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"
    assert upstream_before == {
        name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }


def test_partial_rerun_stopping_before_report_unbinds_and_rebinds_later(
    tmp_path: Path,
) -> None:
    """force_from=forecast + stop_after=plan is a legitimate markerless state."""
    report, marker = _seed_bound(tmp_path)

    partial = _pipeline(tmp_path, force_from="forecast", stop_after="plan")

    assert partial.status is not ResultStatus.FAILED
    assert partial.ran == ("forecast", "plan")
    assert not marker.exists()
    # Explicitly unbound, not merely markerless.
    assert _lifecycle(tmp_path)["state"] == "unbound"

    completed = _pipeline(tmp_path)

    assert completed.status is not ResultStatus.FAILED
    assert completed.ran == ("report",)
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"
    assert _load(marker)["upstream_sha256"] == {
        name: _digest(tmp_path / name) for name in UPSTREAM_JSON_NAMES
    }


def test_invalidation_records_unbound_before_the_marker_disappears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash ordering: no window leaves required with a deleted marker."""
    report, marker = _seed_bound(tmp_path)
    observed: list[tuple[str, bool]] = []
    original_unlink = Path.unlink

    def watched_unlink(self: Path, **kwargs: Any) -> None:
        if self.name == REPORT_BINDING_NAME:
            observed.append((_lifecycle(tmp_path)["state"], self.exists()))
        original_unlink(self, **kwargs)

    monkeypatch.setattr(Path, "unlink", watched_unlink)
    report_binding.invalidate_report_binding(report, allow_rebind=True)

    assert observed and observed[0] == ("unbound", True)
    assert not marker.exists()


def test_publication_records_required_before_the_marker_appears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash ordering: no window publishes a marker that was never required."""
    report, marker = _seed_bound(tmp_path)
    report_binding.invalidate_report_binding(report, allow_rebind=True)
    basis = report_binding.capture_report_basis(tmp_path)
    observed: list[str | None] = []
    original_write = report_binding.write_json_atomic

    def watched_write(path: Path, document: Any) -> None:
        if path.name == REPORT_BINDING_NAME:
            declaration = _lifecycle(tmp_path)
            observed.append(None if declaration is None else declaration["state"])
        original_write(path, document)

    monkeypatch.setattr(report_binding, "write_json_atomic", watched_write)
    report_binding.publish_report_binding(report, basis)

    assert observed == ["required"]
    assert is_valid_bound_report(report)


# --- each transition must be load-bearing ----------------------------------

def _downgrade_is_reachable(outdir: Path) -> bool:
    """True when a deleted marker still yields a silent report-only rebuild.

    The lifecycle state is deliberately not asserted while seeding: a mutant
    that never records ``required`` must be allowed to reach the second run.
    """
    seeded = _pipeline(outdir)
    marker = outdir / REPORT_BINDING_NAME
    assert seeded.status is not ResultStatus.FAILED, seeded.error
    assert marker.is_file()
    _tamper_upstream(outdir)
    marker.unlink()
    result = _pipeline(outdir)
    return result.status is not ResultStatus.FAILED and marker.is_file()


def test_removing_the_required_check_reopens_the_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_lifecycle = report_binding._read_binding_lifecycle

    def without_required_check(outdir: Path) -> Any:
        # Remove only the required bit; retain the real identity/checkpoint
        # interpretation. The compatibility accessor no longer drives replay.
        return replace(read_lifecycle(outdir), required=False)

    monkeypatch.setattr(
        report_binding, "_read_binding_lifecycle", without_required_check
    )
    assert _downgrade_is_reachable(tmp_path)


def test_removing_the_publish_transition_reopens_the_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        report_binding, "declare_report_binding_required", lambda _outdir: None
    )
    assert _downgrade_is_reachable(tmp_path)


def test_removing_the_unbind_transition_blocks_a_legitimate_partial_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the durable unbind, an authorized partial rerun cannot complete."""
    _seed_bound(tmp_path)
    monkeypatch.setattr(
        report_binding, "clear_report_binding_lifecycle", lambda _outdir: None
    )

    partial = _pipeline(tmp_path, force_from="forecast", stop_after="plan")
    assert partial.status is not ResultStatus.FAILED
    assert _lifecycle(tmp_path)["state"] == "required"

    monkeypatch.undo()
    blocked = _pipeline(tmp_path)
    assert blocked.status is ResultStatus.FAILED
    assert FORCE_REQUIRED in (blocked.error or "")


def test_implicit_repair_interruption_never_creates_permissive_unbound_state(
    tmp_path: Path,
) -> None:
    """Automatic repair keeps the last accepted marker until re-publication."""
    report, marker = _seed_bound(tmp_path)
    marker_before = marker.read_bytes()
    (tmp_path / "analysis.json").write_bytes(b"{\n")

    repaired = _pipeline(tmp_path, stop_after="plan")

    assert repaired.status is not ResultStatus.FAILED
    assert _lifecycle(tmp_path)["state"] == "required"
    assert marker.read_bytes() == marker_before
    _tamper_upstream(tmp_path)

    blocked = _pipeline(tmp_path)

    assert blocked.status is ResultStatus.FAILED
    assert blocked.ran == ()
    assert FORCE_REQUIRED in (blocked.error or "")
    assert marker.read_bytes() == marker_before
    assert report.is_file()


def test_pre_replacement_report_failure_preserves_last_bound_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed temp build cannot consume the last accepted report evidence."""
    report, marker = _seed_bound(tmp_path)
    report_before = report.read_bytes()
    marker_before = marker.read_bytes()
    (tmp_path / "analysis.json").write_bytes(b"{\n")

    def fail_before_replace(*_args: Any, **_kwargs: Any) -> Path:
        raise ReportError("injected pre-replacement report failure")

    monkeypatch.setattr(
        steps_module,
        "build_workbook_with_diagnostics",
        fail_before_replace,
    )

    failed = _pipeline(tmp_path)

    assert failed.status is ResultStatus.FAILED
    assert "injected pre-replacement report failure" in (failed.error or "")
    assert report.read_bytes() == report_before
    assert marker.read_bytes() == marker_before
    assert _lifecycle(tmp_path)["state"] == "required"


def test_invalid_report_is_not_preserved_during_implicit_upstream_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a valid previously bound workbook may survive a failed repair."""
    report, marker = _seed_bound(tmp_path)
    report.write_bytes(b"not an xlsx")
    (tmp_path / "analysis.json").write_bytes(b"{\n")

    def fail_before_replace(*_args: Any, **_kwargs: Any) -> Path:
        raise ReportError("injected combined-corruption rebuild failure")

    monkeypatch.setattr(
        steps_module,
        "build_workbook_with_diagnostics",
        fail_before_replace,
    )

    failed = _pipeline(tmp_path)

    assert failed.status is ResultStatus.FAILED
    assert "injected combined-corruption rebuild failure" in (failed.error or "")
    assert not report.exists()
    assert not marker.exists()
    assert _lifecycle(tmp_path)["state"] == "required"


def test_lifecycle_declaration_stays_out_of_the_manifest_fingerprint(
    tmp_path: Path,
) -> None:
    """Internal metadata only: identity, fingerprint and acceptance are stable."""
    _seed_bound(tmp_path)
    stored = _load(tmp_path / MANIFEST_NAME)
    declaration = stored.pop(REPORT_BINDING_LIFECYCLE_KEY)

    assert declaration["manifest_fingerprint"] == stored["fingerprint"]
    assert declaration["created_by_run_id"] == stored["created_by_run_id"]
    # The fingerprint payload is unchanged by the declaration's presence.
    assert manifest_module.verify_stored_manifest_identity(stored)
    assert manifest_module.verify_stored_manifest_identity(
        _load(tmp_path / MANIFEST_NAME)
    )
    rebuilt = manifest_module.build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source=FixtureSource(),
        settings=parse_pipeline_settings(_settings()),
        page_checks=None,
        reference_mode=False,
        run_id=stored["created_by_run_id"],
    )
    assert REPORT_BINDING_LIFECYCLE_KEY not in rebuilt
    assert rebuilt["fingerprint"] == stored["fingerprint"]


def test_zero_stage_source_failure_does_not_unbind_the_report(
    tmp_path: Path,
) -> None:
    """A launch that runs nothing may not downgrade the binding lifecycle.

    An explicit force is rebind authority, but it is spent only by a run that
    can actually rebuild.  When required source construction fails before the
    first stage, the marker, the workbook and the checkpoint sentinel must
    survive untouched; otherwise a no-op launch silently costs the directory
    its progressive-rebuild state.
    """
    report, marker = _seed_bound(tmp_path)
    report_before = report.read_bytes()
    marker_before = marker.read_bytes()

    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source="ahrefs",
        force=True,
    )

    assert result.status is ResultStatus.FAILED
    assert "AHREFS_API_KEY" in (result.error or "")
    assert result.ran == ()
    assert marker.is_file()
    assert marker.read_bytes() == marker_before
    assert report.read_bytes() == report_before
    checkpoint = _load(tmp_path / MANIFEST_NAME)[
        manifest_module.REPORT_BINDING_CHECKPOINT_KEY
    ]
    assert checkpoint["sealed"] == manifest_module.CHECKPOINT_FRESH
    assert manifest_module.report_binding_checkpoint_is_fresh(tmp_path)
