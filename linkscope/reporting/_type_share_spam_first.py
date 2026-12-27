# -*- coding: utf-8 -*-
"""Spam-first type-share partition and the showcase worksheet."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from openpyxl.utils import get_column_letter
from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.reporting._type_share_support import (
    UNDEFINED_SHARE,
    _basis_cell,
    _basis_text,
    _fit_rows,
    _share_cell,
    _subject_metrics,
    _subject_rows,
    _type_share_basis,
    _whole_site_count,
    _write_whole_site_row,
)
from linkscope.reporting.contracts import SHEET_TYPE_SHARES_SHOWCASE, TYPE_SHARE_KEYS
from linkscope.reporting.population_projection import project_nonspam_counts
from linkscope.reporting.styles import (
    FILL_DATA,
    FILL_HDR,
    FILL_LBL,
    cell,
    column_width,
    wrapped_height,
)


# ---- the spam segment: the showcase's one primary exclusive table (SPAM-SEGMENT-REPORTING-20261005) -----------------
# The agency's sample lays type shares out as one partition in which spam is a row of its own. The showcase renders
# exactly that, derived from the two published bases alone; it changes no document and no recognition.

SPAM_FIRST_ROWS: tuple[str, ...] = ("spam", *(key for key, _label in TYPE_SHARE_KEYS))
_SPAM_FIRST_CATEGORIES: tuple[str, ...] = SPAM_FIRST_ROWS[1:]
_SPAM_FIRST_LABELS: dict[str, str] = {"spam": "Спам", **dict(TYPE_SHARE_KEYS)}
SPAM_FIRST_HEADING = "Доли типов: спам отдельным сегментом, витрина анализа"
SPAM_FIRST_NOTE = (
    "Каждый донор выборки учтён один раз: доноры с отметкой спама Ahrefs - только в строке \"Спам\", остальные - "
    "по основному типу, включая \"Прочее\", поэтому строки в сумме дают размер выборки. Спам - отметка Ahrefs, "
    "а не тип размещения: отдельный показ спама не меняет распознавание типов и ничего не говорит о его точности. "
    "Строка \"Прочее среди доноров без спама\" считается от числа доноров без спама. Предупреждения о доле "
    "\"Прочее\" и о доле доноров с определённым типом рассчитываются как раньше, по всем донорам выборки или по "
    "донорам без спама, как сказано в самом предупреждении; сегмент \"Спам\" определённым типом не считается. "
    "Главные страницы - отдельный признак размещения, в это разбиение они не входят и здесь не показаны. Это "
    "выборка, а не весь сайт; средние значения рассчитаны по конкурентам, выборки не объединяются. Если у "
    "сайта выборка пуста, его доля в его столбце не определена и нулём не показывается. Среднее по "
    "конкурентам считается по прежнему правилу: конкурент с пустой выборкой входит в среднее с нулевым "
    "вкладом, если выборка есть хотя бы у одного другого конкурента; если она пуста у всех конкурентов, "
    "средняя доля не определена. Для строки \"Прочее среди доноров без спама\" то же правило действует для "
    "доноров без спама."
)
SPAM_FIRST_WHOLE_SITE_NOTE = (
    " Число доменов-доноров у сайта всего взято из Ahrefs отдельно; количества и доли выборки на него не "
    "пересчитываются. Размер всей базы сайта по этой выборке не оценивается."
)
SPAM_FIRST_NO_DATA = (
    "Нет данных о классифицированной выборке доноров. Это не означает, что у сайта нет ссылок."
)
SPAM_FIRST_REFUSED = (
    "Таблицу нельзя построить: доли со спамом и без спама не согласованы между собой. "
    "Числа не показаны, чтобы не выдать неточные значения за измеренные."
)


class SpamFirstRefused(ValueError):
    """The two share bases cannot be combined faithfully; nothing is rendered from them."""


def _spam_first_count(entry: Any, what: str) -> int:
    count = entry.get("count") if isinstance(entry, Mapping) else None
    if type(count) is not int or count < 0:  # a bool, a float or a missing count is no measured count
        raise SpamFirstRefused(f"{what}: the count is missing, not a whole number, or negative")
    return count


def _spam_first_subjects(basis: Mapping[str, Any], name: str) -> dict[str, Mapping[str, Any]]:
    """The basis' subjects by domain, client first, then the competitors in order; each domain once."""
    client, competitors = basis.get("client"), basis.get("competitors")
    if not isinstance(client, Mapping) or not isinstance(competitors, list) or not all(
            isinstance(item, Mapping) for item in competitors):
        raise SpamFirstRefused(f"{name}: the client or the competitors are not subject records")
    subjects: dict[str, Mapping[str, Any]] = {}
    for subject in (client, *competitors):
        domain = subject.get("domain")
        if not isinstance(domain, str) or not domain:
            raise SpamFirstRefused(f"{name}: a subject has no domain")
        if domain in subjects:
            raise SpamFirstRefused(f"{name}: {domain} appears twice")
        subjects[domain] = subject
    return subjects


