"""The showcase worksheet (spam as a segment of its own) and the non-spam basis inside the tariff block.

The showcase keeps its observed sample, with spam as a row of its own, and an
explicit estimate of the clean whole-site composition from that clean sample.
The non-spam basis no longer has a sheet of its own; it is the
input of the tariff baskets, so it is rendered under them by
render_nonspam_basis and keeps its per subject denominators and its own
whole-site Ahrefs row there. render_type_shares_tariff stays as an importable
facade because linkscope/modules/report.py and linkscope/reporting/comparison.py re-export
it; build_workbook no longer calls it.
"""


from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from openpyxl.utils import get_column_letter
from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.reporting._type_share_spam_first import (
    SPAM_FIRST_HEADING as SPAM_FIRST_HEADING,
    SPAM_FIRST_NO_DATA as SPAM_FIRST_NO_DATA,
    SPAM_FIRST_NOTE as SPAM_FIRST_NOTE,
    SPAM_FIRST_REFUSED as SPAM_FIRST_REFUSED,
    SPAM_FIRST_ROWS as SPAM_FIRST_ROWS,
    SPAM_FIRST_WHOLE_SITE_NOTE as SPAM_FIRST_WHOLE_SITE_NOTE,
    SpamFirstRefused as SpamFirstRefused,
    render_type_shares_showcase as render_type_shares_showcase,
    render_type_shares_spam_first_block as render_type_shares_spam_first_block,
    spam_first_partition as spam_first_partition,
)
from linkscope.reporting._type_share_support import (
    UNDEFINED_SHARE as UNDEFINED_SHARE,
    _basis_cell as _basis_cell,
    _basis_text as _basis_text,
    _fit_rows as _fit_rows,
    _share_cell as _share_cell,
    _subject_metrics as _subject_metrics,
    _subject_rows as _subject_rows,
    _type_share_basis as _type_share_basis,
    _whole_site_count as _whole_site_count,
    _write_whole_site_row as _write_whole_site_row,
)
from linkscope.reporting.contracts import SHEET_TYPE_SHARES_TARIFF, TYPE_SHARE_KEYS
from linkscope.reporting.styles import (
    FILL_DATA,
    FILL_HDR,
    FILL_LBL,
    cell,
    column_width,
    wrapped_height,
)

# Qualified names of the moved public objects stay on this module.
_type_share_basis.__module__ = __name__
_share_cell.__module__ = __name__
SpamFirstRefused.__module__ = __name__
spam_first_partition.__module__ = __name__
render_type_shares_spam_first_block.__module__ = __name__
render_type_shares_showcase.__module__ = __name__


def _write_type_share_headers(
    ws: Worksheet,
    basis: Mapping[str, Any],
) -> tuple[list[Mapping[str, Any]], Any, bool, int | None, int | None]:
    """Write subject columns: client, competitors in source order, optional average."""
    client = basis.get("client") if isinstance(basis.get("client"), Mapping) else {}
    competitors = [item for item in (basis.get("competitors") or []) if isinstance(item, Mapping)]
    subject_rows: list[Mapping[str, Any]] = []
    if client:
        subject_rows.append(client)
    subject_rows.extend(competitors)
    avg_cats = basis.get("competitor_average")
    has_avg = isinstance(avg_cats, Mapping) and bool(avg_cats)

    cell(ws, "A2", "Тип", bold=True, fill=FILL_LBL, align="center", wrap=True)
    headers = [
        f"{subject.get('domain') or ''}\n{label}"
        for subject in subject_rows
        for label in ("Доноры в выборке, шт.", "Доля в выборке")
    ]
    avg_count_col = 2 + len(headers) if has_avg else None
    avg_share_col = avg_count_col + 1 if has_avg else None
    if has_avg:
        headers.extend(("Среднее по конкурентам, шт. в выборке", "Средняя доля по конкурентам"))
    for column, title in enumerate(headers, start=2):
        cell(
            ws,
            f"{get_column_letter(column)}2",
            title,
            bold=True,
            fill=FILL_LBL,
            align="center",
            wrap=True,
        )
    col = 2 + len(headers)
    for idx in range(2, col):
        ws.column_dimensions[get_column_letter(idx)].width = 20.0
    # Measure after the widths are assigned: a long domain must not be clipped.
    ws.row_dimensions[2].height = max(
        wrapped_height(ws.cell(2, column).value, column_width(ws, column), minimum=72.0)
        for column in range(1, col)
    )
    return subject_rows, avg_cats, has_avg, avg_count_col, avg_share_col


