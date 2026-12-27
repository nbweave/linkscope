# -*- coding: utf-8 -*-
"""SA-08 resume delivery: a cached report.xlsx is reused only while intact.

The resume gate used to accept any openable zip that still carried the ten
ordered sheet names, so a cached workbook with an injected formula, a stripped
DR chart or a broken Ahrefs attribution was returned verbatim as
``provisional_report_path``. These tests pin both halves of the fix:

* an untouched cached workbook is still reused byte for byte (the fix must not
  degrade into "rebuild every time"), and
* every tampering class the shared validator knows about forces a rebuild, or a
  withholding when the rebuild itself cannot succeed.

Everything runs offline: the pipeline runs use ``FixtureSource`` with sockets
blocked, and the cheap structural coverage builds workbooks directly.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Iterator

import openpyxl
import pytest
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.data_source import NumData, NumVal, StrData, StrVal
from openpyxl.worksheet.hyperlink import Hyperlink

from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.modules.report import build_workbook
from linkscope.pipeline.io import is_valid_report_xlsx
from linkscope.pipeline.runner import PipelineResult
from linkscope.pipeline.status import ResultStatus
from linkscope.reporting.contracts import (
    DR_ATTRIBUTION_TEXT,
    DR_ATTRIBUTION_URL,
    SHEET_ANALYSIS,
    SHEET_NAMES,
    SHEET_OFFER,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.workbook import validate_saved_report_workbook
from tests.offline_ahrefs import block_sockets
from tests.test_pipeline import _run
from tests.test_report import make_contracts

REPORT_NAME = "report.xlsx"
OTHER_URL = "https://not-ahrefs.example/"
DR_SAMPLE_TITLE = "Распределение доноров по DR в собранной выборке"
SIZES = (MIN_COMPETITORS, 4, 5, MAX_COMPETITORS)

# Malformed candidates that must never reach a client. Bytes only, so the same
# table drives both the boolean gate and the raising validator.
MALFORMED_PAYLOADS: dict[str, bytes] = {
    # A real xlsx prefix that stops mid-archive.
    "truncated": b"PK\x03\x04" + b"\x00" * 64,
    "not_a_zip": b"this is plain text pretending to be a workbook" * 4,
    "empty": b"",
}


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Same offline guard as test_pipeline: no key in env, no sockets."""
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_report(tmp_path: Path, n: int) -> Path:
    """Cheap N-sized report without running the pipeline (test_report route)."""
    analysis, tariffs, forecast, plan = make_contracts(n)
    path = tmp_path / f"sa08-n{n}.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    return path


def _formula_cells(wb: openpyxl.Workbook) -> list[tuple[str, str, Any]]:
    found: list[tuple[str, str, Any]] = []
    for sheet_name in wb.sheetnames:
        for row in wb[sheet_name].iter_rows():
            for cell in row:
                value = cell.value
                if cell.data_type == "f" or (isinstance(value, str) and value.startswith("=")):
                    found.append((sheet_name, cell.coordinate, value))
    return found


def _attribution_cells(ws: Any) -> list[Any]:
    """Attribution cells located BY VALUE: the row moves with N."""
    return [cell for row in ws.iter_rows() for cell in row if cell.value == DR_ATTRIBUTION_TEXT]


def _tamper(path: Path, mutate: Callable[[openpyxl.Workbook], None]) -> None:
    """Apply an in-place openpyxl round trip that keeps everything else alive.

    A load+save round trip preserves the DR chart and the hyperlinks, so each
    helper below breaks exactly one invariant. Callers still assert the intended
    precondition afterwards so no test can pass for the wrong reason.
    """
    wb = openpyxl.load_workbook(path)
    try:
        mutate(wb)
        wb.save(path)
    finally:
        wb.close()


