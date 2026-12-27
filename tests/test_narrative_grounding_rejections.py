# -*- coding: utf-8 -*-
"""Boundary and grounding tests for epistemic narrative validation.

Validates rejection of 6 ungrounded affirmative assertions:
(a) Market/Search leadership for competitor sample.
(b) Sample generalization to market-wide demand.
(c) Extrapolation of site-level zero traffic to target-page absence.
(d) Structural expansion recommendation without page-structure evidence.
(e) Smooth link growth or absence of spikes without a schedule.
(f) Tariff gap closure claims without forecast support.

Validates acceptance of legitimate disclaimers with negation, fake templates,
and the human-reviewed final copy. Donor placeholders have been removed from
legacy resume fixtures so the original semantic rejection remains the cause
under the 3.0.0 gap-only ownership contract.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

import pytest

from linkscope.narrative.constants import PROMPT_VERSION, RESPONSE_SCHEMA_VERSION
from linkscope.narrative.errors import NarrativeValidationError
from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
from linkscope.narrative.io import canonical_json_bytes, sha256_bytes
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.narrative.validate import validate_narrative_response
from tests.test_report import make_contracts

GENUINE_FLAWED_RESUME = (
    "Проведен предварительный сравнительный анализ видимости и ссылочного профиля "
    "анализируемого ресурса на фоне конкурентной среды в сегменте пропусков для грузового "
    "автотранспорта. {domain} Текущий объем внешних ссылающихся площадок демонстрирует "
    "накопленный исходный ссылочный фундамент, однако уступает лидерам поисковой выдачи. "
    "Сопоставление с лидирующими игроками рынка показывает выраженное "
    "отставание по охвату внешних ресурсов. Органический поисковый трафик "
    "на целевые страницы в настоящее время отсутствует, что требует пересмотра "
    "стратегии поискового продвижения. {client_traffic} Среднерыночные показатели "
    "конкурентов подтверждают наличие стабильного органического спроса в данной тематике. "
    "{avg_traffic} Выявленное отставание указывает на необходимость планомерного "
    "масштабирования ссылочной массы и расширения структуры посадочных страниц."
)

GENUINE_FLAWED_RECOMMENDATIONS = (
    "Для преодоления разрыва с конкурентами рекомендуется планомерное распределение "
    "ссылочных сигналов по ключевым направлениям услуг компании. Приоритетным объектом "
    "распределения внешних ссылок выступает основная страница оформления пропусков "
    "https://example.com/target-1 наряду с общим доменом example.com. "
    "Среди доступных расчетных вариантов тарифная сетка предусматривает параметры "
    "полноценного сокращения дистанции до средних показателей ниши. "
    "Предложенный объем размещений ориентирован на постепенное наращивание трастовости "
    "посадочных разделов без резких скачков ссылочного профиля. "
    "Перед запуском ссылочной кампании сформированный перечень действий подлежит обязательному "
    "экспертному аудиту специалистами для уточнения графика публикаций."
)

FINAL_REVIEWED_RESUME = (
    "Проведен предварительный сравнительный анализ ссылочного профиля и поискового "
    "трафика по сохраненным данным источника. {domain} Текущий объем внешних ссылающихся "
    "площадок приведен по данным источника. Для сравнения приведено среднее "
    "по отобранным конкурентам. Оно чувствительно к высоким значениям отдельных сайтов "
    "и не характеризует положение каждого участника выборки. Для сайта клиента "
    "в сохраненных данных указан нулевой поисковый трафик. {client_traffic} Далее "
    "приведен средний показатель по тем же конкурентам. {avg_traffic} Эти показатели "
    "сами по себе не устанавливают позиции сайтов в поисковой выдаче и не обосновывают "
    "изменение структуры посадочных страниц."
)

FINAL_REVIEWED_RECOMMENDATIONS = (
    "Рассчитанный план первого месяца распределяет размещения между указанными в нем "
    "целевыми страницами. Страница https://example.com/target-1 входит в этот "
    "перечень. Расчетные варианты приведены для сопоставления параметров и структуры "
    "затрат. Объем размещений первого месяца приведен по рассчитанному "
    "плану. Перед запуском необходимо проверить состав размещений и "
    "согласовать график публикаций. Сам расчет не подтверждает результат продвижения."
)


def _packet(**kwargs: Any) -> dict[str, Any]:
    analysis, tariffs, forecast, plan = make_contracts(3)
    return build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test", **kwargs)


def _identity(packet: Mapping[str, Any], **overrides: Any) -> dict[str, Any]:
    identity = {
        "run_id": packet["run_id"],
        "evidence_sha256": sha256_bytes(canonical_json_bytes(packet)),
        "prompt_sha256": "a" * 64,
        "schema_sha256": "b" * 64,
        "prompt_version": PROMPT_VERSION,
        "schema_version": RESPONSE_SCHEMA_VERSION,
        "provider": "fake",
        "model": "fake-v1",
        "started_unix": 1000.0,
        "deadline_unix": 1300.0,
        "duration_seconds": 300,
    }
    identity.update(overrides)
    return identity


_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _valid(packet: Mapping[str, Any], identity: Mapping[str, Any]) -> dict[str, Any]:
    """Exactly what the shipped provider emits. Cases author on top of it."""
    return FakeNarrativeProvider().generate(packet, identity)


def _author(response: dict[str, Any], block: str, text: str) -> dict[str, Any]:
    """Replace one block's prose, keeping the facts the shipped template grounds.

    A case may cite facts the shipped template does not select; those are added
    here from its own text, so the difference from shipped behaviour stays in
    the case. It never removes a shipped fact id.
    """
    listed = list(
        dict.fromkeys(
            [*response["blocks"][block]["fact_ids"], *_PLACEHOLDER_RE.findall(text)]
        )
    )
    response["blocks"][block] = {"text": text, "fact_ids": listed}
    return response


def test_shipped_resume_block_grounds_the_evidence_it_prints() -> None:
    """Pin what the cases below author on top of.

    Every case in this file starts from the shipped response. If the shipped
    resume template stopped grounding its facts, those cases would keep passing
    on prose the product never emits, so the shipped grounding is asserted here.
    """
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    resume = response["blocks"]["resume"]
    assert resume["fact_ids"] == ["domain", "client_traffic", "avg_traffic"]
    assert _PLACEHOLDER_RE.findall(resume["text"]) == resume["fact_ids"]
    rendered = validate_narrative_response(response, packet, identity=identity)
    facts = facts_by_id(packet)
    for fact_id in resume["fact_ids"]:
        assert facts[fact_id]["clause"] in rendered["blocks"]["resume"]


def _create_handoff_fixture(
    dest_dir: Path, *, flawed: bool
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    packet = _packet()
    target_url = packet["plan_identity"]["first_month_page_urls"][0]
    facts = facts_by_id(packet)
    domain = str(facts["domain"]["value"])
    identity = _identity(packet)
    response = _valid(packet, identity)
    if flawed:
        _author(
            response,
            "resume",
            GENUINE_FLAWED_RESUME
        )
        _author(
            response,
            "recommendations",
            GENUINE_FLAWED_RECOMMENDATIONS.replace(
            "https://example.com/target-1", target_url
            ).replace("example.com", domain)
        )
    else:
        _author(
            response,
            "resume",
            FINAL_REVIEWED_RESUME
        )
        _author(
            response,
            "recommendations",
            FINAL_REVIEWED_RECOMMENDATIONS.replace(
            "https://example.com/target-1", target_url
            )
        )

    (dest_dir / "response.json").write_text(
        json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (dest_dir / "evidence.json").write_text(
        json.dumps(packet, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (dest_dir / "identity.json").write_text(
        json.dumps(identity, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with open(dest_dir / "response.json", encoding="utf-8") as f:
        loaded_resp = json.load(f)
    with open(dest_dir / "evidence.json", encoding="utf-8") as f:
        loaded_evid = json.load(f)
    with open(dest_dir / "identity.json", encoding="utf-8") as f:
        loaded_id = json.load(f)
    return loaded_resp, loaded_evid, loaded_id


# ---------------------------------------------------------------------------
# End-to-end handoff acceptance and rejection tests (self-contained via tmp_path)
# ---------------------------------------------------------------------------


def test_genuine_run_rejected_end_to_end(tmp_path: Path) -> None:
    """The flawed genuine prose from the cold host run must be rejected."""
    handoff_dir = tmp_path / "genuine_handoff"
    response, evidence, identity = _create_handoff_fixture(handoff_dir, flawed=True)
    with pytest.raises(NarrativeValidationError, match="asserts search or market leadership"):
        validate_narrative_response(response, evidence, identity=identity)


def test_final_reviewed_prose_accepted_end_to_end(tmp_path: Path) -> None:
    """The reviewer-approved final copy must validate cleanly."""
    handoff_dir = tmp_path / "final_handoff"
    response, evidence, identity = _create_handoff_fixture(handoff_dir, flawed=False)
    validated = validate_narrative_response(response, evidence, identity=identity)
    assert validated["run_id"] == identity["run_id"]
    assert "resume" in validated["blocks"]
    assert "recommendations" in validated["blocks"]


def test_fake_templates_accepted() -> None:
    """Offline FakeNarrativeProvider templates must pass validation cleanly."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    validated = validate_narrative_response(response, packet, identity=identity)
    assert set(validated["blocks"]) == {
        "resume",
        "budget",
        "gap",
        "risk",
        "recommendations",
    }