def _category_sample_size(categories: Any) -> int | float | None:
    """Sum primary counts only; unknown counts are not a measured empty sample."""
    if not isinstance(categories, Mapping):
        return None
    counts = [_share_cell(categories.get(key))[0] for key, _label in TYPE_SHARE_KEYS]
    if any(
        isinstance(count, bool)
        or not isinstance(count, (int, float))
        or not math.isfinite(count)
        or count < 0
        for count in counts
    ):
        return None
    return sum(counts)


def _write_type_share_sample_note(
    ws: Worksheet,
    analysis: Mapping[str, Any],
    basis_key: str,
    subject_rows: Sequence[Mapping[str, Any]],
    avg_cats: Any,
    avg_count_col: int | None,
) -> None:
    with_spam = basis_key == "with_spam"
    label = "Размер выборки, доноров" if with_spam else "После исключения спама, доноров"
    cell(ws, "A12", label, bold=True, fill=FILL_LBL, wrap=True)
    ws.row_dimensions[12].height = wrapped_height(label, column_width(ws, 1), minimum=42.0)
    for index, subject in enumerate(subject_rows):
        cell(
            ws,
            f"{get_column_letter(2 + 2 * index)}12",
            _category_sample_size(subject.get("categories")),
            fill=FILL_DATA,
            align="center",
        )
    if avg_count_col is not None:
        cell(
            ws,
            f"{get_column_letter(avg_count_col)}12",
            _category_sample_size(avg_cats),
            fill=FILL_DATA,
            align="center",
            numfmt="#,##0.00",
        )
    whole_site = _write_whole_site_row(ws, analysis, basis_key, subject_rows)
    if with_spam:
        note = (
            "Показана классифицированная выборка уникальных доноров. "
            "Каждый донор учтён в одном основном типе. Спам - отдельная отметка; "
            "её доля не добавляется к сумме долей типов. Прочее включает доноров "
            "с неустановленным типом. Размер всей базы сайта по этой выборке не оценивается."
        )
    else:
        note = (
            "Показаны уникальные доноры классифицированной выборки после исключения спама. "
            "Доли пересчитаны среди оставшихся доноров и служат основой состава тарифов. "
            'Полная выборка показана на листе "Доли типов витрина". '
            "Размер всей базы сайта по этой выборке не оценивается."
        )
    if whole_site:
        note += (
            " Число доменов-доноров у сайта всего взято из Ahrefs отдельно; "
            "количества и доли выборки на него не пересчитываются."
        )
    note += (
        " Там, где выборка доноров этого основания пуста, доля не определена и измеренным "
        "нулём не считается. Средние значения рассчитаны по конкурентам; выборки не "
        "объединяются."
    )
    last_col = max(4, 1 + 2 * len(subject_rows) + (2 if avg_count_col is not None else 0))
    ws.merge_cells(start_row=14, start_column=1, end_row=14, end_column=last_col)
    cell(ws, "A14", note, border=False, wrap=True, italic=True)
    merged_width = sum(column_width(ws, column) for column in range(1, last_col + 1))
    ws.row_dimensions[14].height = wrapped_height(note, merged_width, minimum=72.0)