def _spam_first_row(shown: Mapping[str, Any], tariff: Mapping[str, Any]) -> dict[str, Any]:
    domain = shown["domain"]
    shown_categories, tariff_categories = shown.get("categories"), tariff.get("categories")
    if not isinstance(shown_categories, Mapping) or not isinstance(tariff_categories, Mapping):
        raise SpamFirstRefused(f"{domain}: the categories are missing")
    sample = sum(_spam_first_count(shown_categories.get(key), f"{domain} with_spam {key}")
                 for key in _SPAM_FIRST_CATEGORIES)
    counts = {"spam": _spam_first_count(shown.get("spam"), f"{domain} spam"),
              **{key: _spam_first_count(tariff_categories.get(key), f"{domain} without_spam {key}")
                 for key in _SPAM_FIRST_CATEGORIES}}
    nonspam = sum(counts[key] for key in _SPAM_FIRST_CATEGORIES)
    for key in _SPAM_FIRST_CATEGORIES:  # a non-spam donor of a type is a donor of that type in with_spam too
        if counts[key] > shown_categories[key]["count"]:
            raise SpamFirstRefused(f"{domain}: {counts[key]} non-spam {key} donors exceed the {key} donors of the sample")
    if counts["spam"] + nonspam != sample:
        raise SpamFirstRefused(f"{domain}: spam {counts['spam']} and non-spam {nonspam} do not make the sample {sample}")
    return {"domain": domain, "sample": sample, "counts": counts,
            "shares": {key: (counts[key] / sample if sample else None) for key in SPAM_FIRST_ROWS},
            "nonspam": nonspam,
            "nonspam_other": {"count": counts["other"], "share": counts["other"] / nonspam if nonspam else None}}


def _spam_first_average(rows: Sequence[Mapping[str, Any]], tariff: Mapping[str, Any]) -> dict[str, Any] | None:
    """The analysis' own mean rule (_average_category_shares): every competitor's share, an undefined one as 0.0,
    divided by the number of competitors; never pooled, never the client. The non-spam "other" average is the one
    the analysis recorded for the tariff view, shown as recorded, as the tariff renderer shows it."""
    if not rows:
        return None
    n = len(rows)
    recorded = tariff.get("competitor_average")
    other = recorded.get("other") if isinstance(recorded, Mapping) else None
    return {"subjects": n, "sampled": sum(1 for row in rows if row["sample"] > 0),
            "sample": sum(row["sample"] for row in rows) / n,
            "nonspam": sum(row["nonspam"] for row in rows) / n,
            "counts": {key: sum(row["counts"][key] for row in rows) / n for key in SPAM_FIRST_ROWS},
            "shares": {key: sum(row["shares"][key] or 0.0 for row in rows) / n for key in SPAM_FIRST_ROWS},
            "nonspam_other": dict(other) if isinstance(other, Mapping) else None}


