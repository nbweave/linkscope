# -*- coding: utf-8 -*-
"""Client clauses show at most two decimals while facts keep full precision."""

from __future__ import annotations

import pytest

from linkscope.narrative.evidence import _display_precision, build_evidence_packet
from tests.test_report import make_contracts


@pytest.mark.parametrize(
    ("display", "expected"),
    [
        ("1014,166667", "1014,17"),
        ("682,166667", "682,17"),
        ("61,5", "61,5"),
        ("332", "332"),
        ("0,125", "0,13"),
        ("2,000", "2"),
        ("-3,14159", "-3,14"),
        # A measured nonzero value must never read as zero.
        ("0,004", "0,004"),
        ("0,001", "0,001"),
        ("0,009", "0,01"),
        ("1234567,891234", "1234567,89"),
        ("9999999,999", "10000000"),
        ("н/д", "н/д"),
        ("не рассчитывается от нулевого текущего значения", "не рассчитывается от нулевого текущего значения"),
        ("peer-consult-a.example", "peer-consult-a.example"),
    ],
)
def test_display_precision(display: str, expected: str) -> None:
    assert _display_precision(display) == expected


def test_display_precision_ignores_non_strings() -> None:
    assert _display_precision(None) is None


def test_average_clause_is_rounded_but_the_fact_value_is_exact() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    exact = 1014.1666666666666
    average = analysis["averages"]["referring_domains"]
    if isinstance(average, dict):
        average["value"] = exact
    else:
        analysis["averages"]["referring_domains"] = exact
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="precision")
    fact = {item["id"]: item for item in packet["facts"]}["avg_rd"]
    # Donor domains are counted in whole units for the reader; the stored fact
    # keeps full precision.
    assert fact["display"] == "1014"
    assert fact["value"] == pytest.approx(exact)
    assert "1014" in fact["clause"]
    assert "166667" not in fact["clause"]
    assert "1014,17" not in fact["clause"]