def render_type_shares(
    wb: Workbook,
    analysis: Mapping[str, Any],
    *,
    basis_key: str,
    sheet_name: str,
    heading: str,
) -> Worksheet:
    """Render one share basis from analysis['type_shares'][basis_key]."""
    ws = wb.create_sheet(sheet_name)
    ws.column_dimensions["A"].width = 28
    cell(ws, "A1", heading, bold=True, fill=FILL_HDR, border=False)
    basis = _type_share_basis(analysis, basis_key)
    if not basis:
        ws.merge_cells("A3:D5")
        cell(
            ws,
            "A3",
            "Нет данных о классифицированной выборке доноров. Это не означает, "
            "что у сайта нет ссылок.",
            border=False,
            wrap=True,
        )
        return ws

    subject_rows, avg_cats, has_avg, avg_count_col, avg_share_col = _write_type_share_headers(
        ws, basis
    )

    sizes = [_category_sample_size(subject.get("categories")) for subject in subject_rows]
    sampled = _sampled_subjects(
        [item for item in (basis.get("competitors") or []) if isinstance(item, Mapping)]
    )

    def _write_share_row(
        row: int,
        label: str,
        cells: Sequence[tuple[Any, Any]],
        avg_raw: Any,
    ) -> None:
        cell(ws, f"A{row}", label, fill=FILL_LBL)
        values = [
            (2 + 2 * index, count, share, None, sizes[index])
            for index, (count, share) in enumerate(cells)
        ]
        if has_avg:
            avg_count, avg_share = _share_cell(avg_raw)
            values.append((avg_count_col, avg_count, avg_share, "#,##0.00", sampled))
        for column, count, share, count_format, size in values:
            cell(
                ws,
                f"{get_column_letter(column)}{row}",
                count,
                fill=FILL_DATA,
                align="center",
                numfmt=count_format,
            )
            # A proportion over an empty sample is undefined; the document
            # substitutes 0.0 for it and the display must not repeat that as a
            # measurement.
            value, measured = _share_or_undefined({"share": share}, size)
            cell(
                ws,
                f"{get_column_letter(column + 1)}{row}",
                value,
                fill=FILL_DATA,
                align="center",
                numfmt="0.0%" if measured else None,
            )

    row = 3
    for key, label in TYPE_SHARE_KEYS:
        per_subject = [
            _share_cell((subject.get("categories") or {}).get(key)) for subject in subject_rows
        ]
        avg_raw = avg_cats.get(key) if has_avg else None
        _write_share_row(row, label, per_subject, avg_raw)
        row += 1

    if basis_key == "with_spam":
        spam_cells = [subject.get("spam") for subject in subject_rows]
        if any(isinstance(item, Mapping) for item in spam_cells):
            per_subject = [_share_cell(item) for item in spam_cells]
            avg_spam = avg_cats.get("spam") if has_avg else None
            _write_share_row(row, "Спам (отдельная отметка)", per_subject, avg_spam)
    _write_type_share_sample_note(ws, analysis, basis_key, subject_rows, avg_cats, avg_count_col)
    return ws


UNKNOWN_COUNT = "нет данных"


def _share_or_undefined(entry: Any, sample_size: Any) -> tuple[Any, bool]:
    """A proportion over an empty sample is undefined, never a measured zero.

    The analysis document substitutes 0.0 for it (linkscope/analysis/type_shares.py
    _schema_shares), and the allocator keeps reading that substituted value. The
    display must not repeat it as a measurement, so the cell says so instead.
    """
    if not isinstance(sample_size, (int, float)) or isinstance(sample_size, bool):
        return UNDEFINED_SHARE, False
    if sample_size <= 0:
        return UNDEFINED_SHARE, False
    return _share_cell(entry)[1], True


def _basis_header(
    ws: Worksheet, row: int, subjects: Sequence[Mapping[str, Any]], average: Any, last: int
) -> None:
    cell(ws, f"A{row}", "Сайт", bold=True, fill=FILL_HDR, align="center", wrap=True)
    for index, subject in enumerate(subjects, start=2):
        _basis_cell(ws, row, index, str(subject.get("domain") or ""), bold=True)
    if average:
        _basis_cell(ws, row, last, "Среднее по конкурентам", bold=True)
    ws.row_dimensions[row].height = max(
        ws.row_dimensions[row].height or 0,
        max(
            wrapped_height(str(ws.cell(row, c).value or ""), column_width(ws, c), minimum=30.0)
            for c in range(1, last + 1)
        ),
    )


def _basis_denominators(
    ws: Worksheet, row: int, analysis: Mapping[str, Any],
    subjects: Sequence[Mapping[str, Any]], sizes: Sequence[Any], average: Any, last: int,
) -> tuple[int, bool]:
    """Per site denominators and, when Ahrefs has it, the whole-site count."""
    cell(ws, f"A{row}", "Доноров в выборке после исключения спама", fill=FILL_LBL, wrap=True)
    for index, size in enumerate(sizes, start=2):
        _basis_cell(ws, row, index, UNKNOWN_COUNT if size is None else size)
    if average:
        _basis_cell(ws, row, last, _category_sample_size(average), numfmt="#,##0.00")
    row += 1
    metrics = _subject_metrics(analysis)
    whole_site = [
        _whole_site_count(metrics.get(str(subject.get("domain") or "")), "without_spam")
        for subject in subjects
    ]
    if not any(value is not None for value in whole_site):
        return row, False
    cell(
        ws, f"A{row}", "Доменов-доноров без спама у сайта всего по Ahrefs",
        fill=FILL_LBL, wrap=True,
    )
    for index, whole in enumerate(whole_site, start=2):
        _basis_cell(ws, row, index, whole, numfmt="#,##0")
    return row + 1, True