def spam_first_partition(analysis: Mapping[str, Any]) -> dict[str, Any] | None:
    """Each subject's spam-first partition from the two published bases alone: spam = with_spam's spam count, each
    type = without_spam's count of it, so the rows sum to the with_spam sample (checked). None when either basis is
    missing; SpamFirstRefused when the bases disagree on subjects or carry an invalid or inconsistent count. Reads
    only; nothing is manufactured, rebalanced, pooled or projected."""
    bag = analysis.get("type_shares") if isinstance(analysis, Mapping) else None
    if not isinstance(bag, Mapping):
        return None
    shown, tariff = bag.get("with_spam"), bag.get("without_spam")
    if not isinstance(shown, Mapping) or not isinstance(tariff, Mapping) or not shown or not tariff:
        return None
    shown_by, tariff_by = _spam_first_subjects(shown, "with_spam"), _spam_first_subjects(tariff, "without_spam")
    if shown["client"]["domain"] != tariff["client"]["domain"] or set(shown_by) != set(tariff_by):
        raise SpamFirstRefused("the two bases name different subjects")
    rows = [_spam_first_row(shown_by[domain], tariff_by[domain]) for domain in shown_by]
    return {"client": rows[0], "competitors": rows[1:], "competitor_average": _spam_first_average(rows[1:], tariff)}


def _spam_first_values(ws: Worksheet, row: int, label: str, cells: Sequence[tuple[Any, Any]],
                       share_format: bool = True) -> None:
    cell(ws, f"A{row}", label, fill=FILL_LBL, wrap=True)
    for index, (count, share) in enumerate(cells):
        column = 2 + 2 * index
        cell(ws, f"{get_column_letter(column)}{row}", count, fill=FILL_DATA, align="center",
             numfmt="#,##0.00" if isinstance(count, float) else None)
        if share_format:
            measured = isinstance(share, (int, float)) and not isinstance(share, bool)
            cell(ws, f"{get_column_letter(column + 1)}{row}", share if measured else UNDEFINED_SHARE,
                 fill=FILL_DATA, align="center", numfmt="0.0%" if measured else None)


def render_type_shares_spam_first_block(ws: Worksheet, analysis: Mapping[str, Any], *, start_row: int) -> int:
    """Write the spam-first block from start_row down on an already rendered sheet and return the first
    free row after it. Nothing above start_row is written. SpamFirstRefused propagates before anything is written."""
    if type(start_row) is not int or start_row < 1:
        raise ValueError("start_row must be a positive row number")
    partition = spam_first_partition(analysis)
    cell(ws, f"A{start_row}", SPAM_FIRST_HEADING, bold=True, fill=FILL_HDR, border=False)
    if partition is None:
        _basis_text(ws, start_row + 1, SPAM_FIRST_NO_DATA, 4)
        return start_row + 2
    subjects = [partition["client"], *partition["competitors"]]
    average = partition["competitor_average"]
    header = start_row + 1
    cell(ws, f"A{header}", "Тип", bold=True, fill=FILL_LBL, align="center", wrap=True)
    titles = [f"{subject['domain']}\n{label}" for subject in subjects
              for label in ("Доноры в выборке, шт.", "Доля в выборке")]
    if average is not None:
        titles.extend(("Среднее по конкурентам, шт. в выборке", "Средняя доля по конкурентам"))
    for column, title in enumerate(titles, start=2):
        cell(ws, f"{get_column_letter(column)}{header}", title, bold=True, fill=FILL_LBL, align="center", wrap=True)
        ws.column_dimensions[get_column_letter(column)].width = 20.0
    # measured after the widths are assigned: a long domain must not be clipped
    ws.row_dimensions[header].height = max(
        wrapped_height(str(ws.cell(header, column).value), column_width(ws, column), minimum=72.0)
        for column in range(1, 2 + len(titles))
    )

    def with_average(per_subject: list[tuple[Any, Any]], mean: tuple[Any, Any]) -> list[tuple[Any, Any]]:
        if average is None:
            return per_subject
        count, share = mean
        return [*per_subject, (count, share if average["sampled"] else None)]

    row = header + 1
    for key in SPAM_FIRST_ROWS:
        cells = [(subject["counts"][key], subject["shares"][key]) for subject in subjects]
        mean = (average["counts"][key], average["shares"][key]) if average is not None else (None, None)
        _spam_first_values(ws, row, _SPAM_FIRST_LABELS[key], with_average(cells, mean))
        row += 1
    sizes = [(subject["sample"], None) for subject in subjects]
    nonspam = [(subject["nonspam"], None) for subject in subjects]
    nonspam_other = [(subject["nonspam_other"]["count"], subject["nonspam_other"]["share"]) for subject in subjects]
    if average is not None:
        sizes.append((average["sample"], None))
        nonspam.append((average["nonspam"], None))
        recorded = average["nonspam_other"] or {}
        # defined as the tariff view defines it: over the competitors that have non-spam donors at all
        defined = any(subject["nonspam"] > 0 for subject in partition["competitors"])
        nonspam_other.append((recorded.get("count"), recorded.get("share") if defined else None))
    _spam_first_values(ws, row, "Размер выборки, доноров", sizes, share_format=False)
    _spam_first_values(ws, row + 1, "Доноров без спама", nonspam, share_format=False)
    _spam_first_values(ws, row + 2, "Прочее среди доноров без спама", nonspam_other)
    row += 3
    note = SPAM_FIRST_NOTE
    if _write_whole_site_row(ws, analysis, "with_spam", subjects, row=row):
        row += 1
        note += SPAM_FIRST_WHOLE_SITE_NOTE
    last_column = 1 + len(titles)
    _fit_rows(ws, header + 1, row - 1, last_column)
    _basis_text(ws, row, note, max(last_column, 4))
    return row + 1


