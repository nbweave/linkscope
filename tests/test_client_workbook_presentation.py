# -*- coding: utf-8 -*-
"""Artifact-level presentation contract of the client workbook.

Both checks run against a real offline pipeline artifact, not against a
renderer in isolation, because both defects were only visible in the produced
cells.

F-02, TZ 8.2 РЕШЕНО "Вероятности показываются клиенту": the four
scenario weights must be visible on the two full-mode forecast worksheets.
TZ 8.2 holds the word "вероятность" back until the retrospective check of
policy and proposes naming them scenario shares in the client file, so both
full sheets and the potential-only block use the one noun "доля сценария".

F-03, TZ 1.4 / 10.6 РЕШЕНО "пока только русский" together with TZ 11.1
"формируемая версия и есть клиентская": every description on the
Предупреждения sheet is Russian presentation text. The English machine-readable
detail stays in run.json and in the stage documents.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterator

import openpyxl
import pytest

from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.reporting.contracts import SHEET_FORECAST, SHEET_FORECAST_LINKS
from linkscope.reporting.warnings import SHEET_WARNINGS, english_phrase
from tests.offline_ahrefs import block_sockets

CLIENT = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")

_CYRILLIC = re.compile("[А-Яа-яЁё]")
# The detector is the production one, so the sheet and the renderer cannot
# drift apart: a lone contract identifier inside Russian copy is allowed, a run
# of English words joined by spaces or punctuation is not.
_english_prose = english_phrase


@pytest.fixture(scope="module")
def artifact(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """One canonical N=3 offline run shared by the checks below."""
    outdir = tmp_path_factory.mktemp("client-presentation")
    with block_sockets():
        result = run_pipeline(
            CLIENT,
            list(RIVALS),
            outdir=outdir,
            source="fixture",
            geo="tier1",
            vertical="standard",
            country_code="US",
            run_id="PRESENTATION",
        )
    assert result.status is not ResultStatus.FAILED
    assert result.provisional_report_path is not None
    workbook = openpyxl.load_workbook(result.provisional_report_path)
    yield {
        "workbook": workbook,
        "run": json.loads((outdir / "run.json").read_text(encoding="utf-8")),
        "forecast": json.loads((outdir / "forecast.json").read_text(encoding="utf-8")),
    }
    workbook.close()


def _rows(ws: Any) -> list[list[Any]]:
    return [
        [ws.cell(row, col).value for col in range(1, ws.max_column + 1)]
        for row in range(1, ws.max_row + 1)
    ]


# ---------------------------------------------------------------------------
# F-02 scenario weights
# ---------------------------------------------------------------------------


def test_forecast_json_still_carries_the_four_weights(artifact: dict[str, Any]) -> None:
    """The JSON contract is unchanged; only the workbook gained a view of it."""
    weights = artifact["forecast"]["scenario_weights"]
    assert weights == {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
        "optimistic": 0.20,
    }


_EXPECTED_HEADER = [
    "Очень пессимистичный (доля сценария 5%)",
    "Пессимистичный (доля сценария 20%)",
    "Реалистичный (доля сценария 55%)",
    "Оптимистичный (доля сценария 20%)",
]


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_full_forecast_sheets_show_the_scenario_probabilities(
    artifact: dict[str, Any], sheet: str
) -> None:
    """TZ 8.2: the four probabilities are visible to the client.

    The parenthetical form is source parity: the target template writes it in
    Прогноз!A8/F8/K8/P8 and all eleven delivered 2026-08-27 forecast workbooks
    repeat it in row 2.

    Falsifier: before the fix neither forecast worksheet contained any of the
    four values, although forecast.json carried scenario_weights and the
    reporting facade already exported DEFAULT_SCENARIO_WEIGHTS.
    """
    ws = artifact["workbook"][sheet]
    headers = [row[1:5] for row in _rows(ws) if row and row[0] == "Месяц"]
    assert headers, "no scenario header row on the sheet"
    for header in headers:
        assert header == _EXPECTED_HEADER


def test_probabilities_are_not_shown_where_they_are_withheld(
    tmp_path: Any,
) -> None:
    """Potential-only wording stays truthful: no probabilities are rendered."""
    from tests.test_report import _build

    wb, _analysis, _ = _build(tmp_path, 3, forecast_mode="potential_only")
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        ws = wb[name]
        blob = " ".join(str(cell) for row in _rows(ws) for cell in row if cell is not None)
        assert "доля сценария 5%" not in blob
        assert "доли сценариев" in blob
        assert "вероятн" not in blob


def test_month_grid_did_not_move(artifact: dict[str, Any]) -> None:
    """Probabilities live in the header: the monthly grid keeps its anchors."""
    ws = artifact["workbook"][SHEET_FORECAST]
    assert ws["A1"].value == "Исходный прогноз без закупки ссылок"
    assert ws["A3"].value == "0 (текущее)"
    assert isinstance(ws["B3"].value, (int, float))


# ---------------------------------------------------------------------------
# F-03 Russian-only warnings sheet
# ---------------------------------------------------------------------------


def test_warnings_sheet_descriptions_are_russian(artifact: dict[str, Any]) -> None:
    """no English prose in the client-visible description column.

    Falsifier: before the fix this sheet carried, among others,
    "age missing; excluded from the mean, zero is not substituted (TZ 3.6)",
    "K_assortment will be 1 in module 5 (TZ 3.6)" and
    "type mix left the target shares by more than 10 pp".
    """
    ws = artifact["workbook"][SHEET_WARNINGS]
    offenders: list[tuple[str, str]] = []
    for row in _rows(ws)[3:]:
        description = row[2]
        if not isinstance(description, str) or not description.strip():
            continue
        if not _CYRILLIC.search(description):
            offenders.append((str(row[0]), description))
            continue
        phrase = _english_prose(description)
        if phrase is not None:
            offenders.append((str(row[0]), phrase))
    assert offenders == []


def test_warnings_sheet_objects_use_approved_russian_labels(
    artifact: dict[str, Any],
) -> None:
    """Tariff identifiers in the object column use the client-facing labels."""
    ws = artifact["workbook"][SHEET_WARNINGS]
    objects = {row[1] for row in _rows(ws)[3:] if isinstance(row[1], str)}
    assert not (objects & {"starter", "standard", "growth", "scale"})
    assert "Starter" in objects


def test_warnings_sheet_keeps_every_diagnostic_code(artifact: dict[str, Any]) -> None:
    """The code column is required by TZ 11.2, not a leftover of English copy.

    TZ 11.2 defines this sheet as "код, объект и описание каждой диагностики
    прогона", so the code is one of three mandated columns. TZ 12.4 defines the
    vocabulary itself as those exact upper-case identifiers, written that way
    inside the Russian contract. "пока только русский" appears in TZ
    1.4 under what the product does not do (other output languages) and in TZ
    10.3 under tone, i.e. it governs generated prose, not machine identifiers.
    Localising or dropping the code would break TZ 11.2 and the one-to-one link
    to run.json; the Russian human-readable text lives in the description
    column instead.
    """
    ws = artifact["workbook"][SHEET_WARNINGS]
    sheet_codes = {row[0] for row in _rows(ws)[3:] if isinstance(row[0], str)}
    run_codes = {item["code"] for item in artifact["run"]["diagnostics"]}
    assert run_codes
    assert run_codes <= sheet_codes
    # Every rendered code is a TZ 12.4 vocabulary member, never invented copy.
    assert sheet_codes <= {code.value for code in DiagnosticCode}


def test_each_sheet_code_carries_russian_text_beside_it(
    artifact: dict[str, Any],
) -> None:
    """One-to-one traceability: code for the engineer, Russian for the reader."""
    ws = artifact["workbook"][SHEET_WARNINGS]
    for row in _rows(ws)[3:]:
        if not isinstance(row[0], str) or not row[0]:
            continue
        assert isinstance(row[2], str) and _CYRILLIC.search(row[2]), row[0]


def test_english_detail_survives_in_internal_run_evidence(
    artifact: dict[str, Any],
) -> None:
    """The machine-readable detail is preserved outside the client workbook."""
    messages = [item["message"] for item in artifact["run"]["diagnostics"]]
    assert any("zero is not substituted" in message for message in messages)
    assert any("K_assortment will be 1" in message for message in messages)


def test_every_diagnostic_code_has_russian_presentation_text() -> None:
    """Closed vocabulary: the presentation layer can localise any raised code."""
    from linkscope.reporting.warnings import russian_description

    for code in DiagnosticCode:
        text = russian_description(code.value, "english only message")
        assert _CYRILLIC.search(text), code.value