def _basis_type_table(
    ws: Worksheet, row: int, title: str, counts: bool,
    subjects: Sequence[Mapping[str, Any]], sizes: Sequence[Any],
    average: Any, sampled_competitors: int, last: int,
) -> int:
    cell(ws, f"A{row}", title, bold=True, fill=FILL_LBL, wrap=True)
    for index in range(2, last + 1):
        cell(ws, f"{get_column_letter(index)}{row}", None, fill=FILL_LBL)
    row += 1
    for key, label in TYPE_SHARE_KEYS:
        cell(ws, f"A{row}", label, fill=FILL_LBL)
        cells = [((subject.get("categories") or {}).get(key), size)
                 for subject, size in zip(subjects, sizes)]
        if average:
            cells.append((average.get(key), sampled_competitors))
        for position, (entry, size) in enumerate(cells):
            column = 2 + position if position < len(subjects) else last
            if counts:
                _basis_cell(
                    ws, row, column, _share_cell(entry)[0],
                    numfmt="#,##0.00" if column == last and average else None,
                )
                continue
            value, measured = _share_or_undefined(entry, size)
            _basis_cell(ws, row, column, value, numfmt="0.0%" if measured else None)
        row += 1
    return row


def _basis_note(has_whole_site: bool) -> str:
    note = (
        "Доли рассчитаны среди доноров, оставшихся после исключения спама, и служат основой "
        'состава тарифов выше. Полная выборка со спамом показана на листе "Доли типов '
        'витрина". Размер всей базы сайта по этой выборке не оценивается. '
    )
    if has_whole_site:
        note += (
            "Число доменов-доноров у сайта всего взято из Ahrefs отдельно; количества и доли "
            "выборки на него не пересчитываются. "
        )
    return note + (
        "Там, где после исключения спама доноров не осталось, доля не определена и измеренным "
        "нулём не считается; в среднее такой сайт входит как ноль. "
        "Средние значения рассчитаны по конкурентам; выборки не объединяются."
    )


def render_nonspam_basis(
    ws: Worksheet, analysis: Mapping[str, Any], start_row: int, last_column: int
) -> int:
    """Render the non-spam basis of the tariffs under the tariff tables.

    Returns the last row written. Columns are one per subject plus the
    competitor average, so a column keeps meaning the same site as above.
    """
    subjects = _subject_rows(analysis, "without_spam")
    row = start_row
    _basis_text(ws, row, "Основа состава тарифов: выборка доноров без спама", last_column, bold=True)
    row += 1
    if not subjects:
        _basis_text(
            ws, row,
            "Классифицированной выборки доноров без спама нет. Отсутствие выборки не "
            "означает, что у сайтов нет таких ссылок.", last_column,
        )
        return row
    basis = _type_share_basis(analysis, "without_spam")
    average = basis.get("competitor_average")
    average = average if isinstance(average, Mapping) and average else None
    last = 1 + len(subjects) + (1 if average else 0)
    sizes = [_category_sample_size(subject.get("categories")) for subject in subjects]
    sampled_competitors = _sampled_subjects(
        [item for item in (basis.get("competitors") or []) if isinstance(item, Mapping)]
    )
    _basis_header(ws, row, subjects, average, last)
    row, has_whole_site = _basis_denominators(
        ws, row + 1, analysis, subjects, sizes, average, last
    )
    for title, counts in (
        ("Доноров по типам, шт.", True),
        ("Доля типа в выборке без спама", False),
    ):
        row = _basis_type_table(
            ws, row, title, counts, subjects, sizes, average, sampled_competitors, last
        )
    _basis_text(ws, row, _basis_note(has_whole_site), last_column)
    _fit_rows(ws, start_row + 1, row - 1, last)
    return row


def _sampled_subjects(subjects: Sequence[Mapping[str, Any]]) -> int:
    sizes = [_category_sample_size(subject.get("categories")) for subject in subjects]
    return sum(1 for size in sizes if isinstance(size, (int, float)) and size > 0)


def render_type_shares_tariff(wb: Workbook, analysis: Mapping[str, Any]) -> Worksheet:
    return render_type_shares(
        wb,
        analysis,
        basis_key="without_spam",
        sheet_name=SHEET_TYPE_SHARES_TARIFF,
        heading="Доли типов без спама, основание тарифа",
    )
