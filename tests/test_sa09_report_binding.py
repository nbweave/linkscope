# -*- coding: utf-8 -*-
"""SA-09 report provenance binding and resume falsifiers.

An XLSX can be structurally valid while belonging to another run or to older
JSON inputs.  These tests exercise the binding through the normal pipeline;
the direct assertions only pin the closed internal marker vocabulary.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from linkscope.pipeline.manifest import report_binding_is_required
from linkscope.pipeline.report_binding import (
    REPORT_BINDING_NAME,
    REPORT_BINDING_VERSION,
    UPSTREAM_JSON_NAMES,
    abort_report_artifacts,
    binding_path,
    is_valid_bound_report,
)
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline import delivery
from tests.offline_ahrefs import block_sockets
from tests.test_pipeline import _run

pytestmark = pytest.mark.e2e

REPORT_NAME = "report.xlsx"
JSON_STAGES = ("collect", "classify", "analyze", "tariffs", "forecast", "plan")
HEX_0 = "0" * 64


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed(outdir: Path) -> tuple[Path, Path]:
    first = _run(outdir)
    report = outdir / REPORT_NAME
    marker = binding_path(report)
    assert first.status is not ResultStatus.FAILED
    assert first.provisional_report_path == report
    assert report.is_file()
    assert marker.is_file()
    assert is_valid_bound_report(report)
    return report, marker


def _assert_report_only_rebuilt(outdir: Path) -> None:
    result = _run(outdir)
    assert result.status is not ResultStatus.FAILED
    assert result.ran == ("report",)
    assert result.skipped == JSON_STAGES
    assert result.provisional_report_path == outdir / REPORT_NAME
    assert is_valid_bound_report(outdir / REPORT_NAME)


def _lifecycle(outdir: Path) -> dict[str, Any]:
    return _load(outdir / "run-manifest.json")["report_binding_lifecycle"]


def _declare_unbound(outdir: Path) -> None:
    """Model exactly what an authorized invalidation records in the manifest."""
    manifest_path = outdir / "run-manifest.json"
    manifest = _load(manifest_path)
    manifest["report_binding_lifecycle"]["state"] = "unbound"
    _write(manifest_path, manifest)


def _strip_lifecycle(outdir: Path) -> None:
    """Model a directory bound before the lifecycle declaration existed."""
    manifest_path = outdir / "run-manifest.json"
    manifest = _load(manifest_path)
    assert manifest.pop("report_binding_lifecycle")["state"] == "required"
    _write(manifest_path, manifest)


def _assert_requires_explicit_authority(outdir: Path) -> None:
    """A required binding may not be re-earned by an implicit report rebuild."""
    report = outdir / REPORT_NAME
    marker = outdir / REPORT_BINDING_NAME
    upstream_before = {
        name: (outdir / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }
    marker_before = marker.read_bytes() if marker.is_file() else None

    result = _run(outdir)

    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert "--force-from or a new outdir" in (result.error or "")
    assert not is_valid_bound_report(report)
    assert (marker.read_bytes() if marker.is_file() else None) == marker_before
    assert upstream_before == {
        name: (outdir / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }


def _mutate_marker(outdir: Path, mutation: Callable[[dict[str, Any]], None]) -> None:
    marker = outdir / REPORT_BINDING_NAME
    document = _load(marker)
    mutation(document)
    _write(marker, document)
    assert not is_valid_bound_report(outdir / REPORT_NAME)


def test_binding_wire_shape_is_closed_and_commits_every_input(tmp_path: Path) -> None:
    report, marker_path = _seed(tmp_path)
    marker = _load(marker_path)

    assert set(marker) == {
        "binding_version",
        "report",
        "upstream_sha256",
        "manifest",
    }
    assert marker["binding_version"] == REPORT_BINDING_VERSION == "1.0.0"
    assert set(marker["report"]) == {"name", "sha256"}
    assert marker["report"] == {
        "name": REPORT_NAME,
        "sha256": _digest(report),
    }
    assert set(marker["manifest"]) == {"fingerprint", "created_by_run_id"}
    manifest = _load(tmp_path / "run-manifest.json")
    assert marker["manifest"] == {
        "fingerprint": manifest["fingerprint"],
        "created_by_run_id": manifest["created_by_run_id"],
    }
    assert tuple(marker["upstream_sha256"]) == UPSTREAM_JSON_NAMES
    assert marker["upstream_sha256"] == {
        name: _digest(tmp_path / name) for name in UPSTREAM_JSON_NAMES
    }
    assert all(
        len(value) == 64
        and value == value.lower()
        and set(value) <= set("0123456789abcdef")
        for value in (
            marker["report"]["sha256"],
            marker["manifest"]["fingerprint"],
            *marker["upstream_sha256"].values(),
        )
    )


def test_untouched_bound_resume_skips_every_stage_byte_for_byte(
    tmp_path: Path,
) -> None:
    report, marker = _seed(tmp_path)
    before = (_digest(report), _digest(marker))

    resumed = _run(tmp_path)

    assert resumed.status is not ResultStatus.FAILED
    assert resumed.ran == ()
    assert resumed.skipped == (*JSON_STAGES, "report")
    assert (_digest(report), _digest(marker)) == before
    assert is_valid_bound_report(report)


@pytest.mark.parametrize("copy_marker", (False, True), ids=("workbook", "workbook_and_marker"))
def test_foreign_project_artifact_is_rebuilt(
    tmp_path: Path,
    copy_marker: bool,
) -> None:
    current = tmp_path / "current"
    foreign = tmp_path / "foreign"
    report, marker = _seed(current)
    # A different project identity; its workbook remains structurally valid.
    foreign_run = _run(
        foreign,
        domain="foreign.example",
        competitors=("other-a.example", "other-b.example", "other-c.example"),
    )
    foreign_report = foreign / REPORT_NAME
    foreign_marker = binding_path(foreign_report)
    assert foreign_run.status is not ResultStatus.FAILED
    assert is_valid_bound_report(foreign_report)

    shutil.copy2(foreign_report, report)
    if copy_marker:
        shutil.copy2(foreign_marker, marker)
    assert not is_valid_bound_report(report)
    if not copy_marker:
        _assert_report_only_rebuilt(current)
        return

    result = _run(current)
    assert result.status is ResultStatus.FAILED
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert result.ran == ()
    assert "--force-from or a new outdir" in (result.error or "")


def test_deleted_binding_of_required_lifecycle_fails_closed(tmp_path: Path) -> None:
    """DR-02: deleting the marker must not downgrade mismatch into a rebuild."""
    report, marker = _seed(tmp_path)
    marker.unlink()
    assert report.is_file()
    assert not is_valid_bound_report(report)

    _assert_requires_explicit_authority(tmp_path)


def test_stripped_lifecycle_declaration_fails_closed(tmp_path: Path) -> None:
    """An accepted manifest without a declaration was stripped, not inherited.

    A manifest written before the lifecycle existed carries a different
    ``code_sha256`` and is refused as a fingerprint mismatch long before resume
    classifies a marker, so absence here is corruption.
    """
    report, marker = _seed(tmp_path)
    marker.unlink()
    _strip_lifecycle(tmp_path)
    assert report.is_file()
    assert not is_valid_bound_report(report)

    _assert_requires_explicit_authority(tmp_path)


def _not_a_mapping(declaration: dict[str, Any]) -> Any:
    return ["unbound"]


def _unknown_lifecycle_version(declaration: dict[str, Any]) -> Any:
    # Reach the guard under test: a still-"required" state would be
    # refused earlier and leave this shape rule uncovered.
    declaration["state"] = "unbound"
    declaration["lifecycle_version"] = "9.9.9"
    return declaration


def _unknown_state(declaration: dict[str, Any]) -> Any:
    declaration["state"] = "probably_fine"
    return declaration


def _missing_lifecycle_key(declaration: dict[str, Any]) -> Any:
    # Reach the guard under test: a still-"required" state would be
    # refused earlier and leave this shape rule uncovered.
    declaration["state"] = "unbound"
    declaration.pop("manifest_fingerprint")
    return declaration


def _extra_lifecycle_key(declaration: dict[str, Any]) -> Any:
    # Reach the guard under test: a still-"required" state would be
    # refused earlier and leave this shape rule uncovered.
    declaration["state"] = "unbound"
    declaration["unexpected"] = True
    return declaration


def _foreign_fingerprint(declaration: dict[str, Any]) -> Any:
    declaration["state"] = "unbound"
    declaration["manifest_fingerprint"] = HEX_0
    return declaration


def _null_identity(declaration: dict[str, Any]) -> Any:
    declaration["state"] = "unbound"
    declaration["manifest_fingerprint"] = None
    declaration["created_by_run_id"] = None
    return declaration


def test_absent_manifest_identity_cannot_agree_with_a_null_declaration(
    tmp_path: Path,
) -> None:
    """Two missing values agreeing with each other is not an authorized rerun."""
    report, marker = _seed(tmp_path)
    marker.unlink()
    manifest_path = tmp_path / "run-manifest.json"
    manifest = _load(manifest_path)
    manifest["report_binding_lifecycle"] = _null_identity(
        manifest["report_binding_lifecycle"]
    )
    manifest.pop("fingerprint")
    manifest.pop("created_by_run_id")
    _write(manifest_path, manifest)

    assert not is_valid_bound_report(report)
    assert report_binding_is_required(tmp_path)


def _foreign_lineage(declaration: dict[str, Any]) -> Any:
    declaration["state"] = "unbound"
    declaration["created_by_run_id"] = "some-other-run"
    return declaration


@pytest.mark.parametrize(
    "mutation",
    (
        _not_a_mapping,
        _unknown_lifecycle_version,
        _unknown_state,
        _missing_lifecycle_key,
        _extra_lifecycle_key,
        _foreign_fingerprint,
        _foreign_lineage,
    ),
    ids=(
        "not_a_mapping",
        "unknown_lifecycle_version",
        "unknown_state",
        "missing_key",
        "extra_key",
        "foreign_fingerprint",
        "foreign_lineage",
    ),
)
def test_malformed_lifecycle_declaration_fails_closed(
    tmp_path: Path,
    mutation: Callable[[dict[str, Any]], Any],
) -> None:
    """Only a canonical, current unbound declaration may permit a rebuild."""
    report, marker = _seed(tmp_path)
    marker.unlink()
    manifest_path = tmp_path / "run-manifest.json"
    manifest = _load(manifest_path)
    manifest["report_binding_lifecycle"] = mutation(
        manifest["report_binding_lifecycle"]
    )
    _write(manifest_path, manifest)
    assert not is_valid_bound_report(report)

    _assert_requires_explicit_authority(tmp_path)


@pytest.mark.parametrize(
    "field",
    ("manifest", "report", *UPSTREAM_JSON_NAMES),
)
def test_each_wrong_digest_is_classified_by_affected_artifact(
    tmp_path: Path, field: str
) -> None:
    _seed(tmp_path)

    def corrupt(marker: dict[str, Any]) -> None:
        if field == "manifest":
            marker["manifest"]["fingerprint"] = HEX_0
        elif field == "report":
            marker["report"]["sha256"] = HEX_0
        else:
            marker["upstream_sha256"][field] = HEX_0

    _mutate_marker(tmp_path, corrupt)
    if field == "report":
        _assert_report_only_rebuilt(tmp_path)
        return

    upstream_before = {
        name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }
    result = _run(tmp_path)
    assert result.status is ResultStatus.FAILED
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert result.ran == ()
    assert "--force-from or a new outdir" in (result.error or "")
    assert upstream_before == {
        name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }


def _drop_top_key(marker: dict[str, Any]) -> None:
    marker.pop("manifest")


def _add_top_key(marker: dict[str, Any]) -> None:
    marker["unexpected"] = True


def _unknown_version(marker: dict[str, Any]) -> None:
    marker["binding_version"] = "9.9.9"


def _nonhex_digest(marker: dict[str, Any]) -> None:
    marker["report"]["sha256"] = "g" * 64


def _missing_upstream(marker: dict[str, Any]) -> None:
    marker["upstream_sha256"].pop("raw.json")


def _extra_upstream(marker: dict[str, Any]) -> None:
    marker["upstream_sha256"]["extra.json"] = HEX_0


@pytest.mark.parametrize(
    "mutation",
    (
        _drop_top_key,
        _add_top_key,
        _unknown_version,
        _nonhex_digest,
        _missing_upstream,
        _extra_upstream,
    ),
    ids=(
        "missing_top_key",
        "extra_top_key",
        "unknown_version",
        "nonhex_digest",
        "missing_upstream",
        "extra_upstream",
    ),
)
def test_noncanonical_binding_shape_fails_closed_when_required(
    tmp_path: Path,
    mutation: Callable[[dict[str, Any]], None],
) -> None:
    _seed(tmp_path)
    _mutate_marker(tmp_path, mutation)
    _assert_requires_explicit_authority(tmp_path)




@pytest.mark.parametrize(
    "payload",
    (b"{\n", b"[]\n", b"", b"not-json\n"),
    ids=("truncated", "array", "empty", "not_json"),
)
def test_malformed_binding_fails_closed_when_required(
    tmp_path: Path, payload: bytes
) -> None:
    report, marker = _seed(tmp_path)
    marker.write_bytes(payload)
    assert not is_valid_bound_report(report)

    _assert_requires_explicit_authority(tmp_path)


def test_explicit_unbound_declaration_rebuilds_only_report(tmp_path: Path) -> None:
    """The single permissive door: an authorized invalidation recorded in place."""
    report, marker = _seed(tmp_path)
    marker.write_bytes(b"not-json\n")
    _declare_unbound(tmp_path)
    assert not is_valid_bound_report(report)

    _assert_report_only_rebuilt(tmp_path)


@pytest.mark.parametrize(
    ("state", "expect_skip"),
    (
        ("report_tmp_only", False),
        ("valid_with_orphan_tmps", True),
    ),
)
def test_mixed_atomic_states_fail_closed_or_cleanup(
    tmp_path: Path,
    state: str,
    expect_skip: bool,
) -> None:
    report, marker = _seed(tmp_path)
    report_tmp = report.with_name(report.name + ".tmp")
    marker_tmp = marker.with_name(marker.name + ".tmp")
    if state == "report_tmp_only":
        report.replace(report_tmp)
    else:
        report_tmp.write_bytes(b"orphan report")
        marker_tmp.write_bytes(b"orphan binding")

    result = _run(tmp_path)

    assert result.status is not ResultStatus.FAILED
    assert is_valid_bound_report(report)
    assert not report_tmp.exists()
    assert not marker_tmp.exists()
    if expect_skip:
        assert result.ran == ()
        assert result.skipped == (*JSON_STAGES, "report")
    else:
        assert result.ran == ("report",)
        assert result.skipped == JSON_STAGES


def test_interrupted_publication_leaves_required_without_marker(
    tmp_path: Path,
) -> None:
    """The publish ordering makes a crash between the two writes fail closed."""
    report, marker = _seed(tmp_path)
    # Only the marker rename is lost; the durable requirement was written first.
    marker.replace(marker.with_name(marker.name + ".tmp"))

    _assert_requires_explicit_authority(tmp_path)
    assert report.is_file()
    # The refusal is durable: it is not consumed by the run that reported it.
    assert _lifecycle(tmp_path)["state"] == "required"
    _assert_requires_explicit_authority(tmp_path)


def test_binding_write_failure_removes_only_report_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, marker = _seed(tmp_path)
    upstream_before = {
        name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }

    def fail_binding_write(path: Path, _document: Any) -> None:
        assert path == marker
        raise OSError("simulated binding publication failure")

    monkeypatch.setattr(
        "linkscope.pipeline.report_binding.write_json_atomic",
        fail_binding_write,
    )

    result = _run(tmp_path, force_from="report")

    assert result.status is ResultStatus.FAILED
    assert "report-binding.json publication failed" in (result.error or "")
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert not report.exists()
    assert not marker.exists()
    assert upstream_before == {
        name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES
    }


def test_binding_report_hash_failure_returns_failed_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from linkscope.pipeline import report_binding

    report, marker = _seed(tmp_path)
    original_hash = report_binding._sha256_file

    def fail_report_hash(path: Path) -> str:
        if path.name == REPORT_NAME:
            raise OSError("simulated report hash failure")
        return original_hash(path)

    monkeypatch.setattr(report_binding, "_sha256_file", fail_report_hash)
    result = _run(tmp_path, force_from="report")

    assert result.status is ResultStatus.FAILED
    assert "report-binding.json publication failed" in (result.error or "")
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert not report.exists()
    assert not marker.exists()


def test_normal_resume_rejects_actual_upstream_byte_tamper(
    tmp_path: Path,
) -> None:
    report, marker = _seed(tmp_path)
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_bytes(analysis_path.read_bytes() + b"\n")
    tampered = analysis_path.read_bytes()

    result = _run(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert result.skipped == ()
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert "--force-from or a new outdir" in (result.error or "")
    assert analysis_path.read_bytes() == tampered
    assert report.is_file()
    assert marker.is_file()


def test_explicit_force_from_report_may_rebind_changed_upstream_bytes(
    tmp_path: Path,
) -> None:
    report, _marker = _seed(tmp_path)
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_bytes(analysis_path.read_bytes() + b"\n")

    result = _run(tmp_path, force_from="report")

    assert result.status is not ResultStatus.FAILED
    assert result.ran == ("report",)
    assert is_valid_bound_report(report)
    assert _load(binding_path(report))["upstream_sha256"]["analysis.json"] == _digest(
        analysis_path
    )


@pytest.mark.parametrize("stage_name", ("raw.json", "classified.json", "analysis.json"))
def test_pre_capture_stage_replacement_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_name: str,
) -> None:
    from linkscope.pipeline import runner

    original_capture = runner.capture_report_basis

    def mutate_then_capture(outdir: Path) -> Any:
        path = outdir / stage_name
        document = _load(path)
        if stage_name == "raw.json":
            document["client"]["metrics"]["backlinks"]["value"] = 987654
        elif stage_name == "classified.json":
            document["donors"][0]["confidence"] = 0.123456
        else:
            document["averages"]["backlinks"]["value"] = 987654
        _write(path, document)
        return original_capture(outdir)

    monkeypatch.setattr(runner, "capture_report_basis", mutate_then_capture)
    result = _run(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert "report inputs changed before provenance capture" in (result.error or "")
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert not (tmp_path / REPORT_NAME).exists()
    assert not (tmp_path / REPORT_BINDING_NAME).exists()


def test_forced_reference_n7_removes_stale_client_plan_and_report(
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    competitors = tuple(f"rival-{index}.example" for index in range(1, 8))

    result = _run(
        tmp_path,
        competitors=competitors,
        reference_mode=True,
        force=True,
    )

    assert result.status is not ResultStatus.FAILED
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / REPORT_NAME).exists()
    assert not (tmp_path / REPORT_BINDING_NAME).exists()
    assert result.report_path is None
    assert result.provisional_report_path is None


def test_swap_immediately_before_finish_exposes_neither_report_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = tmp_path / "current"
    foreign = tmp_path / "foreign"
    report, marker = _seed(current)
    foreign_report, _foreign_marker = _seed(foreign)
    # Make the foreign workbook structurally valid and project-distinct.
    foreign_run = _run(
        foreign,
        domain="foreign.example",
        competitors=("other-a.example", "other-b.example", "other-c.example"),
        force=True,
    )
    assert foreign_run.status is not ResultStatus.FAILED
    assert _digest(report) != _digest(foreign_report)

    from linkscope.pipeline import runner

    original_finish = runner._finish
    swapped = False

    def swap_then_finish(**kwargs: Any) -> Any:
        nonlocal swapped
        if not swapped:
            shutil.copy2(foreign_report, report)
            swapped = True
        return original_finish(**kwargs)

    monkeypatch.setattr(runner, "_finish", swap_then_finish)
    result = _run(current)

    assert swapped
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert not report.exists()
    assert not marker.exists()


def test_force_republishes_binding_then_normal_resume_skips_all(
    tmp_path: Path,
) -> None:
    report, marker = _seed(tmp_path)
    first_marker = _load(marker)

    forced = _run(tmp_path, force=True)
    assert forced.status is not ResultStatus.FAILED
    assert forced.ran == (*JSON_STAGES, "report")
    assert is_valid_bound_report(report)
    assert _load(marker)["manifest"] == first_marker["manifest"]
    assert _load(marker)["report"]["sha256"] == _digest(report)

    resumed = _run(tmp_path)
    assert resumed.ran == ()
    assert resumed.skipped == (*JSON_STAGES, "report")


@pytest.mark.parametrize("stage", ("forecast", "report"))
def test_force_from_accepts_mixed_stage_run_ids_but_rebinds_current_bytes(
    tmp_path: Path,
    stage: str,
) -> None:
    report, marker = _seed(tmp_path)
    first_run_ids = {
        name: _load(tmp_path / name)["run_id"] for name in UPSTREAM_JSON_NAMES
    }

    forced = _run(tmp_path, force_from=stage)

    assert forced.status is not ResultStatus.FAILED
    assert is_valid_bound_report(report)
    current_run_ids = {
        name: _load(tmp_path / name)["run_id"] for name in UPSTREAM_JSON_NAMES
    }
    assert set(current_run_ids.values()) != {"test-import"}
    if stage == "forecast":
        assert current_run_ids["raw.json"] == first_run_ids["raw.json"]
        assert current_run_ids["forecast.json"] != first_run_ids["forecast.json"]
        assert len(set(current_run_ids.values())) > 1
    else:
        assert current_run_ids == first_run_ids
    binding = _load(marker)
    manifest = _load(tmp_path / "run-manifest.json")
    assert binding["manifest"]["created_by_run_id"] == manifest[
        "created_by_run_id"
    ]
    assert binding["upstream_sha256"] == {
        name: _digest(tmp_path / name) for name in UPSTREAM_JSON_NAMES
    }


def test_abort_report_artifacts_cleans_publication_and_named_temps(
    tmp_path: Path,
) -> None:
    report = tmp_path / REPORT_NAME
    marker = tmp_path / REPORT_BINDING_NAME
    for path in (
        report,
        marker,
        report.with_name(report.name + ".tmp"),
        marker.with_name(marker.name + ".tmp"),
    ):
        path.write_bytes(b"candidate")

    abort_report_artifacts(report)

    assert not any(tmp_path.iterdir())


def test_completed_p0_delivery_uses_durable_predicates_not_blanket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SA-09 removes the blanket while retaining each artifact predicate."""
    report, marker = _seed(tmp_path)
    monkeypatch.setattr(delivery, "load_page_check_readiness", lambda _path: True)
    monkeypatch.setattr(delivery, "load_tariff_delivery_readiness", lambda _path: True)
    monkeypatch.setattr(
        delivery, "load_forecast_delivery_readiness", lambda _path: True
    )

    ready = delivery.evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=report,
        workbook_available=True,
    )
    assert ready.report_path == report
    assert ready.provisional_report_path is None
    assert ready.withheld_reasons == ()

    marker.unlink()
    invalid = delivery.evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=report,
        workbook_available=True,
    )
    assert invalid.report_path is None
    assert invalid.provisional_report_path is None
    assert invalid.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