# ---------------------------------------------------------------------------
# Individual rejection tests for the 6 failure modes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flawed_phrase",
    [
        "уступает лидерам поисковой выдачи",
        "Сопоставление с лидирующими игроками рынка показывает отставание",
        "Сайты выборки являются лидерами ниши",
        "Выборка отражает лидерство на рынке",
        "Они занимают лидирующие позиции в поисковой выдаче",
        "Эти показатели устанавливают позиции сайтов в поисковой выдаче",
        "Сайты занимают ведущие места в поисковой выдаче",
    ],
)
def test_rejection_market_search_leadership(flawed_phrase: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{flawed_phrase}. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume asserts search or market leadership for competitor sample",
    ):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "flawed_phrase",
    [
        "Среднерыночные показатели конкурентов отражают ситуацию",
        "Показатели подтверждают наличие стабильного органического спроса в данной тематике",
        "Наблюдается выраженный органический спрос в нише",
        "Данные отражают устойчивый спрос в данной тематике",
        "В выборке виден рыночный спрос по направлению",
    ],
)
def test_rejection_market_demand(flawed_phrase: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{flawed_phrase}. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume generalizes sample metrics to market-wide demand",
    ):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "flawed_phrase",
    [
        "Органический поисковый трафик на целевые страницы в настоящее время отсутствует",
        "Поисковый трафик на целевые страницы отсутствует",
        "Трафик на посадочные разделы отсутствует",
        "Выявлено отсутствие поискового трафика на целевые страницы",
        "На целевые страницы органический поисковый трафик отсутствует",
        "Трафик целевых страниц отсутствует",
    ],
)
def test_rejection_target_page_traffic_absence(flawed_phrase: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{flawed_phrase}. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume asserts absence of target-page traffic from site-level source zero",
    ):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "flawed_phrase",
    [
        "Выявленное отставание указывает на необходимость расширения структуры посадочных страниц",
        "Рекомендуется расширение структуры посадочных страниц",
        "Необходимо изменение структуры посадочных страниц",
        "Требуется создание новых посадочных страниц",
        "Планируется масштабирование структуры посадочных страниц",
        "Рекомендуется расширение структуры сайта",
        "Целесообразно изменение структуры сайта",
    ],
)
def test_rejection_structural_expansion(flawed_phrase: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{flawed_phrase}. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume recommends structural expansion without page-structure evidence",
    ):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "flawed_phrase",
    [
        "Предложенный объем размещений ориентирован на постепенное наращивание трастовости посадочных разделов без резких скачков ссылочного профиля",
        "План обеспечивает постепенное наращивание без резких скачков",
        "Размещения обеспечивают плавный рост ссылочной массы",
        "Динамика публикаций выстраивается без резких скачков",
        "Обеспечивается равномерное наращивание ссылочного профиля",
        "Кампания проводится без резких всплесков",
    ],
)
def test_rejection_smooth_growth_schedule(flawed_phrase: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "recommendations",
        (
        f"{flawed_phrase}."
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block recommendations asserts smooth link growth or absence of spikes without a schedule",
    ):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "flawed_phrase",
    [
        "Среди доступных расчетных вариантов тарифная сетка предусматривает параметры полноценного сокращения дистанции до средних показателей ниши",
        "Тариф предусматривает сокращение дистанции до средних показателей",
        "План обеспечивает закрытие разрыва до средних",
        "Тарифная сетка обеспечивает сокращение дистанции",
        "Расчет ориентирован на ликвидацию разрыва со средними",
        "Тариф предусматривает устранение разрыва до средних",
        "Для преодоления разрыва со средними конкурентов выбран данный вариант",
    ],
)
def test_rejection_tariff_gap_closure(flawed_phrase: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "recommendations",
        (
        f"{flawed_phrase}."
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block recommendations asserts tariff gap closure without forecast support",
    ):
        validate_narrative_response(response, packet, identity=identity)


# ---------------------------------------------------------------------------
# Legitimate disclaimers with negation accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "disclaimer",
    [
        "Эти показатели сами по себе не устанавливают позиции сайтов в поисковой выдаче и не обосновывают изменение структуры посадочных страниц.",
        "Сам расчет не подтверждает результат продвижения.",
        "Данные выборки не подтверждают наличие стабильного органического спроса.",
        "Нулевой показатель домена не означает отсутствие трафика на целевые страницы.",
        "Показатели не обосновывают расширение структуры посадочных страниц.",
        "Показатели не обосновывают необходимость расширения структуры посадочных страниц.",
        "Показатели не служат основанием для изменения структуры посадочных страниц.",
        "Нет оснований для изменения структуры посадочных страниц.",
        "Расчет не подтверждает постепенное наращивание без резких скачков ссылочного профиля.",
        "Тарифная сетка не предусматривает закрытие разрыва до средних показателей.",
        "Тариф не предусматривает сокращение дистанции до средних показателей ниши.",
        "Расчет не устраняет разрыв со средними конкурентами.",
        "Сайты выборки не являются лидерами поисковой выдачи.",
        "Сайты выборки — не лидеры рынка.",
        "Анализ не свидетельствует о лидерстве в нише.",
        "Показатели выборки не могут обосновывать расширение структуры посадочных страниц.",
        "Значения не должны рассматриваться как среднерыночные.",
    ],
)
def test_legitimate_disclaimers_accepted(disclaimer: str) -> None:
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{disclaimer} "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    validated = validate_narrative_response(response, packet, identity=identity)
    assert validated["run_id"] == identity["run_id"]