def _inject_formula(path: Path) -> None:
    """Turn one already-occupied cell into a formula, sheets untouched."""

    def mutate(wb: openpyxl.Workbook) -> None:
        ws = wb[SHEET_OFFER]
        target = next(
            cell
            for row in ws.iter_rows()
            for cell in row
            if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool)
        )
        target.value = "=1+1"

    _tamper(path, mutate)
    wb = openpyxl.load_workbook(path)
    try:
        assert tuple(wb.sheetnames) == tuple(SHEET_NAMES)
        assert _formula_cells(wb), "precondition: tampered book must carry a formula"
        assert len(wb[SHEET_ANALYSIS]._charts) == 1, "precondition: chart still present"
    finally:
        wb.close()


def _remove_chart(path: Path) -> None:
    """Drop the DR chart from the analysis sheet, sheets untouched."""

    def mutate(wb: openpyxl.Workbook) -> None:
        wb[SHEET_ANALYSIS]._charts.clear()

    _tamper(path, mutate)
    wb = openpyxl.load_workbook(path)
    try:
        assert tuple(wb.sheetnames) == tuple(SHEET_NAMES)
        assert wb[SHEET_ANALYSIS]._charts == [], "precondition: chart must be gone"
        assert _formula_cells(wb) == [], "precondition: no formula introduced"
        assert len(_attribution_cells(wb[SHEET_ANALYSIS])) == 1
    finally:
        wb.close()


def _wrong_chart_title(path: Path) -> None:
    def mutate(wb: openpyxl.Workbook) -> None:
        wb[SHEET_ANALYSIS]._charts[0].title = "Посторонний график"

    _tamper(path, mutate)


def _replace_with_unrelated_chart(path: Path) -> None:
    """Keep the expected chart shape while sourcing arbitrary visible cells."""

    def mutate(wb: openpyxl.Workbook) -> None:
        ws = wb[SHEET_ANALYSIS]
        ws._charts.clear()
        chart = BarChart()
        chart.type = "col"
        chart.grouping = "clustered"
        chart.visible_cells_only = False
        chart.title = DR_SAMPLE_TITLE
        chart.add_data(
            Reference(ws, min_col=2, min_row=1, max_col=5, max_row=3),
            titles_from_data=True,
        )
        chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=3))
        ws.add_chart(chart, "F17")

    _tamper(path, mutate)


def _repoint_chart_reference(path: Path, reference: str) -> None:
    def mutate(wb: openpyxl.Workbook) -> None:
        series = wb[SHEET_ANALYSIS]._charts[0].series[0]
        if reference == "title":
            series.tx.strRef.f = f"'{SHEET_ANALYSIS}'!B1"
        elif reference == "values":
            series.val.numRef.f = f"'{SHEET_ANALYSIS}'!$B$2:$B$3"
        elif reference == "categories":
            series.cat.numRef.f = f"'{SHEET_ANALYSIS}'!$A$2:$A$3"
        else:  # pragma: no cover - protects the parametrisation itself
            raise AssertionError(reference)

    _tamper(path, mutate)


def _add_too_many_series(path: Path) -> None:
    def mutate(wb: openpyxl.Workbook) -> None:
        ws = wb[SHEET_ANALYSIS]
        chart = ws._charts[0]
        chart.add_data(
            Reference(ws, min_col=2, min_row=1, max_col=5, max_row=2),
            titles_from_data=True,
        )
        assert len(chart.series) == 8

    _tamper(path, mutate)


def _add_competing_chart_source(path: Path, source: str) -> None:
    """Keep the canonical reference while adding a competing OOXML source."""

    def mutate(wb: openpyxl.Workbook) -> None:
        series = wb[SHEET_ANALYSIS]._charts[0].series[0]
        if source == "title":
            series.tx.v = "EVIL TITLE"
        elif source == "values":
            series.val.numLit = NumData(pt=[NumVal(idx=0, v=999)])
        elif source == "categories":
            series.cat.strLit = StrData(pt=[StrVal(idx=0, v="EVIL CATEGORY")])
        else:  # pragma: no cover - protects the parametrisation itself
            raise AssertionError(source)

    _tamper(path, mutate)


