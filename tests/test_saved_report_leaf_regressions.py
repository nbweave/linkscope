"""Synthetic regressions for cap copy, planned URLs and reference comparisons."""

from __future__ import annotations

from copy import deepcopy
from statistics import median

import pytest
from openpyxl import Workbook

from linkscope.modules.texts import GAP_SIGN_SENTENCE, render_conclusion_blocks, render_offer_lead
from linkscope.narrative.errors import NarrativeValidationError
from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
from linkscope.narrative.validate import _check_scope, validate_narrative_response
from linkscope.reporting.contracts import LINK_TYPES, TARIFF_IDS, TARIFF_LABELS
from linkscope.reporting.tariff_options import CAP_ROW, _render_cap
from linkscope.tariffs.submit_cap import DEFAULT_SUBMIT_CAP, build_capped_option
from tests.test_narrative_validate import _identity, _valid
from tests.test_report import make_contracts


def _tariffs(submits: tuple[int, ...], *, other_types: bool = True) -> dict:
    prices = {key: index + 2 for index, (key, _label) in enumerate(LINK_TYPES)}
    blocks = {}
    for tariff_id, count in zip(TARIFF_IDS, submits, strict=True):
        quantities = {key: 1 if other_types else 0 for key, _label in LINK_TYPES}
        quantities["submits"] = count
        total = sum(prices[key] * amount for key, amount in quantities.items())
        blocks[tariff_id] = {
            "quantities": quantities,
            "total": total,
            "target_amount": total + 17,
        }
    return {
        "tariffs": blocks,
        "price_list": {"currency": "EUR", "unit_prices": prices},
        "type_proportions": {"submits": 1},
    }


def _cap_sheet(tariffs: dict):
    before = deepcopy(tariffs)
    sheet = Workbook().active
    _render_cap(sheet, tariffs, "EUR", CAP_ROW, 8)
    assert tariffs == before
    text = " ".join(str(cell.value) for row in sheet for cell in row if cell.value is not None)
    return sheet, text


@pytest.mark.parametrize("submits", [0, 64, DEFAULT_SUBMIT_CAP - 1, DEFAULT_SUBMIT_CAP])
def test_nonbinding_cap_copy_keeps_nonzero_types_and_has_no_absent_table_references(submits):
    tariffs = _tariffs((submits,) * len(TARIFF_IDS))
    for tariff_id in TARIFF_IDS:
        option = build_capped_option(tariffs, tariff_id)
        assert not option["cap_binding"]
        assert option["original"]["quantities"]["crowd"] > 0
        assert option["variant"]["quantities"] == option["original"]["quantities"]
        assert option["variant"]["total"] == option["original"]["total"]
    sheet, text = _cap_sheet(tariffs)
    assert sheet.cell(CAP_ROW + 2, 1).value.startswith("Ограничение не меняет тарифы")
    assert sheet.cell(CAP_ROW + 3, 1).value is None
    assert all(label in text for label in TARIFF_LABELS.values())
    assert "состав и суммы совпадают с исходными" in text
    assert "ноль и в" not in text
    assert "показана отдельной строкой" not in text
    assert "остатком выше" not in text
    assert not any(cell.value == "Показатель" for row in sheet for cell in row)


def test_binding_zero_note_scopes_its_claim_to_displayed_baskets():
    tariffs = _tariffs((1, 2, 3, DEFAULT_SUBMIT_CAP + 1), other_types=False)
    tariffs["tariffs"]["starter"]["quantities"]["crowd"] = 10
    tariffs["tariffs"]["starter"]["total"] += 10 * tariffs["price_list"]["unit_prices"]["crowd"]
    tariffs["tariffs"]["starter"]["target_amount"] += 10 * tariffs["price_list"]["unit_prices"]["crowd"]
    sheet, text = _cap_sheet(tariffs)
    zero_note = next(str(cell.value) for row in sheet for cell in row
                     if isinstance(cell.value, str) and "ноль и в" in cell.value)
    assert "Крауд-маркетинг" in zero_note
    assert "в показанных исходных тарифах" in zero_note
    assert "соответствующих вариантах" in zero_note
    assert not any(cell.value == "Крауд-маркетинг, в исходном тарифе" for row in sheet for cell in row)
    assert "Сабмиты, в исходном тарифе" in text