# ---------------------------------------------------------------------------
# Boundary tests: negation does NOT cross clause boundaries
# ---------------------------------------------------------------------------


def test_negation_does_not_cross_sentence_boundary() -> None:
    """A negation in sentence 1 does not excuse an ungrounded assertion in sentence 2."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        "Показатели не подтверждают результат. Сайт уступает лидерам поисковой выдачи. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume asserts search or market leadership for competitor sample",
    ):
        validate_narrative_response(response, packet, identity=identity)


def test_negation_does_not_cross_contrasting_conjunction() -> None:
    """A negation before ', но' does not excuse an affirmative claim in the next clause."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "recommendations",
        (
        "Показатели не подтверждают результат, однако тарифная сетка предусматривает параметры полноценного сокращения дистанции до средних."
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block recommendations asserts tariff gap closure without forecast support",
    ):
        validate_narrative_response(response, packet, identity=identity)


def test_negation_does_not_cross_semicolon() -> None:
    """A negation before ';' does not excuse an affirmative claim in the second clause."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        "Показатели не подтверждают спрос; сайт уступает лидерам поисковой выдачи. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume asserts search or market leadership for competitor sample",
    ):
        validate_narrative_response(response, packet, identity=identity)


# ---------------------------------------------------------------------------
# Double negation regression tests (F2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "double_negation_phrase",
    [
        "Нельзя не считать конкурентов лидерами ниши",
        "Невозможно не считать конкурентов лидерами ниши",
        "Мы не можем не признавать сайты лидерами ниши",
        "Нет оснований не считать конкурентов лидерами ниши",
    ],
)
def test_rejection_affirmative_double_negation(double_negation_phrase: str) -> None:
    """Double negation is affirmative and must not excuse ungrounded claims."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{double_negation_phrase}. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume asserts search or market leadership for competitor sample",
    ):
        validate_narrative_response(response, packet, identity=identity)