def _break_attribution(path: Path, *, sheet: str, variant: str) -> None:
    """Break the Ahrefs attribution in exactly one of three ways."""

    def mutate(wb: openpyxl.Workbook) -> None:
        cells = _attribution_cells(wb[sheet])
        assert len(cells) == 1, "precondition: exactly one attribution cell before tampering"
        cell = cells[0]
        if variant == "text":
            cell.value = "Domain Rating"
        elif variant == "hyperlink_removed":
            cell.hyperlink = None
        elif variant == "hyperlink_repointed":
            cell.hyperlink = Hyperlink(ref=cell.coordinate, target=OTHER_URL)
        else:  # pragma: no cover - guards the parametrisation itself
            raise AssertionError(f"unknown attribution variant {variant!r}")

    _tamper(path, mutate)

    wb = openpyxl.load_workbook(path)
    try:
        assert tuple(wb.sheetnames) == tuple(SHEET_NAMES)
        assert _formula_cells(wb) == [], "precondition: no formula introduced"
        assert len(wb[SHEET_ANALYSIS]._charts) == 1, "precondition: chart still present"
        cells = _attribution_cells(wb[sheet])
        if variant == "text":
            assert cells == [], "precondition: attribution text must be gone"
        else:
            assert len(cells) == 1
            link = cells[0].hyperlink
            if variant == "hyperlink_removed":
                assert link is None, "precondition: hyperlink must be gone"
            else:
                assert link is not None
                assert link.target == OTHER_URL, "precondition: hyperlink must be repointed"
                assert cells[0].value == DR_ATTRIBUTION_TEXT, "precondition: text stays correct"
        # The untouched sheet keeps its intact attribution: one break at a time.
        other = SHEET_ANALYSIS if sheet == SHEET_OFFER else SHEET_OFFER
        intact = _attribution_cells(wb[other])
        assert len(intact) == 1
        assert intact[0].hyperlink is not None
        assert intact[0].hyperlink.target == DR_ATTRIBUTION_URL
    finally:
        wb.close()


def _assert_intact_report(path: Path) -> None:
    """Everything a rebuilt workbook must carry again."""
    assert is_valid_report_xlsx(path) is True
    assert validate_saved_report_workbook(path) is None
    wb = openpyxl.load_workbook(path)
    try:
        assert tuple(wb.sheetnames) == tuple(SHEET_NAMES)
        assert _formula_cells(wb) == []
        charts = wb[SHEET_ANALYSIS]._charts
        assert len(charts) == 1
        assert len(charts[0].series) >= MIN_COMPETITORS + 1
        for sheet_name in (SHEET_OFFER, SHEET_ANALYSIS):
            cells = _attribution_cells(wb[sheet_name])
            assert len(cells) == 1
            assert cells[0].hyperlink is not None
            assert cells[0].hyperlink.target == DR_ATTRIBUTION_URL
    finally:
        wb.close()