@pytest.mark.parametrize("invalid", ["missing_quantity", "wrong_total", "missing_price"])
def test_uncomputed_cap_options_keep_diagnostics_without_asserting_zero_types(invalid):
    tariffs = _tariffs((1, 2, 3, DEFAULT_SUBMIT_CAP + 1), other_types=False)
    if invalid == "missing_quantity":
        del tariffs["tariffs"]["scale"]["quantities"]["crowd"]
    elif invalid == "wrong_total":
        tariffs["tariffs"]["scale"]["total"] += 1
    else:
        tariffs["price_list"]["unit_prices"]["submits"] = None
    _sheet, text = _cap_sheet(tariffs)
    assert "Вариант не рассчитан: проверьте количества, цены и суммы исходного тарифа" in text
    assert "нет данных" in text
    assert "ноль и в" not in text


@pytest.mark.parametrize("target,weights,reason", [
    (100, {"crowd": 1}, "нет суммы для перераспределения"),
    (800, {"crowd": 1}, "нет суммы для перераспределения"),
    (802, {"crowd": 1}, "не хватает на целую единицу подходящего типа"),
    (804, {"submits": 1}, "переложить деньги не во что"),
    (None, {"crowd": 1}, "денежная цель неизвестна"),
])
def test_binding_copy_names_the_actual_reason_money_was_not_redistributed(target, weights, reason):
    tariffs = _tariffs((DEFAULT_SUBMIT_CAP + 1,) * len(TARIFF_IDS), other_types=False)
    tariffs["price_list"]["unit_prices"]["crowd"] = 3
    tariffs["type_proportions"] = weights
    for block in tariffs["tariffs"].values():
        block["target_amount"] = target
    options = {tariff_id: build_capped_option(tariffs, tariff_id) for tariff_id in TARIFF_IDS}
    sheet, text = _cap_sheet(tariffs)
    rows = {sheet.cell(row, 1).value: row for row in range(CAP_ROW + 2, sheet.max_row + 1)}
    for column, tariff_id in enumerate(TARIFF_IDS, start=2):
        option = options[tariff_id]
        assert option["variant"]["redistributed_amount"] == 0
        assert sheet.cell(rows["Итог варианта, EUR"], column).value == option["variant"]["total"]
        assert sheet.cell(rows["Неизрасходовано до цели, EUR"], column).value == (
            "нет данных" if target is None else option["variant"]["unspent_to_target"]
        )
        assert reason in sheet.cell(rows["Кому переложены деньги"], column).value.lower()
        assert reason in sheet.cell(rows["Состояние варианта"], column).value.lower()
    assert "денежная цель не превышается" not in text
    assert "а освободившиеся деньги переложены" not in text
    assert "Остаток, которого не хватает на целую единицу" not in text


def test_partial_redistribution_into_one_type_does_not_claim_all_freed_money_was_spent():
    tariffs = _tariffs((DEFAULT_SUBMIT_CAP + 1,) * len(TARIFF_IDS), other_types=False)
    tariffs["price_list"]["unit_prices"]["crowd"] = 3
    tariffs["type_proportions"] = {"crowd": 1}
    for block in tariffs["tariffs"].values():
        block["target_amount"] = 804
    option = build_capped_option(tariffs, "scale")
    assert (option["freed_amount"], option["variant"]["redistributed_amount"],
            option["variant"]["remainder_amount"]) == (4, 3, 1)
    _sheet, text = _cap_sheet(tariffs)
    assert "Деньги переложены в один тип: Крауд-маркетинг" in text
    assert "целиком" not in text
    assert "Остаток после перераспределения, EUR" in text


def test_all_uncomputed_options_describe_a_conditional_calculation_not_achieved_compliance():
    tariffs = _tariffs((DEFAULT_SUBMIT_CAP + 1,) * len(TARIFF_IDS), other_types=False)
    for block in tariffs["tariffs"].values():
        del block["quantities"]["crowd"]
    _sheet, text = _cap_sheet(tariffs)
    assert "Для расчёта отдельного варианта проверяются количества, цены и суммы" in text
    assert "В рассчитанном варианте" in text
    assert "Вариант не рассчитан: проверьте количества, цены и суммы исходного тарифа" in text
    assert "денежная цель не превышается" not in text
    assert "а освободившиеся деньги переложены" not in text
    assert "ноль и в" not in text


@pytest.mark.parametrize("url", [
    "https://alpha.example/service/",
    "http://beta.example/catalogue",
    "https://alpha.example:8443/service?lang=ru",
    "https://alpha.example/service:",
    "https://alpha.example/service?key=value:",
])
@pytest.mark.parametrize("separator", [": ", "; ", ". ", " "])
def test_planned_urls_allow_prose_punctuation_without_changing_identity(url, separator):
    packet = {"plan_identity": {"first_month_page_urls": [url]}, "facts": []}
    _check_scope("recommendations", f"Страница {url}{separator}сверьте состав размещений.", packet)