# ---------------------------------------------------------------------------
# Following negation honest disclaimers (F3 positive controls)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "following_disclaimer",
    [
        "Органический спрос не измерялся в этом отчете.",
        "Данных об органическом спросе источник не содержит.",
        "Органический спрос в отчете не измерялся.",
        "Органический спрос данным отчетом не оценивался.",
        "Данных об органическом спросе в источнике нет.",
        "Органический спрос в сохраненных данных не учитывался.",
        "Органический спрос данными источника не подтверждается.",
    ],
)
def test_following_negation_honest_disclaimers_accepted(following_disclaimer: str) -> None:
    """Honest disclaimers with bounded following negation must be accepted."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{following_disclaimer} "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    validated = validate_narrative_response(response, packet, identity=identity)
    assert validated["run_id"] == identity["run_id"]


# ---------------------------------------------------------------------------
# Following negation adversarial controls (F3 adversarial controls)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adversarial_phrase",
    [
        "Органический спрос высокий, но мы не покупали ссылки.",
        "Органический спрос подтверждает стабильность, не вызывающую сомнений.",
        "Органический спрос не вызывает сомнений.",
        "Органический спрос в нише не вызывает сомнений.",
        "Органический спрос высок и не снижается.",
        "Органический спрос велик, мы не сомневаемся в успехе.",
        "В тематике есть органический спрос, и мы не должны его игнорировать.",
        "Органический спрос не может не измеряться.",
    ],
)
def test_adversarial_unrelated_negation_rejected(adversarial_phrase: str) -> None:
    """Unrelated negation elsewhere in sentence must NOT waive affirmative demand claims."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        f"{adversarial_phrase} "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume generalizes sample metrics to market-wide demand",
    ):
        validate_narrative_response(response, packet, identity=identity)