@pytest.fixture(scope="session")
def _baseline_outdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One genuine N=3 pipeline run, reused by copy so the suite stays fast."""
    outdir = tmp_path_factory.mktemp("sa08-baseline") / "run"
    previous = os.environ.pop("AHREFS_API_KEY", None)
    try:
        with block_sockets():
            result = _run(outdir)
    finally:
        if previous is not None:
            os.environ["AHREFS_API_KEY"] = previous
    assert result.provisional_report_path == outdir / REPORT_NAME
    assert result.report_path is None
    assert "report" in result.ran
    _assert_intact_report(outdir / REPORT_NAME)
    return outdir


@pytest.fixture()
def cached_run(_baseline_outdir: Path, tmp_path: Path) -> Path:
    """A private copy of a completed run directory, ready to be resumed."""
    outdir = tmp_path / "run"
    shutil.copytree(_baseline_outdir, outdir)
    assert (outdir / REPORT_NAME).is_file()
    return outdir


def _resume(outdir: Path) -> PipelineResult:
    return _run(outdir)


# --------------------------------------------------------------------------
# 1. a valid cached report stays resumable, byte for byte
# --------------------------------------------------------------------------


def test_valid_cached_report_is_reused_byte_identical(tmp_path: Path) -> None:
    """The fix must not degrade into "rebuild the workbook every run".

    Two real runs in the same directory: the second one must skip the report
    stage and hand back the very same bytes on disk.
    """
    first = _run(tmp_path)
    xlsx = tmp_path / REPORT_NAME
    assert first.provisional_report_path == xlsx
    assert "report" in first.ran
    before = _digest(xlsx)
    assert is_valid_report_xlsx(xlsx) is True

    second = _run(tmp_path)

    assert second.ran == ()
    assert "report" in second.skipped
    assert second.provisional_report_path == xlsx
    assert second.report_path is None
    assert second.status is not ResultStatus.FAILED
    assert _digest(xlsx) == before, "an intact cached workbook must be reused verbatim"


def test_valid_cached_report_survives_repeated_resumes(cached_run: Path) -> None:
    """Resuming twice more never rewrites an intact cached workbook."""
    xlsx = cached_run / REPORT_NAME
    before = _digest(xlsx)
    second = _resume(cached_run)
    third = _resume(cached_run)
    assert second.ran == ()
    assert third.ran == ()
    assert "report" in second.skipped
    assert "report" in third.skipped
    assert third.provisional_report_path == xlsx
    assert _digest(xlsx) == before


# --------------------------------------------------------------------------
# 2-4. tampering classes force a rebuild
# --------------------------------------------------------------------------


def test_injected_formula_forces_rebuild(cached_run: Path) -> None:
    """A formula in an existing cell is rejected; the rebuild has none."""
    xlsx = cached_run / REPORT_NAME
    _inject_formula(xlsx)
    tampered = _digest(xlsx)
    assert is_valid_report_xlsx(xlsx) is False

    second = _resume(cached_run)

    assert second.ran == ("report",)
    assert second.provisional_report_path == xlsx
    assert second.report_path is None
    assert _digest(xlsx) != tampered
    _assert_intact_report(xlsx)
    wb = openpyxl.load_workbook(xlsx)
    try:
        assert _formula_cells(wb) == []
    finally:
        wb.close()


def test_removed_dr_chart_forces_rebuild(cached_run: Path) -> None:
    """A stripped DR chart is rejected; the rebuilt workbook carries it again."""
    xlsx = cached_run / REPORT_NAME
    _remove_chart(xlsx)
    tampered = _digest(xlsx)
    assert is_valid_report_xlsx(xlsx) is False

    second = _resume(cached_run)

    assert second.ran == ("report",)
    assert second.provisional_report_path == xlsx
    assert _digest(xlsx) != tampered
    _assert_intact_report(xlsx)
    wb = openpyxl.load_workbook(xlsx)
    try:
        charts = wb[SHEET_ANALYSIS]._charts
        assert len(charts) == 1
        assert len(charts[0].series) >= MIN_COMPETITORS + 1
    finally:
        wb.close()


@pytest.mark.parametrize("variant", ["text", "hyperlink_removed", "hyperlink_repointed"])
def test_broken_attribution_forces_rebuild(cached_run: Path, variant: str) -> None:
    """Each of the three attribution breakages is rejected and rebuilt."""
    xlsx = cached_run / REPORT_NAME
    _break_attribution(xlsx, sheet=SHEET_OFFER, variant=variant)
    tampered = _digest(xlsx)
    assert is_valid_report_xlsx(xlsx) is False

    second = _resume(cached_run)

    assert second.ran == ("report",)
    assert second.provisional_report_path == xlsx
    assert _digest(xlsx) != tampered
    _assert_intact_report(xlsx)


# --------------------------------------------------------------------------
# 5. malformed / truncated / unreadable files fail closed
# --------------------------------------------------------------------------


@pytest.mark.parametrize("case", sorted(MALFORMED_PAYLOADS))
def test_malformed_cached_report_is_not_valid(tmp_path: Path, case: str) -> None:
    """The boolean gate is False for every unreadable candidate."""
    path = tmp_path / REPORT_NAME
    path.write_bytes(MALFORMED_PAYLOADS[case])
    assert is_valid_report_xlsx(path) is False
    with pytest.raises(Exception):  # noqa: B017 - openpyxl raises its own zip errors
        validate_saved_report_workbook(path)


def test_missing_cached_report_is_not_valid(tmp_path: Path) -> None:
    """A path that is not a file at all is rejected without raising."""
    assert is_valid_report_xlsx(tmp_path / REPORT_NAME) is False
    assert is_valid_report_xlsx(tmp_path) is False


@pytest.mark.parametrize("case", sorted(MALFORMED_PAYLOADS))
def test_malformed_cached_report_is_never_exposed(cached_run: Path, case: str) -> None:
    """A malformed cache is rebuilt, never handed back as the deliverable."""
    xlsx = cached_run / REPORT_NAME
    payload = MALFORMED_PAYLOADS[case]
    xlsx.write_bytes(payload)
    assert is_valid_report_xlsx(xlsx) is False

    second = _resume(cached_run)

    assert second.ran == ("report",)
    assert second.provisional_report_path == xlsx
    assert xlsx.read_bytes() != payload
    _assert_intact_report(xlsx)


def test_invalid_cache_that_cannot_be_rebuilt_is_withheld(
    cached_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the rebuild fails, both paths stay None and the bad file is dropped.

    This is the "withhold" arm of the policy: no new policy code, it falls out
    of the stricter resume gate plus the existing failure handling.
    """
    xlsx = cached_run / REPORT_NAME
    _remove_chart(xlsx)
    assert is_valid_report_xlsx(xlsx) is False

    def _boom(*_args: object, **_kwargs: object) -> Path:
        raise ReportError("injected rebuild failure")

    monkeypatch.setattr("linkscope.pipeline.steps.build_workbook_with_diagnostics", _boom)

    second = _resume(cached_run)

    assert second.status is ResultStatus.FAILED
    assert second.report_path is None
    assert second.provisional_report_path is None
    assert not xlsx.exists(), "a rejected cached workbook must not survive a failed rebuild"


