# -*- coding: utf-8 -*-
"""Client warning copy shows human precision without merging different values."""

from __future__ import annotations

from linkscope.reporting.warnings import russian_description


def test_long_decimal_tail_is_rounded_in_client_copy() -> None:
    text = russian_description(
        "HORIZON_UNREACHABLE",
        "nature cap 1.500 <= T_max 30.91666666666666666666666667; gap never closes, requested N=12",
    )
    assert text == (
        "Допустимый прирост доноров в месяц: 1,5; наибольший прирост у конкурентов: 30,92. "
        "Отставание не устраняется; запрошенный срок: 12 мес. Пересмотрите план."
    )


def test_close_values_in_one_sentence_are_not_merged() -> None:
    text = russian_description(
        "HORIZON_UNREACHABLE",
        "nature cap 1.500 <= T_max 1.504; gap never closes, requested N=12",
    )
    assert "в месяц: 1,5;" in text
    assert "у конкурентов: 1,504." in text


def test_limited_horizon_pair_is_not_merged() -> None:
    text = russian_description(
        "HORIZON_UNREACHABLE",
        "nature cap 2.004 < required D 2.001; actual horizon 13.4567, requested N=12",
    )
    assert "в месяц: 2,004;" in text
    assert "требуется 2,001." in text
    assert "Расчётный срок: 13,46 мес." in text


def test_limited_horizon_just_above_the_request_is_not_shown_as_equal() -> None:
    text = russian_description(
        "HORIZON_UNREACHABLE",
        "nature cap 2.004 < required D 2.001; actual horizon 12.004, requested N=12",
    )
    assert "Расчётный срок: 12,004 мес.; запрошенный срок: 12 мес." in text


def test_nonzero_value_is_not_rounded_to_zero() -> None:
    text = russian_description("BUDGET_BELOW_MINIMUM", "real cost 0.004 raised to geo floor 20000")
    assert "месячного объёма ссылок: 0,004;" in text


def test_measured_zero_stays_zero() -> None:
    text = russian_description("BUDGET_BELOW_MINIMUM", "real cost 0 raised to geo floor 20000")
    assert "месячного объёма ссылок: 0;" in text
    assert "по региону 20000." in text


def test_floor_warning_does_not_claim_the_tariff_sums_were_raised() -> None:
    """Exact operator targets keep their sums; the copy must not contradict the tables."""
    text = russian_description("BUDGET_BELOW_MINIMUM", "real cost 0 raised to geo floor 20000")
    assert text.startswith("Стоимость расчётного месячного объёма ссылок: 0;")
    assert "повышен" not in text
    assert "Итоговые суммы тарифов показаны в таблицах" in text


def test_percent_pair_keeps_a_distinct_threshold() -> None:
    text = russian_description(
        "LOW_CLASSIFICATION_COVERAGE", "coverage=0.49999 < 0.50 (classified_not_other / n)"
    )
    assert "Тип определён для 49,999% доноров" in text
    assert "необходимый минимум: 50%" in text


def test_other_share_percent_is_rounded() -> None:
    text = russian_description("OTHER_SHARE_ABOVE_THRESHOLD", "other share 0.948571 > 0.2")
    assert 'Доля категории "Прочее": 94,86%; порог: 20%.' in text


def test_anomaly_value_and_median_share_one_precision() -> None:
    text = russian_description(
        "ANOMALOUS_COMPETITOR", "rival.example referring_domains=12.3333333 median=12.3344"
    )
    assert "rival.example: домены-доноры 12,333, медиана 12,334." in text


def test_potential_ratio_and_threshold_are_not_merged() -> None:
    text = russian_description(
        "FORECAST_POTENTIAL_ONLY",
        "максимальное отношение достижимого трафика к текущему 3,0004 превышает порог 3 "
        "(на нулевой месяц 2,71828)",
    )
    assert "к текущему: 3,0004;" in text
    assert "порог: 3;" in text
    assert "на нулевой месяц: 2,718." not in text
    assert "на нулевой месяц: 2,7183." in text
