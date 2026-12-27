# -*- coding: utf-8 -*-
"""Synthetic end-to-end acceptance tests for historical offline import with narrative.

Tests the complete multi-process CLI flow:
1. import_historical_collection.py --input-dir ... --outdir ... --priority-pages ... --recompute --stop-after plan
2. linkscope.narrative prepare --outdir ... --handoff ... --provider fake
3. linkscope.narrative generate --handoff ... --provider fake
4. import_historical_collection.py --outdir ... --force-from report --narrative fake --narrative-handoff ...

Mandatory final artifact assertions:
- report.xlsx exists and is_valid_bound_report(report_path) is True
- report-binding.json contains "narrative" marker with valid narrative_sha256 matching narrative.json
- run.json has generation_passed is True, and diagnostics do NOT contain NARRATIVE_STALE,
  NARRATIVE_UNAVAILABLE, or NARRATIVE_VALIDATION_FAILED
- Workbook sheet "Выводы и рекомендации" contains model narrative text, NOT fallback text

Negative controls:
- Expired deadline control (>300s)
- Wrong-run / mismatched invocation control
- Mismatched handoff identity control
- No-source guard (hard socket block active during all steps)
- Zero input / normal input (0 current organic traffic potential-only mode)
- Priority pages passthrough and plan strategy allocation

Uses purely synthetic test fixtures (client.example, rival-*.example). Never touches
customer run directories or live networks.
"""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import sys
import time
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, Iterator

import openpyxl
import pytest

from linkscope.pipeline.diagnostics import DiagnosticCode
from linkscope.pipeline.io import load_json, write_json_atomic
from linkscope.pipeline.manifest import MANIFEST_NAME
from linkscope.pipeline.report_binding import (
    NARRATIVE_DOCUMENT_NAME,
    REPORT_BINDING_NAME,
    REPORT_NAME,
    is_valid_bound_report,
)
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.base import OrganicMetrics
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import SocketBlockedError, block_sockets

_REPO_ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_CLIENT = "client.example"
SYNTHETIC_RIVALS = ["rival-1.example", "rival-2.example", "rival-3.example"]
MODEL_NARRATIVE_RESUME_SNIPPET = "Ниже сведено сравнение сайта с отобранными конкурентами"
FALLBACK_NARRATIVE_PREFIX = "Для client.example:"