# --------------------------------------------------------------------------
# 6. structural coverage across the deliverable sizes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("n", SIZES)
def test_freshly_built_workbook_validates_at_every_size(tmp_path: Path, n: int) -> None:
    """N=3..6: a just-built workbook passes the gate, values-only and charted."""
    path = _build_report(tmp_path, n)
    assert is_valid_report_xlsx(path) is True
    assert validate_saved_report_workbook(path) is None

    for kwargs in ({}, {"data_only": True}):
        wb = openpyxl.load_workbook(path, **kwargs)
        try:
            assert tuple(wb.sheetnames) == tuple(SHEET_NAMES)
            assert _formula_cells(wb) == []
            charts = wb[SHEET_ANALYSIS]._charts
            assert len(charts) == 1
            assert len(charts[0].series) == n + 1
            assert len(charts[0].series) >= MIN_COMPETITORS + 1
            for sheet_name in (SHEET_OFFER, SHEET_ANALYSIS):
                cells = _attribution_cells(wb[sheet_name])
                assert len(cells) == 1
                assert cells[0].hyperlink is not None
                assert cells[0].hyperlink.target == DR_ATTRIBUTION_URL
        finally:
            wb.close()


@pytest.mark.parametrize("n", SIZES)
def test_tampering_is_rejected_at_every_size(tmp_path: Path, n: int) -> None:
    """The gate stays size-independent: each break is rejected for N=3..6."""
    for tamper in (
        _inject_formula,
        _remove_chart,
        lambda p: _break_attribution(p, sheet=SHEET_OFFER, variant="hyperlink_repointed"),
    ):
        path = _build_report(tmp_path, n)
        assert is_valid_report_xlsx(path) is True
        tamper(path)
        assert is_valid_report_xlsx(path) is False
        path.unlink()


# --------------------------------------------------------------------------
# 7. direct unit coverage of the shared validator
# --------------------------------------------------------------------------