@pytest.mark.parametrize("url", [
    "https://foreign.example/service/: ",
    "https://alpha.example/other/: ",
    "https://alpha.example:8443/service/: ",
    "https://alpha.example/service/?key=: ",
    "https://alpha.example/service/#part: ",
    "https://alpha.example/service/:: ",
    "https://alpha.example/service/:слово ",
    "https://alpha.example/service/:",
])
def test_colon_normalization_rejects_urls_outside_exact_plan_scope(url):
    packet = {"plan_identity": {"first_month_page_urls": ["https://alpha.example/service/"]},
              "facts": []}
    with pytest.raises(NarrativeValidationError, match="URL not in plan_identity"):
        _check_scope("recommendations", f"Страница {url}сверьте состав размещений.", packet)


def test_a_colon_in_the_actual_planned_url_cannot_be_removed():
    packet = {"plan_identity": {"first_month_page_urls": ["https://alpha.example/service:"]},
              "facts": []}
    with pytest.raises(NarrativeValidationError, match="URL not in plan_identity"):
        _check_scope("recommendations", "Страница https://alpha.example/service сверяется с планом.", packet)
    with pytest.raises(NarrativeValidationError, match="URL not in plan_identity"):
        _check_scope("resume", "Страница https://alpha.example/service: сверяется с планом.", packet)


def test_full_narrative_accepts_a_planned_url_followed_by_a_prose_colon():
    documents = make_contracts(3)
    packet = build_evidence_packet(*documents, run_id="planned-prose")
    identity = _identity(packet)
    response = _valid(packet, identity)
    url = packet["plan_identity"]["first_month_page_urls"][0]
    text = f"Страница {url}: сверьте состав размещений перед запуском."
    response["blocks"]["recommendations"] = {"text": text, "fact_ids": []}
    result = validate_narrative_response(response, packet, identity=identity)
    assert result["blocks"]["recommendations"] == text


@pytest.mark.parametrize("non_spam", [0, 3, 75, 80])
def test_offer_lead_reports_populations_without_an_unconditional_weakness_claim(non_spam):
    documents = make_contracts(3)
    analysis = documents[0]
    analysis["client"]["metrics"]["referring_domains"] = {"available": True, "value": 80}
    analysis["client"]["metrics"]["referring_domains_non_spam"] = {
        "available": True, "value": non_spam,
    }
    before = deepcopy(documents)
    lead = render_offer_lead(*documents)
    assert "доменов-доноров - 80" in lead
    assert f"без спама по данным источника - {non_spam}" in lead
    assert "полной совокупности" in lead
    assert "выборке" in lead
    assert "только" not in lead
    assert "сильной стороной не является" not in lead
    assert "в среднем" not in lead.lower()
    assert documents == before


def test_reference_mean_facts_do_not_become_medians_when_comparisons_disagree():
    documents = make_contracts(3)
    analysis = documents[0]
    mean = 70
    for peer, value in zip(analysis["competitors"], (10, 100, 100), strict=True):
        peer["metrics"]["referring_domains"] = {"available": True, "value": value}
    analysis["client"]["metrics"]["referring_domains"] = {"available": True, "value": 80}
    analysis["averages"]["referring_domains"] = {"available": True, "value": mean}
    analysis["gaps"]["referring_domains"] = {"available": True, "value": mean - 80}
    before = deepcopy(documents)
    packet = build_evidence_packet(*documents, run_id="reference-means")
    facts = facts_by_id(packet)
    assert len(facts) == 20
    assert median((10, 100, 100)) - 80 > 0 > facts["donors_gap"]["value"]
    assert facts["avg_rd"]["value"] == 70
    assert facts["avg_rd"]["provenance"] == "analysis.averages.referring_domains"
    assert facts["donors_gap"]["value"] == -10
    assert facts["donors_gap"]["provenance"] == "analysis.gaps.referring_domains"
    for fact_id in ("avg_rd", "avg_rd_non_spam", "avg_traffic", "donors_gap", "traffic_gap"):
        clause = facts[fact_id]["clause"].lower()
        assert "средн" in clause and "арифметическ" in clause
        assert "справочно" in clause
        assert "медиан" not in clause
    gap = render_conclusion_blocks(*documents)["gap"]
    assert "Справочная расчётная разница со средним арифметическим" in gap
    assert "по всем числовым строкам" in GAP_SIGN_SENTENCE
    assert "основной ориентир - медиана" in GAP_SIGN_SENTENCE
    assert "Среднее арифметическое и разница с ним приведены справочно" in GAP_SIGN_SENTENCE
    assert documents == before
