# -*- coding: utf-8 -*-
"""The whole-site Ahrefs count stands beside the sample, never as a projection.

The showcase keeps its own sheet; the non-spam basis carries the same row inside
the offer sheet under the tariffs, so it is read there by label.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl.utils import get_column_letter

from linkscope.reporting.contracts import SHEET_OFFER, SHEET_TYPE_SHARES_SHOWCASE
from tests.test_wave10_client_workbook import _showcase_contracts, _write


def _basis_row(ws: Any, label: str) -> int | None:
    """Row of the non-spam basis block carrying this label, or None if absent."""
    for row in range(40, ws.max_row + 1):
        if ws.cell(row, 1).value == label:
            return row
    return None

WHOLE_SITE_NOTE = "Число доменов-доноров у сайта всего взято из Ahrefs отдельно"


def _contracts(*, non_spam_basis: str | None = None, missing_first: bool = False) -> tuple[Any, ...]:
    """Metric shape as analysis.json writes it: no basis key on the non-spam count."""
    analysis, tariffs, forecast, plan = _showcase_contracts()
    subjects = [analysis["client"], *analysis["competitors"]]
    for index, subject in enumerate(subjects):
        metrics = subject.setdefault("metrics", {})
        if missing_first and index == 0:
            metrics["referring_domains"] = {"available": False}
            metrics["referring_domains_non_spam"] = {"available": False}
            continue
        metrics["referring_domains"] = {"available": True, "value": 300 + index}
        non_spam: dict[str, Any] = {"available": True, "value": 10 + index}
        if non_spam_basis is not None:
            non_spam["basis"] = non_spam_basis
        metrics["referring_domains_non_spam"] = non_spam
    return analysis, tariffs, forecast, plan


def _subject_count(contracts: tuple[Any, ...]) -> int:
    return 1 + len(contracts[0]["competitors"])


def test_showcase_row_shows_ordinary_referring_domains_beside_the_sample(tmp_path: Path) -> None:
    contracts = _contracts()
    ws = _write(tmp_path, *contracts)[SHEET_TYPE_SHARES_SHOWCASE]
    assert ws["A11"].value == "Размер выборки, доноров"
    assert ws["A14"].value == "Доменов-доноров у сайта всего по Ahrefs"
    for index in range(_subject_count(contracts)):
        column = get_column_letter(2 + 2 * index)
        assert ws[f"{column}14"].value == 300 + index
        # The share column next to it stays empty: nothing is scaled or divided.
        assert ws[f"{get_column_letter(3 + 2 * index)}14"].value is None
    assert ws.row_dimensions[14].height >= 42.0
    note = ws["A15"].value
    assert WHOLE_SITE_NOTE in note
    assert "Размер всей базы сайта по этой выборке не оценивается." in note


def test_tariff_row_shows_only_exact_population_non_spam_counts(tmp_path: Path) -> None:
    for basis in (None, "exact_population"):
        contracts = _contracts(non_spam_basis=basis)
        ws = _write(tmp_path, *contracts)[SHEET_OFFER]
        row = _basis_row(ws, "Доменов-доноров без спама у сайта всего по Ahrefs")
        assert row is not None
        for index in range(_subject_count(contracts)):
            assert ws.cell(row, 2 + index).value == 10 + index
        assert WHOLE_SITE_NOTE in ws.cell(ws.max_row, 1).value


def test_sampled_non_spam_basis_is_not_shown_as_a_whole_site_count(tmp_path: Path) -> None:
    wb = _write(tmp_path, *_contracts(non_spam_basis="sample"))
    offer = wb[SHEET_OFFER]
    assert _basis_row(offer, "Доменов-доноров без спама у сайта всего по Ahrefs") is None
    assert WHOLE_SITE_NOTE not in offer.cell(offer.max_row, 1).value
    # The sample denominators stay: only the whole-site claim is withheld.
    assert _basis_row(offer, "Доноров в выборке после исключения спама") is not None
    # The ordinary count does not depend on the non-spam basis.
    assert wb[SHEET_TYPE_SHARES_SHOWCASE]["A14"].value == "Доменов-доноров у сайта всего по Ahrefs"


def test_unavailable_count_is_blank_not_zero(tmp_path: Path) -> None:
    ws = _write(tmp_path, *_contracts(missing_first=True))[SHEET_TYPE_SHARES_SHOWCASE]
    assert ws["B14"].value is None
    assert ws["D14"].value == 301


def test_no_metrics_means_no_row_and_the_original_note(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = _showcase_contracts()
    for subject in [analysis["client"], *analysis["competitors"]]:
        subject["metrics"] = {}
    ws = _write(tmp_path, analysis, tariffs, forecast, plan)[SHEET_TYPE_SHARES_SHOWCASE]
    label = "Доменов-доноров у сайта всего по Ahrefs"
    assert not any(ws.cell(row, 1).value == label for row in range(1, ws.max_row + 1))  # no such row anywhere
    assert WHOLE_SITE_NOTE not in ws["A14"].value
