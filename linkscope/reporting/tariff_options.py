"""Additive offer-sheet composition and capped baskets, derived from bound inputs.

No stage/schema mutation: the original four tariffs still own plans, forecasts
and readiness. Their cells are not moved. Arithmetic belongs to submit_cap.
The composition table is the single place where a reader follows one type from
the classified sample to the non-spam mean, the allocation weight and the whole
units bought in each tariff; the showcase sheet and the non-spam basis block
below keep the per site denominators.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.constants import withheld_purchase_types
from linkscope.modules._client_numbers import _number
from linkscope.reporting.contracts import (
    LINK_TYPES,
    SHEET_TYPE_SHARES_SHOWCASE,
    tariff_display_meta,
)
from linkscope.reporting.styles import FILL_DATA, FILL_HDR, FILL_LBL, cell, column_width, wrapped_height
from linkscope.reporting.type_shares import _category_sample_size, render_nonspam_basis
from linkscope.tariffs.submit_cap import (
    CAPPED_TYPE,
    DEFAULT_SUBMIT_CAP,
    OptionsInputError,
    build_capped_option,
    resolve_type_caps,
)

COMPOSITION_ROW = 42
CAP_ROW = 54
UNKNOWN = "нет данных"
NO_MEAN = "нет среднего"
# Share columns hold numbers or the short marker above; the reason itself is
# grouped by type in the note under the table, keyed by the same type name.
BASIS_LABELS = {"with_spam": "среднее по полной выборке со спамом", "without_spam": "среднее без спама"}
NOT_CLASSIFIED = "этот тип в классификации доноров не выделяется, среднего по выборке нет"
NO_SAMPLE = "не рассчитано: классифицированной выборки доноров конкурентов нет"
NOT_COMPARABLE = "не рассчитано: выборки конкурентов несопоставимы"
EMPTY_DENOMINATOR = {
    "with_spam": "не рассчитано: выборка доноров конкурентов пуста",
    "without_spam": "не рассчитано: после исключения спама доноров в выборке не осталось",
}


def _mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _share(raw: Any) -> float | None:
    value = _number(raw)
    return float(value) if value is not None and 0 <= value <= 1 else None


def _competitor_average(analysis: Mapping[str, Any], basis: str) -> Mapping[str, Any]:
    shares = _mapping(_mapping(analysis.get("type_shares")).get(basis))
    return _mapping(shares.get("competitor_average"))


def _sampled_competitors(analysis: Mapping[str, Any], basis: str) -> int | None:
    """Competitors whose sample of this basis is comparable and not empty.

    None marks an incomparable set of rows, where no mean may be published at
    all. Zero marks a mean whose every denominator is empty, so the serialized
    zero share is a placeholder and not a measurement.
    """
    counts = _counts_by_domain(analysis, basis, None, allow_empty=True)
    if counts is None:
        return None
    return sum(1 for size in counts.values() if size > 0)


def _average_share(
    analysis: Mapping[str, Any], basis: str, key: str
) -> tuple[float | None, str | None]:
    """The mean the allocator reads, or the reason its denominator is missing."""
    average = _competitor_average(analysis, basis)
    if not average:
        return None, f"{BASIS_LABELS[basis]} {NO_SAMPLE}"
    if key not in average:
        return None, NOT_CLASSIFIED
    sampled = _sampled_competitors(analysis, basis)
    if sampled is None:
        return None, f"{BASIS_LABELS[basis]} {NOT_COMPARABLE}"
    if sampled == 0:
        return None, f"{BASIS_LABELS[basis]} {EMPTY_DENOMINATOR[basis]}"
    share = _share(_mapping(average.get(key)).get("share"))
    if share is None:
        return None, f"{BASIS_LABELS[basis]} {NO_SAMPLE}"
    return share, None


def _counts_by_domain(
    analysis: Mapping[str, Any], basis: str, key: str | None, *, allow_empty: bool = False,
) -> dict[str, int] | None:
    """Comparable samples; key=None returns each competitor's sample size instead."""
    subjects = analysis.get("competitors")
    if not isinstance(subjects, list) or not subjects:
        return None
    expected = [item.get("domain") for item in subjects if isinstance(item, Mapping)]
    if len(expected) != len(subjects) or any(not domain for domain in expected):
        return None
    source = _mapping(_mapping(analysis.get("type_shares")).get(basis))
    rows = source.get("competitors")
    if not isinstance(rows, list) or len(rows) != len(expected):
        return None
    counts: dict[str, int] = {}
    for item in rows:
        if not isinstance(item, Mapping):
            return None
        sample_size = _category_sample_size(item.get("categories"))
        if sample_size is None or (sample_size == 0 and not allow_empty):
            return None
        domain = item.get("domain")
        if key is None:
            value: Any = sample_size
        else:
            value = _mapping(_mapping(item.get("categories")).get(key)).get("count")
        if not isinstance(domain, str) or domain in counts:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        counts[domain] = value
    return counts if set(counts) == set(expected) else None


