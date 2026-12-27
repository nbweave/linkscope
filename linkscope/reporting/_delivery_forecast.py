# -*- coding: utf-8 -*-
"""Baseline and tariff forecast worksheets."""

from __future__ import annotations

from math import isfinite
from typing import Any, Mapping, Sequence

from openpyxl.utils import get_column_letter
from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.forecast.policy import document_display_policy_is_intact
from linkscope.modules._client_numbers import (
    _number,
    display_counts,
    display_numbers,
    workbook_number_format,
)
from linkscope.modules.texts import BASE_POTENTIAL_LABEL, format_named_value
from linkscope.reporting.contracts import (
    DEFAULT_SCENARIO_WEIGHTS,
    FORECAST_TEMPLATE_DISCLAIMER,
    SCENARIO_IDS,
    SCENARIO_LABELS,
    SHEET_FORECAST,
    SHEET_FORECAST_LINKS,
    TARIFF_LABELS,
    tariff_display_meta,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.styles import (
    FILL_DATA,
    FILL_HDR,
    FILL_LBL,
    cell,
    column_width,
    wrapped_height,
)


SCENARIO_SHARE_NOUN = "доля сценария"
SCENARIO_SHARE_NOUN_PLURAL = "доли сценариев"
SCENARIO_SHARE_NOTE = (
    "Доли сценариев в заголовках таблицы показывают распределение сценариев, "
    "принятое для планирования, и не являются измеренной вероятностью."
)
# The slower scenarios start later by design. On a zero baseline their first
# months print as exact zeros, which a reader skimming the table takes for
# missing data, so the table says where each column leaves zero.
DELAYED_START_LABEL = "Первый месяц с ненулевым значением"
DELAYED_START_ABSENT = "нет в таблице"
DELAYED_START_NOTE = (
    "Нули в начале столбца показывают более поздний старт сценария в расчёте, "
    "а не отсутствие данных."
)


def _potential_only_text(forecast: Mapping[str, Any]) -> str:
    raw_ratio = forecast.get("potential_ratio")
    ratio = _number(raw_ratio)
    current = _number(forecast.get("current_organic_traffic"))
    achievable = _number(forecast.get("achievable_organic_traffic"))
    current_is_zero = current is not None and current == 0
    ratio_unusable = ratio is None
    ratio_text = display_numbers({"ratio": raw_ratio}, anchors=(0, 1))["ratio"]
    traffic = display_counts({
        "current": forecast.get("current_organic_traffic"),
        "achievable": forecast.get("achievable_organic_traffic"),
    })
    if current_is_zero:
        lead = "Относительный рост от нулевого текущего трафика не рассчитывается."
    elif ratio_unusable:
        lead = f"{BASE_POTENTIAL_LABEL} недоступно."
    else:
        lead = f"{BASE_POTENTIAL_LABEL}: {ratio_text}."
    parts = [
        lead,
        f"Помесячные числа и {SCENARIO_SHARE_NOUN_PLURAL} не выводятся в сохранённом расчёте. "
        "Эта оценка не определяет срок достижения результата.",
    ]
    if current is not None:
        parts.append(f"Текущий трафик: {traffic['current']} переходов из поиска в месяц.")
    if achievable is not None:
        parts.append(
            f"Исходный расчётный трафик по модели: {traffic['achievable']} "
            "переходов из поиска в месяц."
        )
    # Machine withholding details remain in forecast.json, not in client prose.
    return " ".join(parts)


def _scenario_weights(forecast: Mapping[str, Any]) -> dict[str, float]:
    """Weights from forecast.json.

    An absent ``scenario_weights`` is sanctioned by forecast.schema.json and
    falls back to the published display defaults. A present but invalid object
    is a schema violation: it fails closed instead of masking a contradiction
    between the document and the rendered share.
    """
    if "scenario_weights" not in forecast:
        return dict(DEFAULT_SCENARIO_WEIGHTS)
    raw = forecast["scenario_weights"]
    if raw is None:
        raise ReportError("forecast.scenario_weights не может быть null (None)")
    if not isinstance(raw, Mapping):
        raise ReportError(
            f"forecast.scenario_weights должен быть объектом, получено {type(raw).__name__}"
        )
    raw_keys = set(raw.keys())
    expected_keys = set(SCENARIO_IDS)
    missing = sorted(expected_keys - raw_keys)
    if missing:
        raise ReportError(
            f"forecast.scenario_weights не содержит обязательные сценарии: {', '.join(missing)}"
        )
    extra = sorted(str(k) for k in (raw_keys - expected_keys))
    if extra:
        raise ReportError(
            f"forecast.scenario_weights содержит неизвестные сценарии: {', '.join(extra)}"
        )
    out: dict[str, float] = {}
    for scenario_id in SCENARIO_IDS:
        value = raw[scenario_id]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ReportError(f"доля сценария {scenario_id!r} не число: {type(value).__name__}")
        number = float(value)
        if not isfinite(number) or not 0.0 <= number <= 1.0:
            raise ReportError(f"доля сценария {scenario_id!r} вне диапазона 0..1: {number}")
        out[scenario_id] = number
    return out


def _weight_text(value: float) -> str:
    percent = value * 100.0
    rounded = round(percent)
    if abs(percent - rounded) < 1e-9:
        return f"{int(rounded)}%"
    return f"{percent:.1f}".replace(".", ",") + "%"


def _scenario_header(scenario_id: str, weights: Mapping[str, float]) -> str:
    """Scenario column header carrying its planning share."""
    return (
        f"{SCENARIO_LABELS[scenario_id]} "
        f"({SCENARIO_SHARE_NOUN} {_weight_text(weights[scenario_id])})"
    )


def _scenario_series(scenario_set: Mapping[str, Any], scenario_id: str) -> Sequence[Any]:
    return (scenario_set.get(scenario_id) or {}).get("monthly_organic_traffic") or []


def _first_nonzero_month(values: Sequence[Any]) -> int | None:
    """Index of the first month the series leaves zero, or None if it never does."""
    for month_index, value in enumerate(values):
        number = _number(value)
        if number is not None and number != 0:
            return month_index
    return None


def _has_delayed_start(scenario_set: Mapping[str, Any]) -> bool:
    """True when a scenario column opens with a run of zeros past the current month.

    The delayed start is a modelled property of the slower scenarios, but on a
    zero-traffic baseline it reads as an empty column next to a populated one.
    Only that case is annotated: where the series opens at the current traffic
    instead of zero the misreading cannot happen, and the extra row would be
    noise.
    """
    for scenario_id in SCENARIO_IDS:
        values = _scenario_series(scenario_set, scenario_id)
        if len(values) < 2:
            continue
        start = _first_nonzero_month(values)
        if start is None or start >= 2:
            return True
    return False


def _write_delayed_start_row(
    ws: Worksheet, row: int, scenario_set: Mapping[str, Any]
) -> int:
    """Name the first non-zero month of every scenario, right under the header.

    The month is read back out of the same series the table prints, so the row
    cannot drift away from the cells below it.
    """
    cell(ws, f"A{row}", DELAYED_START_LABEL, fill=FILL_LBL, align="center", wrap=True)
    for i, scenario_id in enumerate(SCENARIO_IDS):
        start = _first_nonzero_month(_scenario_series(scenario_set, scenario_id))
        text = DELAYED_START_ABSENT if start is None else f"месяц {start}"
        cell(
            ws,
            f"{get_column_letter(2 + i)}{row}",
            text,
            fill=FILL_LBL,
            align="center",
            wrap=True,
        )
    # The label is the longest text in the row and wraps inside column A.
    ws.row_dimensions[row].height = wrapped_height(
        DELAYED_START_LABEL, column_width(ws, 1), minimum=32.0
    )
    return row + 1


def _write_scenario_notes(ws: Worksheet, row: int, *, delayed: bool) -> int:
    """Read the shares as planning shares, and the leading zeros as a late start."""
    notes = [SCENARIO_SHARE_NOTE]
    if delayed:
        notes.append(DELAYED_START_NOTE)
    for note in notes:
        ws.merge_cells(start_row=row, start_column=1, end_row=row + 1, end_column=5)
        cell(ws, f"A{row}", note, border=False, wrap=True, align="left")
        merged_width = sum(column_width(ws, column) for column in range(1, 6))
        ws.row_dimensions[row].height = wrapped_height(note, merged_width, minimum=32.0)
        row += 2
    return row


def _write_forecast_disclaimer(ws: Worksheet, row: int) -> int:
    ws.merge_cells(start_row=row, start_column=1, end_row=row + 2, end_column=5)
    cell(
        ws,
        f"A{row}",
        FORECAST_TEMPLATE_DISCLAIMER,
        border=False,
        wrap=True,
        align="left",
    )
    ws.row_dimensions[row].height = 56
    return row + 3


def _write_zero_start_note(
    ws: Worksheet, row: int, forecast: Mapping[str, Any]
) -> int:
    current = _number(forecast.get("current_organic_traffic"))
    if current is None or current != 0:
        return row
    note = (
        f"Текущий трафик: {format_named_value(current)} переходов из поиска в месяц. "
        "Прогноз показан в абсолютных месячных значениях и начинается с этого уровня. "
        "Относительный рост от нулевого значения не рассчитывается."
    )
    ws.merge_cells(start_row=row, start_column=1, end_row=row + 1, end_column=5)
    cell(ws, f"A{row}", note, border=False, wrap=True, align="left")
    merged_width = sum(column_width(ws, column) for column in range(1, 6))
    ws.row_dimensions[row].height = wrapped_height(note, merged_width, minimum=48.0)
    return row + 2


def _forecast_mode(forecast: Mapping[str, Any]) -> Any:
    """Keep new policy markers coherent before rendering their explanation."""
    mode = forecast.get("forecast_mode")
    if forecast.get("schema_version") != "3.0.0":
        return mode
    policy = forecast.get("display_policy")
    if not isinstance(policy, Mapping):
        raise ReportError("forecast.display_policy обязателен для версии 3.0.0")
    threshold = _number(policy.get("potential_threshold"))
    if (
        mode != "full"
        or policy.get("id") != "finite_monthly_series_v1"
        or threshold is None
        or threshold <= 0
        or not isinstance(policy.get("high_potential"), bool)
    ):
        raise ReportError("forecast.display_policy не соответствует полному прогнозу")
    if not document_display_policy_is_intact(forecast):
        raise ReportError("forecast.display_policy не согласован с расчётным основанием предупреждения")
    return mode


def _write_high_potential_note(
    ws: Worksheet, row: int, forecast: Mapping[str, Any]
) -> int:
    policy = forecast.get("display_policy")
    if not isinstance(policy, Mapping) or not policy.get("high_potential"):
        return row
    threshold = display_numbers(
        {"threshold": policy["potential_threshold"]}, anchors=(0, 1)
    )["threshold"]
    note = (
        "Отношение промежуточной оценки трафика к текущему уровню превышает "
        "настроенный порог предупреждения хотя бы в одном расчётном месяце. "
        f"Порог предупреждения по этому отношению: {threshold}. "
        "Помесячные сценарии показаны полностью. "
        "Порог служит предупреждением об ограничениях модели. Базовое отношение "
        "потенциала к текущему трафику не является верхней границей сценариев."
    )
    ws.merge_cells(start_row=row, start_column=1, end_row=row + 2, end_column=5)
    cell(ws, f"A{row}", note, border=False, wrap=True, align="left")
    width = sum(column_width(ws, column) for column in range(1, 6))
    ws.row_dimensions[row].height = wrapped_height(note, width, minimum=48.0)
    return row + 3


def _write_potential_block(ws: Worksheet, row: int, title: str, text: str) -> int:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
    cell(ws, f"A{row}", title, bold=True, fill=FILL_HDR)
    row += 1
    ws.merge_cells(start_row=row, start_column=1, end_row=row + 3, end_column=5)
    cell(ws, f"A{row}", text, wrap=True, align="left")
    ws.row_dimensions[row].height = 72
    return row + 5


def _write_monthly_table(
    ws: Worksheet,
    row: int,
    title: str,
    scenario_set: Mapping[str, Any],
    weights: Mapping[str, float],
    *,
    allow_signed: bool = False,
) -> int:
    series: dict[str, Sequence[Any]] = {}
    for scenario_id in SCENARIO_IDS:
        scenario = scenario_set.get(scenario_id)
        monthly = scenario.get("monthly_organic_traffic") if isinstance(scenario, Mapping) else None
        if (
            not isinstance(monthly, (list, tuple))
            or len(monthly) != 13
            or any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or _number(value) is None
                or (value < 0 and not allow_signed)
                for value in monthly
            )
        ):
            qualifier = "конечных" if allow_signed else "конечных неотрицательных"
            raise ReportError(f"{title}/{scenario_id}: требуется 13 {qualifier} значений")
        series[scenario_id] = monthly
    ws.merge_cells(
        start_row=row,
        start_column=1,
        end_row=row,
        end_column=1 + len(SCENARIO_IDS),
    )
    cell(ws, f"A{row}", title, bold=True, fill=FILL_HDR)
    row += 1
    cell(ws, f"A{row}", "Месяц", bold=True, fill=FILL_LBL, align="center")
    for i, scenario_id in enumerate(SCENARIO_IDS):
        cell(
            ws,
            f"{get_column_letter(2 + i)}{row}",
            _scenario_header(scenario_id, weights),
            bold=True,
            fill=FILL_LBL,
            align="center",
            wrap=True,
        )
    ws.row_dimensions[row].height = 64.0
    row += 1
    if _has_delayed_start(scenario_set):
        row = _write_delayed_start_row(ws, row, scenario_set)
    for month_index in range(13):
        label = "0 (текущее)" if month_index == 0 else str(month_index)
        cell(ws, f"A{row}", label, fill=FILL_LBL, align="center")
        displays = display_counts(
            {
                scenario_id: values[month_index]
                for scenario_id, values in series.items()
            }
        )
        for i, scenario_id in enumerate(SCENARIO_IDS):
            values = series[scenario_id]
            value = values[month_index]
            cell(
                ws,
                f"{get_column_letter(2 + i)}{row}",
                value,
                fill=FILL_DATA,
                align="center",
                numfmt=workbook_number_format(displays[scenario_id]),
            )
        row += 1
    return row + 2