# ---------------------------------------------------------------------------
# Preexisting readiness/approval guard regression (F5)
# ---------------------------------------------------------------------------


def test_readiness_rejection_restored_guard() -> None:
    """Preexisting readiness guard must strictly reject unapproved delivery claims."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "resume",
        (
        "Отчет не напрямую готов к отправке клиенту. "
        "{domain} {client_traffic} {avg_traffic}"
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"block resume asserts approval or client readiness",
    ):
        validate_narrative_response(response, packet, identity=identity)


# ---------------------------------------------------------------------------
# Trailing disclaimer waiver run-on regressions (F7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("run_on_phrase", "block_name", "expected_match"),
    [
        (
            "Сайты выборки являются лидерами ниши отчет не содержит иных данных",
            "resume",
            r"asserts search or market leadership",
        ),
        (
            "Тариф закрывает разрыв данные не подтверждают прогноз",
            "recommendations",
            r"asserts tariff gap closure",
        ),
        (
            "Конкуренты лидеры поисковой выдачи источник не измерял позиции",
            "resume",
            r"asserts search or market leadership",
        ),
        (
            "Конкуренты лидеры ниши данных нет",
            "resume",
            r"asserts search or market leadership",
        ),
        (
            "Конкуренты лидеры ниши нет",
            "resume",
            r"asserts search or market leadership",
        ),
        (
            "В нише есть органический спрос отчет не содержит иных данных",
            "resume",
            r"generalizes sample metrics to market-wide demand",
        ),
        (
            "Сайты демонстрируют органический спрос данные не подтверждают прогноз",
            "resume",
            r"generalizes sample metrics to market-wide demand",
        ),
        (
            "Органический спрос велик данных нет",
            "resume",
            r"generalizes sample metrics to market-wide demand",
        ),
        (
            "Органический спрос высокий нет",
            "resume",
            r"generalizes sample metrics to market-wide demand",
        ),
    ],
)
def test_rejection_trailing_disclaimer_run_on_claims(
    run_on_phrase: str, block_name: str, expected_match: str
) -> None:
    """Run-on affirmative claims must not be excused by trailing disclaimer fragments."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    if block_name == "resume":
        _author(
            response,
            "resume",
            (
            f"{run_on_phrase}. "
            "{domain} {client_traffic} {avg_traffic}"
            )
        )
    else:
        _author(
            response,
            "recommendations",
            (
            f"{run_on_phrase}."
            )
        )
    with pytest.raises(NarrativeValidationError, match=expected_match):
        validate_narrative_response(response, packet, identity=identity)