def sample_type_note(analysis: Mapping[str, Any], key: str) -> str:
    if key == "homepage":
        return "Размещение на главной странице, а не отдельный основной тип донора."
    full = _counts_by_domain(analysis, "with_spam", key)
    clean = _counts_by_domain(analysis, "without_spam", key, allow_empty=True)
    if full is None or clean is None or any(clean[d] > full[d] for d in full):
        return "Нет сопоставимых данных о типе; неизвестное не считается нулём."
    if sum(clean.values()) > 0:
        return "Есть в выборке без спама; количество в тарифе определяется расчётом."
    if sum(full.values()) > 0:
        return "Есть в полной выборке, но все найденные доноры этого типа отмечены как спам."
    return "Тип не распознан в доступной выборке; отсутствие у сайтов не установлено."


def _join(labels: Sequence[str]) -> str:
    """Ordinary Russian enumeration: A, B and C."""
    if len(labels) < 2:
        return "".join(labels)
    return ", ".join(labels[:-1]) + " и " + labels[-1]


def type_notes(analysis: Mapping[str, Any]) -> str:
    """One sentence per distinct verdict, naming the types it covers.

    Carries both what the sample shows about a type and, for a share cell that
    holds the marker instead of a number, which denominator was empty and why.
    """
    by_notes: dict[tuple[str, ...], list[str]] = {}
    for key, label in LINK_TYPES:
        notes = [sample_type_note(analysis, key).rstrip(".")]
        for basis in ("with_spam", "without_spam"):
            value, reason = _average_share(analysis, basis, key)
            if value is None and reason is not None and reason not in notes:
                notes.append(reason)
        by_notes.setdefault(tuple(notes), []).append(label)
    parts = []
    for notes, labels in by_notes.items():
        body = "; ".join(notes)
        parts.append(f"{_join(labels)}: {body[0].lower()}{body[1:]}.")
    return " ".join(parts)


def _percent_text(value: Any) -> str | None:
    """A saved share as a Russian percentage with two decimals, or None."""
    share = _share(value)
    if share is None:
        return None
    percent = (Decimal(str(share)) * 100).quantize(Decimal("0.01"))
    return f"{percent}%".replace(".", ",")


def withheld_articles_note(tariffs: Mapping[str, Any]) -> str:
    """Why articles are absent from every basket, when tariffs.json says so.

    Only the saved record speaks here (tariffs 1.2.0 purchase_adjustments);
    a client exclusion or an older document yields no sentence.
    """
    withheld = withheld_purchase_types(tariffs)
    if "articles" not in withheld:
        return ""
    percent = _percent_text(withheld["articles"])
    weight = f"Исходный вес статей в расчёте ({percent})" if percent else "Исходный вес статей в расчёте"
    return (
        "Статьи в закупку не включены: точный анкор статьи можно составить только из "
        "собственного измеренного поискового запроса страницы с позицией вне первой "
        "тройки, а в плане нет страницы, где такой анкор допустим (страницы, которые "
        "мы защищаем из-за запросов в первой тройке, точных анкоров не получают). "
        f"{weight} распределён между остальными разрешёнными типами с известной "
        "ценой по тем же правилам расчёта, "
        'поэтому в столбце "Исходная доля для распределения" у статей ноль. Средние '
        "доли статей в выборке со спамом и без спама показаны без изменений. "
    )