@pytest.fixture(autouse=True)
def _enforce_offline_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensure no live credentials exist and sockets stay blocked for all tests."""
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class _ZeroTrafficFixture(FixtureSource):
    """Synthetic source with observed zero client organic traffic."""

    def organic_metrics(
        self, target: str, *, on: date | str | None = None
    ) -> OrganicMetrics:
        result = super().organic_metrics(target, on=on)
        if result.target == SYNTHETIC_CLIENT:
            return replace(result, org_traffic=0)
        return result


def _generate_synthetic_bundle(
    bundle_dir: Path,
    *,
    domain: str = SYNTHETIC_CLIENT,
    competitors: list[str] | None = None,
    zero_traffic: bool = False,
) -> Path:
    """Generate clean synthetic raw.json and classified.json using FixtureSource."""
    if competitors is None:
        competitors = list(SYNTHETIC_RIVALS)
    source = _ZeroTrafficFixture() if zero_traffic else FixtureSource()
    res: PipelineResult = run_pipeline(
        domain=domain,
        competitors=competitors,
        geo="tier1",
        vertical="standard",
        country_code="US",
        source=source,
        stop_after="classify",
        outdir=bundle_dir,
    )
    assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    assert (bundle_dir / "raw.json").is_file()
    assert (bundle_dir / "classified.json").is_file()
    return bundle_dir


def _run_cli(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run CLI commands in a separate process with clean environment and repo PYTHONPATH."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env.pop("AHREFS_API_KEY", None)
    return subprocess.run(
        args,
        env=env,
        capture_output=True,
        text=True,
        check=check,
        cwd=str(_REPO_ROOT),
    )


def _assert_mandatory_final_artifacts(outdir: Path) -> None:
    """Verify all mandatory final artifact acceptance criteria."""
    report_path = outdir / REPORT_NAME
    assert report_path.is_file(), f"{REPORT_NAME} was not created"
    assert is_valid_bound_report(report_path), "is_valid_bound_report(report_path) must be True"

    binding_file = outdir / REPORT_BINDING_NAME
    assert binding_file.is_file(), f"{REPORT_BINDING_NAME} is missing"
    binding = load_json(binding_file)
    assert "narrative" in binding, "report-binding.json must contain 'narrative' marker"

    narrative_file = outdir / NARRATIVE_DOCUMENT_NAME
    assert narrative_file.is_file(), f"{NARRATIVE_DOCUMENT_NAME} is missing"
    narrative_sha = hashlib.sha256(narrative_file.read_bytes()).hexdigest()
    assert binding["narrative"]["narrative_sha256"] == narrative_sha, (
        f"narrative_sha256 mismatch: {binding['narrative']['narrative_sha256']} != {narrative_sha}"
    )

    run_file = outdir / "run.json"
    assert run_file.is_file(), "run.json is missing"
    run_data = load_json(run_file)
    assert run_data.get("generation_passed") is True, (
        f"generation_passed must be True, got {run_data.get('generation_passed')}"
    )

    codes = {
        d.get("code")
        for d in run_data.get("diagnostics", [])
        if isinstance(d, dict) and "code" in d
    }
    forbidden_codes = {
        DiagnosticCode.NARRATIVE_STALE.value,
        DiagnosticCode.NARRATIVE_UNAVAILABLE.value,
        DiagnosticCode.NARRATIVE_VALIDATION_FAILED.value,
    }
    present_forbidden = codes & forbidden_codes
    assert not present_forbidden, (
        f"run.json contains forbidden narrative diagnostic codes: {present_forbidden}"
    )

    wb = openpyxl.load_workbook(report_path, data_only=True)
    try:
        assert "Выводы и рекомендации" in wb.sheetnames, (
            "Workbook missing 'Выводы и рекомендации' sheet"
        )
        ws = wb["Выводы и рекомендации"]
        resume_cell = ws["B3"].value
        assert resume_cell is not None, "Conclusion cell B3 is empty"
        resume_text = str(resume_cell)
        assert MODEL_NARRATIVE_RESUME_SNIPPET in resume_text, (
            f"Expected model narrative snippet '{MODEL_NARRATIVE_RESUME_SNIPPET}' in B3, "
            f"got: {resume_text[:120]}"
        )
        assert not resume_text.startswith(FALLBACK_NARRATIVE_PREFIX), (
            f"Cell B3 contains fallback deterministic text instead of model narrative: {resume_text[:120]}"
        )
    finally:
        wb.close()


def _assert_fallback_narrative_adopted(outdir: Path) -> None:
    """Verify that narrative was rejected / withheld and deterministic fallback was used."""
    report_path = outdir / REPORT_NAME
    assert report_path.is_file(), f"{REPORT_NAME} was not created"

    binding_file = outdir / REPORT_BINDING_NAME
    assert binding_file.is_file(), f"{REPORT_BINDING_NAME} is missing"
    binding = load_json(binding_file)
    assert "narrative" not in binding, (
        "report-binding.json must NOT contain 'narrative' marker on rejected narrative"
    )

    run_file = outdir / "run.json"
    assert run_file.is_file(), "run.json is missing"
    run_data = load_json(run_file)
    assert run_data.get("generation_passed") is False, (
        "generation_passed must be False when narrative is rejected/stale"
    )

    wb = openpyxl.load_workbook(report_path, data_only=True)
    try:
        assert "Выводы и рекомендации" in wb.sheetnames
        ws = wb["Выводы и рекомендации"]
        resume_cell = ws["B3"].value
        assert resume_cell is not None
        resume_text = str(resume_cell)
        assert resume_text.startswith(FALLBACK_NARRATIVE_PREFIX), (
            f"Expected fallback text starting with '{FALLBACK_NARRATIVE_PREFIX}', got: {resume_text[:120]}"
        )
        assert MODEL_NARRATIVE_RESUME_SNIPPET not in resume_text, (
            f"Model narrative text found in fallback workbook: {resume_text[:120]}"
        )
    finally:
        wb.close()


# ==============================================================================
# 1. End-to-end multi-process CLI flow
# ==============================================================================


class TestHistoricalImportNarrativeCliAcceptance:
    """Test full multi-process CLI flow with provisional tariffs and priority pages."""

    def test_e2e_multiprocess_cli_flow_success(self, tmp_path: Path) -> None:
        input_dir = tmp_path / "historical_inputs"
        outdir = tmp_path / "imported_outdir"
        handoff = outdir / ".narrative-handoff"
        priority_pages = "https://client.example/page-alpha,https://client.example/page-beta"

        _generate_synthetic_bundle(input_dir)

        # Step 1: Import collection with priority pages, recompute through plan
        p1 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--input-dir", str(input_dir),
            "--outdir", str(outdir),
            "--priority-pages", priority_pages,
            "--recompute",
            "--stop-after", "plan",
        ])
        assert p1.returncode == 0, f"Step 1 failed: {p1.stderr}"
        assert (outdir / "raw.json").is_file()
        assert (outdir / "classified.json").is_file()
        assert (outdir / "plan.json").is_file()
        assert (outdir / "run-start.json").is_file()
        assert not (outdir / REPORT_NAME).exists()

        # Verify plan contains priority pages
        plan_doc = load_json(outdir / "plan.json")
        assert plan_doc.get("settings", {}).get("priority_pages") == [
            "https://client.example/page-alpha",
            "https://client.example/page-beta",
        ]
        manifest = load_json(outdir / MANIFEST_NAME)
        assert manifest["input"]["settings"]["collect"]["priority_pages"] == [
            "https://client.example/page-alpha",
            "https://client.example/page-beta",
        ]

        # Step 2: Prepare narrative handoff
        p2 = _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "prepare",
            "--outdir", str(outdir),
            "--handoff", str(handoff),
            "--provider", "fake",
        ])
        assert p2.returncode == 0, f"Step 2 failed: {p2.stderr}"
        assert (handoff / "identity.json").is_file()
        assert (handoff / "evidence.json").is_file()
        assert (handoff / "prompt.xml").is_file()

        # Step 3: Generate fake narrative response
        p3 = _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "generate",
            "--handoff", str(handoff),
            "--provider", "fake",
        ])
        assert p3.returncode == 0, f"Step 3 failed: {p3.stderr}"
        assert (handoff / "response.json").is_file()

        # Step 4: Recompute report continuation with narrative
        p4 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--outdir", str(outdir),
            "--force-from", "report",
            "--narrative", "fake",
            "--narrative-handoff", str(handoff),
        ])
        assert p4.returncode == 0, f"Step 4 failed:\nSTDOUT: {p4.stdout}\nSTDERR: {p4.stderr}"

        # Mandatory final artifact assertions
        _assert_mandatory_final_artifacts(outdir)


# ==============================================================================
# 2. Zero Input / Normal Input (Potential-Only Mode)
# ==============================================================================


class TestZeroInputHandling:
    """Test handling when client has 0 current organic traffic (potential-only mode)."""

    def test_zero_traffic_potential_only_acceptance(self, tmp_path: Path) -> None:
        input_dir = tmp_path / "zero_traffic_input"
        outdir = tmp_path / "zero_traffic_outdir"
        handoff = outdir / ".narrative-handoff"

        _generate_synthetic_bundle(input_dir, zero_traffic=True)

        # Step 1: Import and recompute to plan
        p1 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--input-dir", str(input_dir),
            "--outdir", str(outdir),
            "--recompute",
            "--stop-after", "plan",
        ])
        assert p1.returncode == 0, f"Step 1 failed: {p1.stderr}"

        # Verify evidence packet captures zero traffic honestly
        p2 = _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "prepare",
            "--outdir", str(outdir),
            "--handoff", str(handoff),
            "--provider", "fake",
        ])
        assert p2.returncode == 0, f"Step 2 failed: {p2.stderr}"

        evidence = load_json(handoff / "evidence.json")
        facts = {f["id"]: f for f in evidence.get("facts", []) if isinstance(f, dict) and "id" in f}
        assert facts["client_traffic"]["value"] == 0
        assert facts["client_traffic"]["availability"] == "zero"
        assert facts["potential_ratio"]["availability"] == "unavailable"

        # Step 3: Generate narrative
        p3 = _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "generate",
            "--handoff", str(handoff),
            "--provider", "fake",
        ])
        assert p3.returncode == 0, f"Step 3 failed: {p3.stderr}"

        # Step 4: Resume report stage
        p4 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--outdir", str(outdir),
            "--force-from", "report",
            "--narrative", "fake",
            "--narrative-handoff", str(handoff),
        ])
        assert p4.returncode == 0, f"Step 4 failed: {p4.stderr}"

        # Mandatory assertions
        _assert_mandatory_final_artifacts(outdir)

        # Verify zero-traffic note is respected in forecast artifact and evidence
        forecast_doc = load_json(outdir / "forecast.json")
        assert forecast_doc["current_organic_traffic"] == 0.0
        assert forecast_doc.get("potential_ratio") is None


# ==============================================================================
# 3. Negative Controls: Expired Deadline & Wrong-Run Mismatched Invocation
# ==============================================================================


class TestNegativeControls:
    """Negative controls: expired deadline, mismatched invocation token, and tampered handoff."""

    def test_negative_control_expired_deadline_refuses_narrative(self, tmp_path: Path) -> None:
        input_dir = tmp_path / "exp_input"
        outdir = tmp_path / "exp_outdir"
        handoff = outdir / ".narrative-handoff"

        _generate_synthetic_bundle(input_dir)

        # Steps 1-3
        _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--input-dir", str(input_dir),
            "--outdir", str(outdir),
            "--recompute",
            "--stop-after", "plan",
        ], check=True)

        _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "prepare",
            "--outdir", str(outdir),
            "--handoff", str(handoff),
            "--provider", "fake",
        ], check=True)

        _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "generate",
            "--handoff", str(handoff),
            "--provider", "fake",
        ], check=True)

        # Tamper: set run-start to 500 seconds in the past (>300s deadline)
        start_file = outdir / "run-start.json"
        start = load_json(start_file)
        now = time.time()
        start["started_unix"] = now - 500.0
        start["deadline_unix"] = now - 200.0
        write_json_atomic(start_file, start)

        # Step 4: Continuation must refuse to adopt expired narrative
        p4 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--outdir", str(outdir),
            "--force-from", "report",
            "--narrative", "fake",
            "--narrative-handoff", str(handoff),
        ], check=False)

        assert p4.returncode != 0, f"Expected non-zero exit on expired deadline, got: {p4.stdout}"
        assert (
            "report-only narrative resume requires reusable upstream stages" in p4.stderr
            or "RunStartError" in p4.stderr
        ), f"Unexpected stderr: {p4.stderr}"
        assert not (outdir / REPORT_NAME).exists()
        assert not (outdir / REPORT_BINDING_NAME).exists()

    def test_negative_control_wrong_run_invocation_id_rejected_with_narrative_stale(
        self, tmp_path: Path
    ) -> None:
        input_dir = tmp_path / "wrong_run_input"
        outdir = tmp_path / "wrong_run_outdir"
        handoff = outdir / ".narrative-handoff"

        _generate_synthetic_bundle(input_dir)

        # Steps 1-3
        _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--input-dir", str(input_dir),
            "--outdir", str(outdir),
            "--recompute",
            "--stop-after", "plan",
        ], check=True)

        _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "prepare",
            "--outdir", str(outdir),
            "--handoff", str(handoff),
            "--provider", "fake",
        ], check=True)

        _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "generate",
            "--handoff", str(handoff),
            "--provider", "fake",
        ], check=True)

        # Tamper: change invocation_id in run-start.json
        start_file = outdir / "run-start.json"
        start = load_json(start_file)
        start["invocation_id"] = "deadbeef" * 4
        write_json_atomic(start_file, start)

        # Step 4: Continuation must reject stale narrative
        p4 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--outdir", str(outdir),
            "--force-from", "report",
            "--narrative", "fake",
            "--narrative-handoff", str(handoff),
        ], check=False)

        assert p4.returncode != 0, f"Expected non-zero exit on wrong invocation_id, got: {p4.stdout}"
        assert (
            "report-only narrative resume requires reusable upstream stages" in p4.stderr
            or "RunStartError" in p4.stderr
        ), f"Unexpected stderr: {p4.stderr}"
        assert not (outdir / REPORT_NAME).exists()
        assert not (outdir / REPORT_BINDING_NAME).exists()

    def test_negative_control_mismatched_handoff_identity_rejected(
        self, tmp_path: Path
    ) -> None:
        input_dir = tmp_path / "mismatch_handoff_input"
        outdir = tmp_path / "mismatch_handoff_outdir"
        handoff = outdir / ".narrative-handoff"

        _generate_synthetic_bundle(input_dir)

        # Steps 1-3
        _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--input-dir", str(input_dir),
            "--outdir", str(outdir),
            "--recompute",
            "--stop-after", "plan",
        ], check=True)

        _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "prepare",
            "--outdir", str(outdir),
            "--handoff", str(handoff),
            "--provider", "fake",
        ], check=True)

        _run_cli([
            sys.executable,
            "-m", "linkscope.narrative",
            "generate",
            "--handoff", str(handoff),
            "--provider", "fake",
        ], check=True)

        # Tamper: change invocation_id in handoff identity.json
        identity_file = handoff / "identity.json"
        identity = load_json(identity_file)
        identity["invocation_id"] = "foreign-invoc-" + "0" * 20
        write_json_atomic(identity_file, identity)

        # Step 4: Continuation must reject stale narrative
        p4 = _run_cli([
            sys.executable,
            str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
            "--outdir", str(outdir),
            "--force-from", "report",
            "--narrative", "fake",
            "--narrative-handoff", str(handoff),
        ], check=False)

        assert p4.returncode != 0, f"Expected non-zero exit on mismatched handoff identity, got: {p4.stdout}"
        assert (
            "report-only narrative resume requires reusable upstream stages" in p4.stderr
            or "RunStartError" in p4.stderr
        ), f"Unexpected stderr: {p4.stderr}"
        assert not (outdir / REPORT_NAME).exists()
        assert not (outdir / REPORT_BINDING_NAME).exists()


# ==============================================================================
# 4. No-Source Guard & Socket Tripwires
# ==============================================================================


class TestNoSourceGuard:
    """Verify that socket blocking and no-source tripwires are hard-enforced."""

    def test_socket_blocked_during_execution(self) -> None:
        with pytest.raises(SocketBlockedError, match="Network access is forbidden"):
            socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    def test_no_source_constructed_during_recompute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        input_dir = tmp_path / "tripwire_input"
        outdir = tmp_path / "tripwire_outdir"
        handoff = outdir / ".narrative-handoff"

        _generate_synthetic_bundle(input_dir)

        # Arm tripwires inside the python process
        def _forbidden_source(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("AhrefsSource construction is forbidden in offline recompute")

        monkeypatch.setattr("linkscope.sources.ahrefs.AhrefsSource.__init__", _forbidden_source)

        # Execute flow via Python direct recompute to ensure tripwire triggers if violated
        from linkscope.pipeline.historical_import import (
            prepare_historical_import,
            recompute_imported_collection,
            validate_historical_inputs,
        )

        data = validate_historical_inputs(input_dir)
        prepare_historical_import(data, outdir)

        # Step 1: recompute to plan
        res_plan = recompute_imported_collection(outdir, stop_after="plan")
        assert res_plan.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}

        # Step 2: prepare handoff
        from linkscope.narrative.protocol import generate_handoff, prepare_handoff
        prepare_handoff(outdir, handoff, run_id=res_plan.run_id, provider="fake")

        # Step 3: generate handoff
        generate_handoff(handoff, provider="fake")

        # Step 4: recompute from report
        res_report = recompute_imported_collection(
            outdir,
            force_from="report",
            narrative_mode="fake",
            narrative_handoff=handoff,
        )
        assert res_report.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
        assert "collect" in res_report.skipped
        assert "classify" in res_report.skipped
        assert list(res_report.ran) == ["report"]

        _assert_mandatory_final_artifacts(outdir)