# ---------------------------------------------------------------------------
# Target page priority & ranking controls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "priority_phrase",
    [
        "В качестве приоритетных адресов для планового ссылочного продвижения целесообразно использовать целевые посадочные страницы https://client.com/",
        "Приоритетным объектом распределения внешних ссылок выступает страница https://client.com/",
        "Страница https://client.com/ должна продвигаться в первую очередь",
        "Ключевой посадочной страницей для ссылок является https://client.com/",
        "Приоритетные страницы для размещения ссылок выбраны в таблице",
        "Первоочередным объектом распределения ссылок выступает данный раздел",
        "В первую очередь на целевую страницу https://client.com/ следует направить объем",
        "Целевая страница получает ссылки в первую очередь",
        "Приоритет отдается целевой странице https://client.com/",
        "Приоритетом является целевая страница https://client.com/",
        "Страница выступает ключевым целевым объектом размещения",
    ],
)
def test_rejection_unsupported_target_priority(priority_phrase: str) -> None:
    """Affirmative target priority and ranking claims must be rejected without authority."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "recommendations",
        (
        f"{priority_phrase}. "
        )
    )
    with pytest.raises(
        NarrativeValidationError,
        match=r"asserts unsupported target page priority or ranking without authority",
    ):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "neutral_phrase",
    [
        "Рассчитанный план первого месяца распределяет размещения между указанными в нем целевыми страницами. Страница https://client.com/ входит в этот перечень",
        "Целевые посадочные страницы https://client.com/ входят в расчетный перечень проекта",
        "В качестве ориентира для сопоставления используется среднее арифметическое значение",
        "Основной домен клиента представлен в анализе",
        "Ключевые направления услуг компании",
        "Главная страница сайта client.com входит в расчетный перечень",
        "Сверьте основные параметры тарифа",
    ],
)
def test_acceptance_neutral_membership_and_ordinary_words(neutral_phrase: str) -> None:
    """Neutral membership phrasing and ordinary words outside URL ranking must be accepted."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "recommendations",
        (
        f"{neutral_phrase}. "
        )
    )
    validate_narrative_response(response, packet, identity=identity)

@pytest.mark.parametrize(
    "disclaimed_phrase",
    [
        "Расчет не устанавливает приоритет целевых страниц https://client.com/",
        "Перечень не определяет первоочередность посадочных страниц",
        "Данный порядок не означает, что страница https://client.com/ продвигается в первую очередь",
    ],
)
def test_acceptance_disclaimed_target_priority(disclaimed_phrase: str) -> None:
    """Legitimate disclaimers with negation regarding target priority must be accepted."""
    packet = _packet()
    identity = _identity(packet)
    response = _valid(packet, identity)
    _author(
        response,
        "recommendations",
        (
        f"{disclaimed_phrase}. "
        )
    )
    validate_narrative_response(response, packet, identity=identity)

