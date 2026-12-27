"""Binding and finalized-copy compatibility. Authored, runtime UNEXECUTED.

Fake narrative below is explicitly a protocol fixture, never a real host replay.
The independent local acceptance still requires a freshly authored host response.
"""

from __future__ import annotations

import json

import openpyxl
import pytest

from linkscope.narrative.constants import CODE_OWNED_BLOCK_CLAUSES, HANDOFF_DIRNAME
from linkscope.narrative.protocol import finalize_handoff, generate_handoff, prepare_handoff, validate_handoff
from linkscope.pipeline.report_binding import UPSTREAM_JSON_NAMES, is_valid_bound_report
from linkscope.reporting.contracts import SHEET_CONCLUSIONS, SHEET_OFFER
from linkscope.reporting.workbook import build_workbook_with_diagnostics
from tests.offline_ahrefs import block_sockets
from tests.test_narrative_protocol import _Clock, _write_stages
from tests.test_pipeline import _run
from tests.test_report import make_contracts
from tests.test_sa09_report_binding import _seed


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


@pytest.mark.e2e
def test_added_cap_cells_are_bound_and_cached_resume_does_not_mutate_upstream(tmp_path):
    report, marker = _seed(tmp_path)
    inputs = {name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES}
    before = report.read_bytes(), marker.read_bytes()
    wb = openpyxl.load_workbook(report)
    assert wb[SHEET_OFFER]["A54"].value == "Отдельный вариант: не более 200 (сабмиты)"
    assert is_valid_bound_report(report)
    resumed = _run(tmp_path)
    assert resumed.ran == ()
    assert (report.read_bytes(), marker.read_bytes()) == before
    assert inputs == {name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES}
    # A structurally valid workbook with a changed option is not the bound artifact.
    wb[SHEET_OFFER]["E66"] = 1
    wb.save(report)
    assert not is_valid_bound_report(report)
    assert marker.read_bytes() == before[1]


def test_finalize_owned_disclosures_and_recommendations_reach_workbook_once(tmp_path):
    outdir = tmp_path / "out"
    handoff = outdir / HANDOFF_DIRNAME
    _write_stages(outdir)
    prepare_handoff(
        outdir, handoff, run_id="vf-copy-fixture", provider="fake",
        run_started_unix=1000, clock=_Clock(1000),
    )
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    validate_handoff(handoff, clock=_Clock(1002))
    path = finalize_handoff(outdir, handoff, clock=_Clock(1003))
    blocks = json.loads(path.read_text(encoding="utf-8"))["blocks"]
    report = outdir / "report.xlsx"
    build_workbook_with_diagnostics(
        *make_contracts(), report,
        diagnostics=[{"code": "MISSING_DOMAIN_AGE", "detail": "domain_age unavailable"}],
        narrative_blocks=blocks,
    )
    wb = openpyxl.load_workbook(report)
    # The offer lead is code-owned and is not a copy of the narrative resume.
    assert wb[SHEET_OFFER]["A17"].value != blocks["resume"]
    for row, key in ((3, "resume"), (5, "budget"), (7, "gap"), (9, "risk"), (11, "recommendations")):
        text = wb[SHEET_CONCLUSIONS].cell(row, 2).value
        assert text == blocks[key]
        for clause in CODE_OWNED_BLOCK_CLAUSES.get(key, ()):
            assert text.count(clause) == 1
        for token in ("potential_ratio", "D_monthly", "volume.D", "unit_prices", "Цены за 1 ссылку"):
            assert token not in text
    assert any(
        cell.value == "MISSING_DOMAIN_AGE"
        for row in wb["Предупреждения"] for cell in row
    )
    assert wb[SHEET_OFFER]["A54"].value == "Отдельный вариант: не более 200 (сабмиты)"
