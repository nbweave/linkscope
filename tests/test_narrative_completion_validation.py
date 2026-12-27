# -*- coding: utf-8 -*-
"""Independent-review counterexamples. Written statically; execution is external."""

from __future__ import annotations

from typing import Any

import pytest
from jsonschema import Draft202012Validator

from linkscope.narrative.constants import REQUIRED_BLOCKS
from linkscope.narrative.errors import NarrativeValidationError
from linkscope.narrative.evidence import facts_by_id
from linkscope.narrative.io import RESPONSE_SCHEMA_PATH, load_json
from linkscope.narrative.validate import validate_narrative_response
from tests.test_narrative_validate import _identity, _packet, _valid


def _case(block: str, text: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"][block] = {"text": text, "fact_ids": []}
    return response, packet, identity


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
@pytest.mark.parametrize("text", ["", " ", "\t\n\r", "\u00a0", "\u200b\ufeff", "... - !"])
def test_empty_or_nonmeaningful_block_is_rejected_before_boilerplate(
    block: str, text: str
) -> None:
    response, packet, identity = _case(block, text)
    with pytest.raises(NarrativeValidationError):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
@pytest.mark.parametrize("text", ["", " \t\n", "\u00a0"])
def test_response_schema_itself_rejects_blank_blocks(block: str, text: str) -> None:
    response, _packet_value, _identity_value = _case(block, text)
    validator = Draft202012Validator(load_json(RESPONSE_SCHEMA_PATH))
    assert not validator.is_valid(response)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
@pytest.mark.parametrize(
    "quantity",
    [
        "пять", "десять", "сто", "двести", "дважды", "половину", "две трети",
        "один", "одной", "трёх", "четыре", "семь", "восемь", "одиннадцать",
        "двадцать", "сорок", "пятьдесят", "пятидесяти", "девяносто",
        "триста", "четыреста", "пятьсот", "двухсот", "тремястами",
        "десяток", "тройка", "тысяча", "миллион", "пара", "четверть",
        "пя\u200bть", "пя\u0301ть", "five", "half", "twice",
    ],
)
def test_written_quantities_are_rejected_in_every_block(block: str, quantity: str) -> None:
    response, packet, identity = _case(block, f"По оценке получено {quantity} доноров.")
    with pytest.raises(NarrativeValidationError, match="quantity in words"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
@pytest.mark.parametrize("numeral", ["①", "²", "Ⅴ", "½", "５", "٥", "⅔", "一", "999"])
def test_unicode_and_ascii_numerals_are_rejected_before_normalization(
    block: str, numeral: str
) -> None:
    response, packet, identity = _case(block, f"У клиента {numeral} доноров.")
    with pytest.raises(NarrativeValidationError, match="invented number"):
        validate_narrative_response(response, packet, identity=identity)


def test_reviewed_five_donors_counterexample_is_rejected() -> None:
    response, packet, identity = _case(
        "resume",
        "По нашей оценке у клиента примерно пять сильных доноров и десять слабых площадок.",
    )
    with pytest.raises(NarrativeValidationError, match="quantity in words"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", ["resume", "recommendations"])
@pytest.mark.parametrize(
    "text",
    [
        "Сравните состав размещений с командой клиента.",
        "Однако стоимость следует обсудить отдельно.",
        "Пятница подходит для обсуждения; семинар посвящён качеству площадок.",
        "Отчёт не согласован с клиентом и не готов к передаче клиенту.",
        "Перед согласованием нужна проверка исходных данных.",
    ],
)
def test_meaningful_qualitative_prose_remains_usable(block: str, text: str) -> None:
    response, packet, identity = _case(block, text)
    result = validate_narrative_response(response, packet, identity=identity)
    assert result["blocks"][block] == text


@pytest.mark.parametrize("block", ["budget", "gap", "risk"])
@pytest.mark.parametrize(
    "text",
    [
        "Сравните состав размещений с командой клиента.",
        "Однако стоимость следует обсудить отдельно.",
        "Пятница подходит для обсуждения; семинар посвящён качеству площадок.",
        "Отчёт не согласован с клиентом и не готов к передаче клиенту.",
        "Перед согласованием нужна проверка исходных данных.",
    ],
)
def test_code_owned_blocks_reject_meaningful_qualitative_prose(block: str, text: str) -> None:
    response, packet, identity = _case(block, text)
    with pytest.raises(NarrativeValidationError, match="code-owned"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
@pytest.mark.parametrize(
    "text",
    [
        "Отчёт полностью готов к передаче клиенту и согласован.",
        "Документ одобрен клиентом.",
        "Бюджет утверждён.",
        "Тарифы согласованы с клиентом.",
        "Отчёт го\u200bтов к передаче клиенту.",
        "Approved for client delivery.",
    ],
)
def test_readiness_and_approval_claims_are_rejected_across_blocks(
    block: str, text: str
) -> None:
    response, packet, identity = _case(block, text)
    with pytest.raises(NarrativeValidationError, match="approval or client readiness"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
@pytest.mark.parametrize(
    "host", ["casino-x.example", "www.casino-x.example", "казино.рф", "casino-x．example"]
)
def test_fabricated_bare_hosts_are_rejected_without_network(block: str, host: str) -> None:
    response, packet, identity = _case(block, f"Основной конкурент - {host}.")
    with pytest.raises(NarrativeValidationError, match="host not in evidence"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
def test_fabricated_scheme_url_is_rejected_in_every_block(block: str) -> None:
    response, packet, identity = _case(block, "Смотрите https://casino-x.example/new-plan.")
    with pytest.raises(NarrativeValidationError, match="URL"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", ["resume", "recommendations"])
def test_bare_evidence_host_is_allowed(block: str) -> None:
    packet = _packet()
    host = str(facts_by_id(packet)["domain"]["value"])
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"][block] = {"text": f"Обсудите сайт {host} с командой.", "fact_ids": []}
    assert validate_narrative_response(response, packet, identity=identity)["blocks"][block]


@pytest.mark.parametrize("block", ["budget", "gap", "risk"])
def test_code_owned_blocks_reject_bare_evidence_host_when_paired_with_editorial_prose(
    block: str,
) -> None:
    packet = _packet()
    host = str(facts_by_id(packet)["domain"]["value"])
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"][block] = {"text": f"Обсудите сайт {host} с командой.", "fact_ids": []}
    with pytest.raises(NarrativeValidationError, match="code-owned"):
        validate_narrative_response(response, packet, identity=identity)


def test_exact_planned_url_allowed_only_in_recommendations() -> None:
    packet = _packet()
    url = "https://client.example/landing"
    packet["plan_identity"]["first_month_page_urls"] = [url]
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"]["recommendations"] = {"text": f"Проверьте {url}.", "fact_ids": []}
    assert validate_narrative_response(response, packet, identity=identity)
    response["blocks"]["risk"] = {"text": f"Проверьте {url}.", "fact_ids": []}
    with pytest.raises(NarrativeValidationError, match="URL"):
        validate_narrative_response(response, packet, identity=identity)


def test_known_host_does_not_authorize_an_invented_bare_path() -> None:
    packet = _packet()
    host = str(facts_by_id(packet)["domain"]["value"])
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"]["recommendations"] = {
        "text": f"Проверьте {host}/invented.", "fact_ids": []
    }
    with pytest.raises(NarrativeValidationError, match="bare URL"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("text", ["{client_traffic}{avg_traffic}", "{client_traffic}Продолжение."])
def test_adjacent_clause_or_prose_is_rejected(text: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"]["resume"] = {"text": text, "fact_ids": ["client_traffic", "avg_traffic"]}
    with pytest.raises(NarrativeValidationError, match="separated by whitespace"):
        validate_narrative_response(response, packet, identity=identity)


def test_whitespace_separated_clauses_render_readably() -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    response["blocks"]["resume"] = {
        "text": "{client_traffic} {avg_traffic}", "fact_ids": ["client_traffic", "avg_traffic"]
    }
    facts = facts_by_id(packet)
    result = validate_narrative_response(response, packet, identity=identity)
    assert result["blocks"]["resume"] == facts["client_traffic"]["clause"] + " " + facts["avg_traffic"]["clause"]