def render_forecast(wb: Workbook, forecast: Mapping[str, Any]) -> Worksheet:
    """Render the baseline forecast or its potential-only explanation."""
    weights = _scenario_weights(forecast)
    ws = wb.create_sheet(SHEET_FORECAST)
    for col in range(1, 6):
        ws.column_dimensions[get_column_letter(col)].width = 22
    mode = _forecast_mode(forecast)
    if mode == "potential_only":
        row = _write_potential_block(
            ws,
            1,
            "Прогноз (только потенциал)",
            _potential_only_text(forecast),
        )
        _write_forecast_disclaimer(ws, row)
        return ws
    if mode != "full":
        raise ReportError(f"forecast.forecast_mode={mode!r} не поддерживается")
    baseline = forecast.get("baseline") or {}
    row = _write_monthly_table(
        ws,
        1,
        "Исходный прогноз без закупки ссылок",
        baseline,
        weights,
        allow_signed=forecast.get("schema_version") in {"1.0.0", "2.0.0"},
    )
    row = _write_scenario_notes(ws, row, delayed=_has_delayed_start(baseline))
    row = _write_high_potential_note(ws, row, forecast)
    row = _write_forecast_disclaimer(ws, row)
    _write_zero_start_note(ws, row, forecast)
    return ws


def render_forecast_links(
    wb: Workbook,
    forecast: Mapping[str, Any],
    *,
    tariffs: Mapping[str, Any] | None = None,
) -> Worksheet:
    """Render all tariff forecasts or the potential-only explanation."""
    weights = _scenario_weights(forecast)
    ws = wb.create_sheet(SHEET_FORECAST_LINKS)
    for col in range(1, 6):
        ws.column_dimensions[get_column_letter(col)].width = 22
    mode = _forecast_mode(forecast)
    if mode == "potential_only":
        row = _write_potential_block(
            ws,
            1,
            "Прогноз с учётом ссылок (только потенциал)",
            _potential_only_text(forecast),
        )
        _write_forecast_disclaimer(ws, row)
        return ws
    if mode != "full":
        raise ReportError(f"forecast.forecast_mode={mode!r} не поддерживается")
    by_tariff = forecast.get("by_tariff") or {}
    if tariffs is not None:
        meta = tariff_display_meta(tariffs)
        order = [tid for tid in meta.tier_order if tid in by_tariff] or list(by_tariff.keys())
        labels = meta.tier_labels
    else:
        order = list(by_tariff.keys())
        labels = {
            tid: TARIFF_LABELS.get(tid, tid.replace("_", " ").title())
            for tid in order
        }
    row = 1
    delayed = False
    for tariff_id in order:
        label = labels.get(tariff_id, TARIFF_LABELS.get(tariff_id, tariff_id))
        title = f"Прогноз с учётом тарифа {label}"
        scenario_set = by_tariff.get(tariff_id) or {}
        delayed = delayed or _has_delayed_start(scenario_set)
        row = _write_monthly_table(
            ws,
            row,
            title,
            scenario_set,
            weights,
            allow_signed=forecast.get("schema_version") in {"1.0.0", "2.0.0"},
        )
    row = _write_scenario_notes(ws, row, delayed=delayed)
    row = _write_high_potential_note(ws, row, forecast)
    row = _write_forecast_disclaimer(ws, row)
    _write_zero_start_note(ws, row, forecast)
    return ws