def weights_provenance(analysis: Mapping[str, Any], tariffs: Mapping[str, Any]) -> str:
    """Name in client Russian where the saved allocation weights came from."""
    applied = tariffs.get("type_proportions")
    if not isinstance(applied, Mapping) or not applied:
        return "Исходные доли для распределения в расчёте не сохранены."
    note = withheld_articles_note(tariffs)
    # A withheld type keeps its observed mean but no weight; comparing it
    # would always fail and falsely suggest manually set weights.
    withheld = withheld_purchase_types(tariffs)
    average = _competitor_average(analysis, "without_spam")
    if average and _sampled_competitors(analysis, "without_spam"):
        matches = True
        for key, _label in LINK_TYPES:
            if key in withheld:
                continue
            saved = _share(applied.get(key, 0))
            if saved is None:
                matches = False
            elif key in average:
                mean = _share(_mapping(average.get(key)).get("share"))
                matches = mean is not None and Decimal(str(mean)) == Decimal(str(saved))
            else:
                # A type the classification never names cannot carry a weight.
                matches = saved == 0
            if not matches:
                break
        if matches and note:
            return note + (
                "Исходные доли остальных типов совпадают со средней долей без спама "
                "по конкурентам: расчёт количеств взял именно эти веса."
            )
        if matches:
            return (
                "Исходные доли для распределения совпадают со средней долей без спама "
                "по конкурентам: расчёт количеств взял именно эти веса."
            )
    return note + (
        "Исходные доли для распределения сохранены из расчёта количеств: они могли быть "
        "заданы вручную, посчитаны по выбранной группе конкурентов или заменены "
        "расчётным образцом, поэтому могут отличаться от среднего по всем конкурентам."
    )


def _write(
    ws: Worksheet, row: int, column: int, value: Any,
    *, end_column: int | None = None, bold: bool = False, numfmt: str | None = None,
) -> None:
    end = column if end_column is None else end_column
    if end > column:
        ws.merge_cells(start_row=row, start_column=column, end_row=row, end_column=end)
    cell(
        ws, f"{get_column_letter(column)}{row}", value,
        bold=bold, fill=FILL_HDR if bold else FILL_DATA,
        wrap=True, align="left" if column == 1 or end > column else "center", numfmt=numfmt,
    )
    width = sum(column_width(ws, col) for col in range(column, end + 1))
    ws.row_dimensions[row].height = max(
        ws.row_dimensions[row].height or 0,
        wrapped_height(str(value) if value is not None else "", width, minimum=22.0),
    )


def _money_format(value: int | float) -> str:
    # Display all saved monetary decimals, with the ordinary two-place floor.
    # This is not a rounding/allocation rule and never changes the cell value.
    places = max(2, -Decimal(str(value)).as_tuple().exponent)
    return "#,##0." + "0" * places if places <= 30 else "0.00000000000000E+00"


def _quantity(tariffs: Mapping[str, Any], tariff_id: str, key: str) -> int | None:
    block = _mapping(_mapping(tariffs.get("tariffs")).get(tariff_id))
    value = _mapping(block.get("quantities")).get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _percentage_format(value: float) -> str:
    """Present each composition share at two percent decimals, keeping its value."""
    # A comparison group would expose float residue between independent shares.
    # Bound the display instead, while keeping interior values distinct from
    # measured 0% and 100% at the two-decimal rounding boundaries.
    if 0 < value < 0.00005:
        return '"<0.01%"'
    if 0.99995 <= value < 1:
        return '">99.99%"'
    return "#,##0.00%"


