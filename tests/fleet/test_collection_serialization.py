"""Unit tests for CollectResult.payload envelope and Scratch.note merge."""

from __future__ import annotations

from linkscope.collect.models import CollectResult, Scratch
from linkscope.pipeline.status import DiagnosticCode, ResultStatus


def test_payload_returns_document_value_when_present() -> None:
    document = {
        "schema_version": "1.0.0",
        "run_id": "run-1",
        "client": {"domain": "client.example"},
        "competitors": ["rival.example"],
    }
    result = CollectResult(status=ResultStatus.SUCCESS, document=document)
    payload = result.payload()

    assert payload == document
    assert payload["client"]["domain"] == "client.example"
    assert payload["competitors"] == ["rival.example"]
    assert "error" not in payload


def test_payload_failed_envelope_defaults_and_optional_keys() -> None:
    bare = CollectResult(status=ResultStatus.FAILED, document=None)
    assert bare.payload() == {
        "status": ResultStatus.FAILED.value,
        "error": "collection failed",
    }

    with_error = CollectResult(
        status=ResultStatus.FAILED,
        document=None,
        error="provider down",
        run_id="run-1",
        diagnostics=[{"code": DiagnosticCode.API_PARTIAL_DATA.value}],
    )
    payload = with_error.payload()
    assert payload["status"] == ResultStatus.FAILED.value
    assert payload["error"] == "provider down"
    assert payload["run_id"] == "run-1"
    assert payload["diagnostics"] == [
        {"code": DiagnosticCode.API_PARTIAL_DATA.value}
    ]


def test_scratch_note_drops_codes_outside_raw_allowlist() -> None:
    scratch = Scratch()
    scratch.note(DiagnosticCode.NOT_MEASURED, subjects=["a.example"], detail="x")
    scratch.note("NOT_A_REAL_CODE", subjects=["b.example"])

    assert scratch.diagnostics == []


def test_scratch_note_merges_subjects_and_fills_detail_only_when_absent() -> None:
    scratch = Scratch()
    code = DiagnosticCode.API_PARTIAL_DATA

    scratch.note(code, subjects=["a.example"])
    scratch.note(code, subjects=["b.example", "a.example"], detail="first detail")
    scratch.note(code, subjects=["c.example"], detail="ignored later detail")

    assert scratch.diagnostics == [
        {
            "code": code.value,
            "subjects": ["a.example", "b.example", "c.example"],
            "detail": "first detail",
        }
    ]