def _has_sample_without_tariff_basis(analysis: Mapping[str, Any]) -> bool:
    bag = analysis.get("type_shares") if isinstance(analysis, Mapping) else None
    if not isinstance(bag, Mapping):
        return False
    shown, tariff = bag.get("with_spam"), bag.get("without_spam")
    return isinstance(shown, Mapping) and bool(shown) and not (isinstance(tariff, Mapping) and tariff)


def _render_nonspam_population_estimate(
    ws: Worksheet, analysis: Mapping[str, Any], *, start_row: int
) -> int:
    """Keep measured sample rows in place and clearly display the whole-site estimate.

    Seven primary clean counts determine composition; spam and homepage overlays
    never enter the coefficient, projected total, or projected type shares.
    No competitor aggregate is manufactured from incomplete projections.
    """
    subjects = _subject_rows(analysis, "without_spam")
    if not subjects:
        return start_row
    metrics = _subject_metrics(analysis)
    keys = tuple(key for key, _label in TYPE_SHARE_KEYS)
    projections = [
        project_nonspam_counts(
            {key: _share_cell((subject.get("categories") or {}).get(key))[0] for key in keys},
            _whole_site_count(metrics.get(str(subject.get("domain") or "")), "without_spam"),
            keys,
        )
        for subject in subjects
    ]
    last_column = 1 + 2 * len(subjects)
    row = start_row
    _basis_text(ws, row, "Оценка состава всех доноров сайта без спама по выборке", last_column, bold=True)
    row += 1
    cell(ws, f"A{row}", "Тип / основание оценки", bold=True, fill=FILL_LBL, wrap=True)
    for index, subject in enumerate(subjects):
        for offset, label in enumerate(("Оценка доноров без спама, шт.", "Доля для оценки по выборке без спама")):
            column = 2 + 2 * index + offset
            cell(ws, f"{get_column_letter(column)}{row}", f"{subject.get('domain') or ''}\n{label}",
                 bold=True, fill=FILL_LBL, align="center", wrap=True)
    header = row
    row += 1

    def values(label: str, counts: Sequence[Any], shares: Sequence[Any] | None = None,
               *, numfmt: str = "#,##0", bold: bool = False) -> None:
        cell(ws, f"A{row}", label, bold=bold, fill=FILL_HDR if bold else FILL_LBL, wrap=True)
        for index, count in enumerate(counts):
            column = 2 + 2 * index
            _basis_cell(ws, row, column, count, numfmt=numfmt, bold=bold)
            share = shares[index] if shares is not None else None
            _basis_cell(ws, row, column + 1, share, numfmt="0.0%" if isinstance(share, (int, float)) else None)

    values("Доноров без спама у сайта всего по Ahrefs", [p.population for p in projections])
    row += 1
    values("Доноров без спама в классифицированной выборке", [p.sample for p in projections])
    row += 1
    values("Коэффициент пересчёта: всего / выборка без спама",
           [float(p.coefficient) if p.coefficient is not None else None for p in projections], numfmt="0.0000")
    row += 1
    for key, label in TYPE_SHARE_KEYS:
        values(f"Оценка: {label}",
               [p.counts[key] if p.counts is not None else None for p in projections],
               [p.shares[key] if p.shares is not None else UNDEFINED_SHARE for p in projections])
        row += 1
    values("Итого оценка доноров без спама", [p.total for p in projections], bold=True)
    row += 1
    reasons = {
        None: "Оценка по выборке",
        "population_unavailable": "Нет точного числа доноров без спама у сайта",
        "sample_unavailable": "Нет измеренного состава выборки без спама",
        "population_below_sample": "Число доноров у сайта меньше выборки: оценка не рассчитана",
        "empty_sample": "Выборка без спама пуста: состав и коэффициент не определены",
    }
    values("Основание оценки", [reasons[p.reason] for p in projections])
    row += 1
    _fit_rows(ws, header, row - 1, last_column)
    _basis_text(
        ws, row,
        "Это оценка по выборке, а не полная измеренная классификация всех доноров сайта. "
        "Число доноров без спама у сайта взято из Ahrefs отдельно. Коэффициент - это число "
        "доноров без спама у сайта, делённое на число доноров без спама в классифицированной "
        "выборке. Доли каждого типа рассчитаны в его собственной выборке без спама. "
        "Оценки округлены до целых доноров с распределением наибольших остатков, поэтому "
        "семь типов, включая \"Прочее\", в сумме дают точно известное число доноров без спама. "
        "Доноры с отметкой спама исключены. Признак главной страницы к типам не "
        "добавляется. Наблюдения исходной выборки "
        "сохранены в таблице выше; её спам не добавляется к итогу оценки. Выборки разных "
        "сайтов не объединяются. При отсутствии точного числа доноров или состава выборки "
        "оценка не рассчитывается; пустая ячейка не означает ноль. При пустой выборке и "
        "известном нуле доноров итог равен нулю, а состав, доли и коэффициент не определены.",
        last_column,
    )
    return row + 1


def render_type_shares_showcase(wb: Workbook, analysis: Mapping[str, Any]) -> Worksheet:
    """Show observed sample segments and the explicitly labelled clean population estimate.

    An inconsistent pair of sample bases gives a visible refusal instead of
    numbers; the rest of the workbook is not affected.
    """
    ws = wb.create_sheet(SHEET_TYPE_SHARES_SHOWCASE)
    ws.column_dimensions["A"].width = 28
    try:
        if _has_sample_without_tariff_basis(analysis):  # a sample exists, so "no data" would be false
            raise SpamFirstRefused("with_spam is present but without_spam is missing or empty")
        next_row = render_type_shares_spam_first_block(ws, analysis, start_row=1)
        if _type_share_basis(analysis, "with_spam"):
            _render_nonspam_population_estimate(ws, analysis, start_row=next_row + 1)
    except SpamFirstRefused:  # raised before anything was written
        cell(ws, "A1", SPAM_FIRST_HEADING, bold=True, fill=FILL_HDR, border=False)
        _basis_text(ws, 3, SPAM_FIRST_REFUSED, 4)
    return ws