@pytest.mark.parametrize("n", SIZES)
def test_validator_accepts_valid_workbook_without_mutating_it(tmp_path: Path, n: int) -> None:
    """Read-only on the happy path: returns None and leaves the bytes alone."""
    path = _build_report(tmp_path, n)
    before = _digest(path)
    assert validate_saved_report_workbook(path) is None
    assert _digest(path) == before
    assert is_valid_report_xlsx(path) is True
    assert _digest(path) == before


def _tampering_cases() -> list[tuple[str, Callable[[Path], None]]]:
    cases: list[tuple[str, Callable[[Path], None]]] = [
        ("formula", _inject_formula),
        ("chart_removed", _remove_chart),
    ]
    for sheet, label in ((SHEET_OFFER, "offer"), (SHEET_ANALYSIS, "analysis")):
        for variant in ("text", "hyperlink_removed", "hyperlink_repointed"):
            cases.append(
                (
                    f"attribution_{variant}_on_{label}",
                    lambda path, sheet=sheet, variant=variant: _break_attribution(
                        path, sheet=sheet, variant=variant
                    ),
                )
            )
    return cases


@pytest.mark.parametrize(
    ("case", "tamper"),
    _tampering_cases(),
    ids=[name for name, _ in _tampering_cases()],
)
def test_validator_rejects_tampering_without_mutating_it(
    tmp_path: Path,
    case: str,
    tamper: Callable[[Path], None],
) -> None:
    """Every tampering class raises ReportError, and nothing is written back."""
    path = _build_report(tmp_path, 3)
    tamper(path)
    tampered = _digest(path)

    with pytest.raises(ReportError):
        validate_saved_report_workbook(path)

    assert _digest(path) == tampered, f"{case}: validation must not rewrite the file"
    assert is_valid_report_xlsx(path) is False
    assert _digest(path) == tampered


def test_validator_rejects_sheet_tampering(tmp_path: Path) -> None:
    """The pre-existing sheet contract still holds inside the shared validator."""
    removed = _build_report(tmp_path, 3)
    _tamper(removed, lambda wb: wb.remove(wb[SHEET_ANALYSIS]))
    with pytest.raises(ReportError):
        validate_saved_report_workbook(removed)
    assert is_valid_report_xlsx(removed) is False

    reordered = _build_report(tmp_path, 4)

    def _swap(wb: openpyxl.Workbook) -> None:
        wb.move_sheet(wb[SHEET_OFFER], offset=1)

    _tamper(reordered, _swap)
    reopened = openpyxl.load_workbook(reordered)
    try:
        assert set(reopened.sheetnames) == set(SHEET_NAMES)
        assert tuple(reopened.sheetnames) != tuple(SHEET_NAMES)
    finally:
        reopened.close()
    with pytest.raises(ReportError):
        validate_saved_report_workbook(reordered)
    assert is_valid_report_xlsx(reordered) is False


@pytest.mark.parametrize(
    ("case", "tamper"),
    [
        ("wrong_title", _wrong_chart_title),
        ("unrelated_chart", _replace_with_unrelated_chart),
        ("repointed_title", lambda path: _repoint_chart_reference(path, "title")),
        ("repointed_values", lambda path: _repoint_chart_reference(path, "values")),
        (
            "repointed_categories",
            lambda path: _repoint_chart_reference(path, "categories"),
        ),
        ("too_many_series", _add_too_many_series),
        (
            "competing_title_literal",
            lambda path: _add_competing_chart_source(path, "title"),
        ),
        (
            "competing_value_literal",
            lambda path: _add_competing_chart_source(path, "values"),
        ),
        (
            "competing_category_literal",
            lambda path: _add_competing_chart_source(path, "categories"),
        ),
    ],
)
def test_validator_rejects_unrelated_dr_chart_contract(
    tmp_path: Path,
    case: str,
    tamper: Callable[[Path], None],
) -> None:
    """A chart-looking object cannot stand in for the saved DR sample chart."""
    path = _build_report(tmp_path, 3)
    tamper(path)
    tampered = _digest(path)

    with pytest.raises(ReportError):
        validate_saved_report_workbook(path)

    assert is_valid_report_xlsx(path) is False
    assert _digest(path) == tampered, f"{case}: validator must remain read-only"