def _composition_rows(
    ws: Worksheet, analysis: Mapping[str, Any], tariffs: Mapping[str, Any],
    start_row: int, last_column: int,
) -> None:
    meta = tariff_display_meta(tariffs)
    applied = tariffs.get("type_proportions")
    tier_count = len(meta.tier_order)
    for offset, (key, label) in enumerate(LINK_TYPES, start=3):
        row = start_row + offset
        _write(ws, row, 1, label)
        full, full_reason = _average_share(analysis, "with_spam", key)
        clean, clean_reason = _average_share(analysis, "without_spam", key)
        used = _share(applied.get(key, 0)) if isinstance(applied, Mapping) else None
        values = {"full": full, "clean": clean, "used": used}
        reasons = {
            "full": NO_MEAN if full_reason else UNKNOWN,
            "clean": NO_MEAN if clean_reason else UNKNOWN,
            "used": UNKNOWN,
        }
        for column, (name, value) in enumerate(values.items(), start=2):
            fmt = None if value is None else _percentage_format(value)
            _write(ws, row, column, reasons[name] if value is None else value, numfmt=fmt)
        for idx, tariff_id in enumerate(meta.tier_order):
            column = 5 + idx
            quantity = _quantity(tariffs, tariff_id, key)
            end_col = last_column if idx == tier_count - 1 and column < last_column else None
            _write(
                ws, row, column, UNKNOWN if quantity is None else quantity,
                numfmt=None if quantity is None else "#,##0",
                end_column=end_col,
            )


def _render_composition(
    ws: Worksheet, analysis: Mapping[str, Any], tariffs: Mapping[str, Any],
    start_row: int, last_column: int,
) -> None:
    meta = tariff_display_meta(tariffs)
    _write(ws, start_row, 1, "Как связаны доли типов и состав тарифов", end_column=last_column, bold=True)
    _write(
        ws, start_row + 1, 1,
        "Строку типа читают слева направо: справочная доля типа во всей выборке со спамом, "
        "доля после исключения спама, вес распределения и целые количества в каждом тарифе. "
        "В справочной доле доноры с отметкой спама учтены по своему основному типу; на листе "
        f'"{SHEET_TYPE_SHARES_SHOWCASE}" они показаны только в строке "Спам". '
        "Средние рассчитаны по конкурентам: это доли выборки доноров, а не число всех "
        "обратных ссылок и не размер всей базы доменов-доноров сайта. Размеры выборки "
        f'каждого сайта приведены на листе "{SHEET_TYPE_SHARES_SHOWCASE}" и ниже на этом листе. '
        + weights_provenance(analysis, tariffs),
        end_column=last_column,
    )
    headers = [
        "Тип", "Средняя доля в полной выборке со спамом (справочно)", "Средняя доля без спама",
        "Исходная доля для распределения",
    ] + [f"{meta.tier_labels[tariff_id]}, шт." for tariff_id in meta.tier_order]
    total_headers = len(headers)
    for column, label in enumerate(headers, start=1):
        end_col = last_column if column == total_headers and column < last_column else None
        _write(ws, start_row + 2, column, label, bold=True, end_column=end_col)
    _composition_rows(ws, analysis, tariffs, start_row, last_column)
    _write(
        ws, start_row + 9, 1,
        type_notes(analysis)
        + ' Тип донора определяется по данным источника о странице и о расположении ссылки: '
        "у части доноров таких данных нет, а часть ссылок стоит вне основного содержания "
        'страницы, поэтому основной тип у них не определён и они попадают в "Прочее". '
        "Отсутствие распознанного типа не доказывает отсутствие таких ссылок у сайта. "
        "Сайты, у которых после исключения спама доноров в выборке не осталось, входят в "
        "среднее как ноль. Вес распределения не равен проценту готовой корзины: целые "
        "количества получены из денежной цели, цен и округления. Ошибки источников и "
        'ограничения данных сохранены на листе "Предупреждения".', end_column=last_column,
    )


