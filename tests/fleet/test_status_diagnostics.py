"""Fail-closed ingest_diagnostics: keep valid items, skip invalid ones."""

from __future__ import annotations

from types import SimpleNamespace

from linkscope.pipeline.diagnostics import Diagnostic, DiagnosticCollector
from linkscope.pipeline.status import DiagnosticCode
from linkscope.pipeline.support import ingest_diagnostics


def test_ingest_diagnostics_none_is_noop() -> None:
    collector = DiagnosticCollector()
    ingest_diagnostics(collector, None)
    assert collector.collect() == ()


def test_ingest_diagnostics_preserves_valid_skips_invalid() -> None:
    existing = Diagnostic.construct(
        DiagnosticCode.INSUFFICIENT_COMPETITORS,
        message="keep-me",
        subject="existing-subject",
    )
    collector = DiagnosticCollector()
    ingest_diagnostics(
        collector,
        [
            existing,
            {
                "code": DiagnosticCode.API_PARTIAL_DATA.value,
                "subject": "partial-subject",
                "detail": "custom detail message",
            },
            {
                "code": DiagnosticCode.MISSING_DOMAIN_AGE.value,
                "tariff": "minimum",
            },
            {
                "code": DiagnosticCode.ANCHOR_MIX_ADJUSTED.value,
                "subjects": ["a", "b", "c"],
            },
            {"subject": "no-code-mapping"},
            {"code": "NOT_A_REAL_DIAGNOSTIC_CODE", "detail": "unknown"},
            SimpleNamespace(detail="object without code"),
        ],
    )

    items = collector.collect()
    assert [item.code for item in items] == [
        DiagnosticCode.INSUFFICIENT_COMPETITORS,
        DiagnosticCode.API_PARTIAL_DATA,
        DiagnosticCode.MISSING_DOMAIN_AGE,
        DiagnosticCode.ANCHOR_MIX_ADJUSTED,
    ]
    by_code = {item.code: item for item in items}
    assert by_code[DiagnosticCode.INSUFFICIENT_COMPETITORS].subject == "existing-subject"
    assert by_code[DiagnosticCode.INSUFFICIENT_COMPETITORS].message == "keep-me"
    assert by_code[DiagnosticCode.API_PARTIAL_DATA].subject == "partial-subject"
    assert by_code[DiagnosticCode.API_PARTIAL_DATA].message == "custom detail message"
    assert by_code[DiagnosticCode.MISSING_DOMAIN_AGE].subject == "minimum"
    assert by_code[DiagnosticCode.ANCHOR_MIX_ADJUSTED].subject == "a,b,c"