def _cap_option(
    tariffs: Mapping[str, Any],
    tariff_id: str,
    *,
    cap: int = DEFAULT_SUBMIT_CAP,
    capped_type: str = CAPPED_TYPE,
) -> dict[str, Any] | None:
    try:
        return build_capped_option(tariffs, tariff_id, cap=cap, capped_type=capped_type)
    except OptionsInputError:
        return None


def _shown_types(options: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Type rows worth printing: nonzero before or after the alternative."""
    shown = []
    for key, label in LINK_TYPES:
        for option in options.values():
            if option is None:
                continue
            if option["original"]["quantities"][key] or option["variant"]["quantities"][key]:
                shown.append((key, label))
                break
    return shown


def _cap_rows(
    options: Mapping[str, Any], shown: Sequence[tuple[str, str]], currency: str,
) -> list[tuple[str, str, list[Any]]]:
    """(label, kind, values) per printed row, values ordered by shown tariff."""
    rows: list[tuple[str, str, list[Any]]] = []

    def collect(getter) -> list[Any]:
        return [None if option is None else getter(option) for option in options.values()]

    for key, label in shown:
        rows.append((f"{label}, в исходном тарифе", "count",
                     collect(lambda o, k=key: o["original"]["quantities"][k])))
        rows.append((f"{label}, в варианте", "count",
                     collect(lambda o, k=key: o["variant"]["quantities"][k])))
    rows.append(("Всего ссылок, в исходном тарифе", "count", collect(lambda o: o["original"]["links"])))
    rows.append(("Всего ссылок, в варианте", "count", collect(lambda o: o["variant"]["links"])))
    rows.append((f"Итог исходного тарифа, {currency}", "money", collect(lambda o: o["original"]["total"])))
    rows.append((f"Итог варианта, {currency}", "money", collect(lambda o: o["variant"]["total"])))
    rows.append((f"Денежная цель, {currency}", "money", collect(lambda o: o["target_amount"])))
    rows.append((f"Высвобождено ограничением, {currency}", "money", collect(lambda o: o["freed_amount"])))
    rows.append((f"Переложено в другие типы, {currency}", "money",
                 collect(lambda o: o["variant"]["redistributed_amount"])))
    rows.append(("Кому переложены деньги", "text",
                 [_received_text(option, currency) for option in options.values()]))
    rows.append((f"Остаток после перераспределения, {currency}", "money",
                 collect(lambda o: o["variant"]["remainder_amount"])))
    rows.append((f"Неизрасходовано до цели, {currency}", "money",
                 collect(lambda o: o["variant"]["unspent_to_target"])))
    rows.append((
        "Состояние варианта", "text",
        [
            "Вариант не рассчитан: проверьте количества, цены и суммы исходного тарифа"
            if option is None else _cap_state(option)
            for option in options.values()
        ],
    ))
    return rows


def _plain_number(value: int | float) -> str:
    return f"{value}".replace(".", ",")


def _redistribution_reason(option: Mapping[str, Any]) -> str:
    if option["target_amount"] is None:
        return "Перераспределение не рассчитано: денежная цель неизвестна"
    if option["capped"]["unspent_to_target"] <= 0:
        return "Нет суммы для перераспределения: итог после ограничения не ниже денежной цели"
    capped_type = option.get("capped_type", CAPPED_TYPE)
    if not any(key != capped_type for key in option["variant"]["receivers"]):
        return "Переложить деньги не во что"
    return "Доступной суммы не хватает на целую единицу подходящего типа"


def _received_text(option: Mapping[str, Any] | None, currency: str) -> str:
    if option is None:
        return UNKNOWN
    received = option["variant"]["received"]
    if not received:
        return _redistribution_reason(option)
    labels = dict(LINK_TYPES)
    return "; ".join(
        f"{labels[key]}: {_plain_number(item['units'])} шт. на "
        f"{_plain_number(item['amount'])} {currency}"
        for key, item in received.items()
    )


def _cap_state(option: Mapping[str, Any]) -> str:
    if not option["cap_binding"]:
        return "Лимит не меняет состав"
    if option["variant"]["redistributed_amount"]:
        return "Лимит применён, деньги переложены"
    reason = _redistribution_reason(option)
    return "Лимит применён, " + reason[0].lower() + reason[1:]


def _unaffected_sentence(
    unaffected: Sequence[str],
    tier_labels: Mapping[str, str],
    *,
    cap: int = DEFAULT_SUBMIT_CAP,
) -> str:
    text = ""
    if unaffected:
        labels = [tier_labels.get(tariff_id, tariff_id) for tariff_id in unaffected]
        text = (
            f"Ограничение не меняет тарифы {_join(labels)}: объём в них не больше "
            f"{cap}, поэтому состав и суммы совпадают с исходными. "
            if len(labels) > 1
            else f"Ограничение не меняет тариф {labels[0]}: объём в нём не больше "
            f"{cap}, поэтому состав и суммы совпадают с исходными. "
        )
    return text


def _concentration_sentence(options: Mapping[str, Any]) -> str:
    labels = dict(LINK_TYPES)
    receivers: list[str] = []
    for option in options.values():
        if option is None:
            continue
        for key in option["variant"]["received"]:
            if labels[key] not in receivers:
                receivers.append(labels[key])
    if not receivers:
        return ""
    where = (
        f"Деньги переложены в один тип: {receivers[0]}. "
        if len(receivers) == 1
        else f"Деньги переложены в типы {_join(receivers)}. "
    )
    return where + (
        "Расчёт проверяет только цены и целые количества; он не доказывает, что такой объём "
        "размещений этого типа доступен к закупке. "
    )


def _zero_types_sentence(shown: Sequence[tuple[str, str]]) -> str:
    missing = [label for key, label in LINK_TYPES if (key, label) not in shown]
    if not missing:
        return ""
    return (
        f"{_join(missing)}: ноль и в показанных исходных тарифах, и в соответствующих "
        "вариантах, поэтому отдельными строками не показаны. "
    )


def _render_cap(
    ws: Worksheet, tariffs: Mapping[str, Any], currency: str,
    cap_row: int, last_column: int,
    *,
    capped_type: str = CAPPED_TYPE,
    cap: int = DEFAULT_SUBMIT_CAP,
) -> int:
    meta = tariff_display_meta(tariffs)
    type_name = dict(LINK_TYPES).get(capped_type, capped_type).lower()
    _write(ws, cap_row, 1, f"Отдельный вариант: не более {cap} ({type_name})", end_column=last_column, bold=True)
    computed = {
        tariff_id: _cap_option(tariffs, tariff_id, cap=cap, capped_type=capped_type)
        for tariff_id in meta.tier_order
    }
    shown_ids = [
        tariff_id for tariff_id, option in computed.items()
        if option is None or option["cap_binding"]
    ]
    unaffected = [tariff_id for tariff_id in meta.tier_order if tariff_id not in shown_ids]
    if not shown_ids:
        _write(
            ws, cap_row + 1, 1,
            "Исходные тарифы выше сохранены без изменений. Отдельная таблица "
            "изменения состава не требуется: лимит не меняет ни один тариф.",
            end_column=last_column,
        )
        _write(
            ws, cap_row + 2, 1,
            _unaffected_sentence(unaffected, meta.tier_labels, cap=cap)
            + "Деньги не высвобождаются и не перераспределяются. План первого месяца "
            "и прогнозы относятся к этим исходным тарифам.",
            end_column=last_column,
        )
        return cap_row + 2
    options = {tariff_id: computed[tariff_id] for tariff_id in shown_ids}
    shown_types = _shown_types(options)
    _write(
        ws, cap_row + 1, 1,
        "Исходные тарифы выше сохранены без изменений. Для расчёта отдельного "
        "варианта проверяются количества, цены и суммы исходного тарифа. В рассчитанном "
        f"варианте лимит по типу «{type_name}» равен {cap}. Если денежная цель "
        "известна и после ограничения до неё остаётся доступная сумма, деньги могут быть "
        "переложены в типы с ненулевой долей в выборке без спама и известной положительной "
        "ценой. Сначала деньги делятся между подходящими типами пропорционально их доле, "
        "затем по одной единице добирается самый дешёвый подходящий тип, пока хватает "
        "денег и лимит допускает добавление. При перераспределении добавленные целые "
        "единицы укладываются в доступную сумму до цели. Состояние каждого варианта "
        "и причины отсутствия перераспределения приведены в таблице.",
        end_column=last_column,
    )
    row = cap_row + 2
    if shown_ids:
        _write(ws, row, 1, "Показатель", bold=True)
        for column, tariff_id in enumerate(shown_ids, start=2):
            end_col = last_column if column == len(shown_ids) + 1 and column < last_column else None
            _write(ws, row, column, meta.tier_labels[tariff_id], bold=True, end_column=end_col)
        row += 1
        for label, kind, values in _cap_rows(options, shown_types, currency):
            _write(ws, row, 1, label)
            ws.cell(row, 1).fill = FILL_LBL
            for column, value in enumerate(values, start=2):
                fmt = None
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    fmt = _money_format(value) if kind == "money" else "#,##0"
                end_col = last_column if column == len(shown_ids) + 1 and column < last_column else None
                _write(ws, row, column, UNKNOWN if value is None else value, numfmt=fmt, end_column=end_col)
            row += 1
    _write(
        ws, row, 1,
        _unaffected_sentence(unaffected, meta.tier_labels, cap=cap)
        + (_zero_types_sentence(shown_types) if all(option is not None for option in options.values()) else "")
        + _concentration_sentence(options)
        + "Остаток после перераспределения - сумма, которую расчёт не направил на новые "
        "целые единицы. Она может остаться из-за отсутствия подходящих типов или нехватки "
        "суммы на единицу подходящего типа. Неизрасходованная сумма до цели - цель минус "
        "итог варианта; отрицательное значение означает превышение цели. Неизвестная "
        "цель не заменяется нулём, перераспределение при ней не рассчитано. План первого "
        "месяца и прогнозы относятся к исходным "
        "тарифам. Для отдельного варианта они не пересчитаны; переносить на него их "
        "обещания или числа нельзя.",
        end_column=last_column,
    )
    return row


def render_tariff_options(
    ws: Worksheet, analysis: Mapping[str, Any], tariffs: Mapping[str, Any],
    currency: str, *, last_column: int, start_row: int = COMPOSITION_ROW,
) -> None:
    """Append the composition bridge, active capped alternatives, and non-spam basis."""
    _render_composition(ws, analysis, tariffs, start_row, last_column)
    caps = resolve_type_caps(tariffs)
    last = start_row + 10
    if caps:
        cap_cursor = CAP_ROW + start_row - COMPOSITION_ROW
        for capped_type, cap_value in caps.items():
            last = _render_cap(
                ws, tariffs, currency, cap_cursor, last_column,
                capped_type=capped_type, cap=cap_value,
            )
            cap_cursor = last + 2
    basis_row = last + 2
    ws.cell(start_row + 2, 3).hyperlink = Hyperlink(
        ref=ws.cell(start_row + 2, 3).coordinate, location=f"A{basis_row}"
    )
    render_nonspam_basis(ws, analysis, basis_row, last_column)
