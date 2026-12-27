# -*- coding: utf-8 -*-
"""Targeted tests for SA-02 sample semantics and canonical non-spam isolation.

Verifies the 5 mandatory falsifiers:
1. Limited classified sample does not populate canonical referring_domains_non_spam,
   averages, or gaps (unavailable, never sample count or extrapolated).
2. Category shares normalize against the classified sample basis and sum to 1.0,
   not ~0.1 against full referring domains.
3. Exact upstream non-spam population metric is preserved and not overwritten by sample.
4. Edge cases (empty, duplicate donors, all-spam) fail safely without manufacturing
   zero population metrics.
5. Ordinary fixture with RD=180 and 5 donor rows normalizes shares against 5-row basis,
   keeps non-spam population unavailable, and tariff V-38 gate cleanly blocks output.
"""

from __future__ import annotations

from typing import Any

import pytest

from linkscope.modules.analysis import analyze
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.status import DiagnosticCode
from linkscope.pipeline.steps import _require_explicit_g_fallback
from linkscope.tariffs.models import TariffsInputError


def _minimal_raw(
    client_domain: str,
    competitor_domains: list[str],
    *,
    client_rd: float = 1000,
    competitor_rd: float = 1000,
    client_rd_ns: int | None = None,
    competitor_rd_ns: int | None = None,
) -> dict[str, Any]:
    def exact_metric(value: int) -> dict[str, Any]:
        return {
            "available": True,
            "value": value,
            "basis": "exact_population",
            "source": "test_declared_exact_population",
        }

    client_obj: dict[str, Any] = {"domain": client_domain}
    if client_rd_ns is not None:
        client_obj["metrics"] = {
            "referring_domains_non_spam": exact_metric(client_rd_ns)
        }
    competitor_objs: list[dict[str, Any]] = []
    domains: dict[str, Any] = {
        client_domain: {
            "domain": client_domain,
            "role": "client",
            "backlinks": 5000,
            "referring_domains": client_rd,
            "url_rating": 15,
            "domain_rating": 30,
            "url_traffic": 2500,
            "keywords": 120,
            "dofollow_share": 0.7,
            "nofollow_share": 0.3,
            "links_growth": 50,
            "referring_domains_growth": 20,
        }
    }
    for comp in competitor_domains:
        comp_obj: dict[str, Any] = {"domain": comp}
        if competitor_rd_ns is not None:
            comp_obj["metrics"] = {
                "referring_domains_non_spam": exact_metric(competitor_rd_ns)
            }
        competitor_objs.append(comp_obj)
        domains[comp] = {
            "domain": comp,
            "role": "competitor",
            "backlinks": 4000,
            "referring_domains": competitor_rd,
            "url_rating": 12,
            "domain_rating": 28,
            "url_traffic": 2000,
            "keywords": 100,
            "dofollow_share": 0.6,
            "nofollow_share": 0.4,
            "links_growth": 40,
            "referring_domains_growth": 15,
        }
    return {
        "client": client_obj,
        "competitors": competitor_objs,
        "domains": domains,
    }


def _donor(
    subj: str,
    donor_domain: str,
    cat: str = "crowd",
    *,
    spam: bool = False,
    placement: str = "inner",
) -> dict[str, Any]:
    return {
        "subject_domain": subj,
        "donor_domain": donor_domain,
        "primary_category": cat,
        "all_categories": [cat],
        "placement": placement,
        "is_spam": spam,
        "is_sitewide": False,
        "confidence": 1.0,
        "pbn_score": 0,
        "needs_human_review": False,
        "evidence": [],
        "method": "rule",
        "rules_version": "1",
    }


def test_falsifier_1_sample_does_not_populate_canonical_population_metric() -> None:
    """Falsifier 1: Full RD=1000, sample=100, sampled non-spam=80.

    Canonical non-spam population and G must be unavailable (never 80 or extrapolated).
    """
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=1000, competitor_rd=1000)

    # 100 donors: 80 crowd, 20 spam
    donors = [_donor(client, f"d-client-{i}.com", "crowd") for i in range(80)] + [
        _donor(client, f"d-client-spam-{i}.com", "crowd", spam=True) for i in range(20)
    ]
    for c in competitors:
        donors.extend([_donor(c, f"d-{c}-{i}.com", "articles") for i in range(70)])
        donors.extend([_donor(c, f"d-{c}-spam-{i}.com", "articles", spam=True) for i in range(30)])

    result = analyze(raw, {"donors": donors})

    # Client referring_domains_non_spam must be unavailable (available=False, value=None)
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is False
    assert client_ns["value"] is None
    assert result.methods[client]["referring_domains_non_spam"] == "not_available"

    # Competitor referring_domains_non_spam must also be unavailable
    for comp in result.schema["competitors"]:
        c_ns = comp["metrics"]["referring_domains_non_spam"]
        assert c_ns["available"] is False
        assert c_ns["value"] is None
        assert result.methods[comp["domain"]]["referring_domains_non_spam"] == "not_available"

    # Averages and Gaps for referring_domains_non_spam must be unavailable
    avg_ns = result.schema["averages"]["referring_domains_non_spam"]
    assert avg_ns["available"] is False
    assert avg_ns["value"] is None

    gap_ns = result.schema["gaps"]["referring_domains_non_spam"]
    assert gap_ns["available"] is False
    assert gap_ns["value"] is None

    # Fixture metrics must also be None
    assert result.fixture["metrics"][client]["referring_domains_non_spam"] is None
    assert result.fixture["averages"]["values"]["referring_domains_non_spam"] is None
    assert result.fixture["gaps"]["values"]["referring_domains_non_spam"] is None


def test_falsifier_2_category_shares_normalize_on_sample_basis() -> None:
    """Falsifier 2: 100 classified primary categories on sample basis with full RD=1000.

    Category shares sum to 1.0 rather than ~0.1 against full RD=1000.
    """
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=1000, competitor_rd=1000)

    # 100 classified donors for client: 50 crowd, 30 articles, 20 submits (0 spam)
    donors = (
        [_donor(client, f"c-{i}.com", "crowd") for i in range(50)]
        + [_donor(client, f"a-{i}.com", "articles") for i in range(30)]
        + [_donor(client, f"s-{i}.com", "submits") for i in range(20)]
    )
    result = analyze(raw, {"donors": donors})

    # with_spam shares
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    cats_with = client_with["categories"]
    assert cats_with["crowd"]["share"] == pytest.approx(0.50)
    assert cats_with["articles"]["share"] == pytest.approx(0.30)
    assert cats_with["submits"]["share"] == pytest.approx(0.20)
    assert cats_with["pbn"]["share"] == pytest.approx(0.0)
    assert client_with["spam"]["share"] == pytest.approx(0.0)
    # D3: the seven primary categories partition the complete sample on their own.
    sum_with = sum(cat["share"] for cat in cats_with.values())
    assert sum_with == pytest.approx(1.0)

    # without_spam shares
    client_without = result.schema["type_shares"]["without_spam"]["client"]
    cats_without = client_without["categories"]
    assert cats_without["crowd"]["share"] == pytest.approx(0.50)
    assert cats_without["articles"]["share"] == pytest.approx(0.30)
    assert cats_without["submits"]["share"] == pytest.approx(0.20)
    sum_without = sum(cat["share"] for cat in cats_without.values())
    assert sum_without == pytest.approx(1.0)

    # Fixture shares
    fix_with = result.fixture["type_shares"]["with_spam"]["by_domain"][client]
    fix_without = result.fixture["type_shares"]["without_spam"]["by_domain"][client]
    assert fix_with["crowd"] == pytest.approx(0.50)
    assert fix_with["article"] == pytest.approx(0.30)
    assert fix_with["submit"] == pytest.approx(0.20)
    assert sum(fix_with.values()) == pytest.approx(1.0)
    assert sum(fix_without.values()) == pytest.approx(1.0)


def test_falsifier_3_exact_upstream_population_wins_over_sample() -> None:
    """Falsifier 3: Exact upstream non-spam population plus a conflicting sample.

    The exact upstream fact wins and sample provenance stays separate.
    """
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(
        client,
        competitors,
        client_rd=1000,
        competitor_rd=800,
        client_rd_ns=900,  # Exact upstream population metric
        competitor_rd_ns=700,  # Exact upstream population metric
    )

    # Classified sample of 80 donors (60 non-spam, 20 spam)
    donors = (
        [_donor(client, f"d-{i}.com", "crowd") for i in range(60)]
        + [_donor(client, f"s-{i}.com", "crowd", spam=True) for i in range(20)]
    )
    result = analyze(raw, {"donors": donors})

    # Exact upstream 900 must be preserved and NOT overwritten by 60
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is True
    assert client_ns["value"] == pytest.approx(900.0)
    assert result.methods[client]["referring_domains_non_spam"] == "given_not_computed"
    assert result.given_not_computed[client]["referring_domains_non_spam"] == 900.0

    # Competitors keep exact upstream 700.0
    for comp in result.schema["competitors"]:
        assert comp["metrics"]["referring_domains_non_spam"]["value"] == pytest.approx(700.0)
        assert result.methods[comp["domain"]]["referring_domains_non_spam"] == "given_not_computed"

    # Averages and Gaps use exact population metrics
    assert result.schema["averages"]["referring_domains_non_spam"]["value"] == pytest.approx(700.0)
    assert result.schema["gaps"]["referring_domains_non_spam"]["value"] == pytest.approx(700.0 - 900.0)

    # Sample shares still use the sample denominator of 80 unique donors. D3:
    # every donor keeps its own primary category, so all 80 are crowd, and the
    # 20 spam-marked ones are counted again by the independent spam overlay.
    cats_with = result.schema["type_shares"]["with_spam"]["client"]["categories"]
    spam_cell = result.schema["type_shares"]["with_spam"]["client"]["spam"]
    assert cats_with["crowd"]["count"] == 80
    assert cats_with["crowd"]["share"] == pytest.approx(80 / 80)
    assert sum(cell["share"] for cell in cats_with.values()) == pytest.approx(1.0)
    assert spam_cell["count"] == 20
    assert spam_cell["share"] == pytest.approx(20 / 80)

    cats_without = result.schema["type_shares"]["without_spam"]["client"]["categories"]
    assert cats_without["crowd"]["share"] == pytest.approx(1.0)


def test_sampled_year_ago_nonspam_never_becomes_population_growth() -> None:
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(
        client,
        competitors,
        client_rd_ns=900,
        competitor_rd_ns=700,
    )
    sampled_history = [_donor(client, f"old-{i}.test") for i in range(50)]

    result = analyze(raw, {"donors": [], "donors_year_ago": sampled_history})

    growth = result.schema["client"]["metrics"][
        "referring_domains_non_spam_growth_year"
    ]
    assert growth["available"] is False
    assert growth["value"] is None
    assert result.methods[client]["referring_domains_non_spam_growth_year"] == (
        "not_available"
    )
    assert result.schema["client"]["metrics"]["dynamics_f_non_spam"]["available"] is False


def test_fixture_basis_text_names_the_sample_not_population() -> None:
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors)
    result = analyze(raw, {"donors": [_donor(client, "sample.test")]})

    with_basis = result.fixture["type_shares"]["with_spam"]["basis"]
    without_basis = result.fixture["type_shares"]["without_spam"]["basis"]
    assert "classified donor sample" in with_basis
    assert "classified non-spam donor sample" in without_basis
    assert "type_count / referring_domains" not in with_basis
    assert "type_count / referring_domains_non_spam" not in without_basis


def test_partial_competitor_population_never_becomes_canonical_g() -> None:
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(
        client,
        competitors,
        client_rd_ns=90,
        competitor_rd_ns=80,
    )
    for competitor in raw["competitors"]:
        if competitor["domain"] in {"comp2.test", "comp3.test"}:
            competitor.pop("metrics", None)

    result = analyze(raw, {"donors": []})

    assert result.schema["averages"]["referring_domains_non_spam"]["available"] is False
    assert result.schema["gaps"]["referring_domains_non_spam"]["available"] is False
    with pytest.raises(TariffsInputError, match="non-spam G is unavailable"):
        _require_explicit_g_fallback(
            result.to_schema(),
            PipelineSettings(geo="tier1", vertical="high_competition").tariff_mapping(),
        )


def test_falsifier_4_empty_duplicate_and_all_spam_samples() -> None:
    """Falsifier 4: Empty, duplicate-donor and all-spam samples fail safely without manufacturing zero population."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]

    # 4a: Empty sample
    raw = _minimal_raw(client, competitors, client_rd=500, competitor_rd=400)
    result_empty = analyze(raw, {"donors": []})
    assert result_empty.schema["client"]["metrics"]["referring_domains_non_spam"]["available"] is False
    assert result_empty.fixture["type_shares"]["with_spam"]["by_domain"] == {}
    assert result_empty.fixture["type_shares"]["without_spam"]["by_domain"] == {}

    # 4b: Duplicate donor rows in sample (5 rows for same donor domain)
    dup_donors = [_donor(client, "duplicate-donor.com", "crowd") for _ in range(5)]
    result_dup = analyze(raw, {"donors": dup_donors})
    assert result_dup.schema["client"]["metrics"]["referring_domains_non_spam"]["available"] is False
    cats = result_dup.schema["type_shares"]["with_spam"]["client"]["categories"]
    # Deduplicated count is 1, share is 1.0
    assert cats["crowd"]["count"] == 1
    assert cats["crowd"]["share"] == pytest.approx(1.0)

    # 4c: All-spam sample (50 spam donors, 0 non-spam)
    spam_donors = [_donor(client, f"spam-{i}.com", "crowd", spam=True) for i in range(50)]
    result_spam = analyze(raw, {"donors": spam_donors})
    # Non-spam population is unavailable (never manufactured as 0.0)
    assert result_spam.schema["client"]["metrics"]["referring_domains_non_spam"]["available"] is False
    assert result_spam.schema["client"]["metrics"]["referring_domains_non_spam"]["value"] is None

    # with_spam keeps the spam donors visible under their own primary category
    # and marks all of them through the independent spam overlay.
    spam_with = result_spam.schema["type_shares"]["with_spam"]["client"]
    assert spam_with["spam"]["count"] == 50
    assert spam_with["spam"]["share"] == pytest.approx(1.0)
    assert spam_with["categories"]["crowd"]["count"] == 50
    assert spam_with["categories"]["crowd"]["share"] == pytest.approx(1.0)
    assert sum(c["share"] for c in spam_with["categories"].values()) == pytest.approx(1.0)

    # without_spam has all category shares 0.0 (non-spam denominator is 0)
    spam_without = result_spam.schema["type_shares"]["without_spam"]["client"]
    assert all(c["share"] == 0.0 for c in spam_without["categories"].values())


def test_falsifier_5_fixture_defect_reproduction_and_v38_tariff_gate() -> None:
    """Falsifier 5: Ordinary fixture with referring_domains=180 and 5 donor rows.

    After the fix:
    - Sample shares use the 5-row classified basis.
    - Sampled non-spam count (4) is NOT published as canonical exact population metric.
    - The existing tariff V-38 gate stops downstream output with API_PARTIAL_DATA.
    """
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=180, competitor_rd=180)

    # 5 donor rows: 4 non-spam (2 crowd, 2 articles), 1 spam
    donors = [
        _donor(client, "d1.com", "crowd"),
        _donor(client, "d2.com", "crowd"),
        _donor(client, "d3.com", "articles"),
        _donor(client, "d4.com", "articles"),
        _donor(client, "d5.com", "articles", spam=True),
    ]
    result = analyze(raw, {"donors": donors})

    # 1. Sample shares use 5-row classified basis (with_spam) and 4-row basis (without_spam)
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    assert client_with["categories"]["crowd"]["share"] == pytest.approx(2 / 5)
    # D3: the spam-marked articles donor stays an articles donor in the showcase.
    assert client_with["categories"]["articles"]["count"] == 3
    assert client_with["categories"]["articles"]["share"] == pytest.approx(3 / 5)
    assert sum(c["share"] for c in client_with["categories"].values()) == pytest.approx(1.0)
    assert client_with["spam"]["share"] == pytest.approx(1 / 5)

    client_without = result.schema["type_shares"]["without_spam"]["client"]
    assert client_without["categories"]["crowd"]["share"] == pytest.approx(2 / 4)
    assert client_without["categories"]["articles"]["share"] == pytest.approx(2 / 4)

    # 2. Canonical referring_domains_non_spam is NOT published as exact 4
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is False
    assert client_ns["value"] is None

    # 3. Tariff V-38 gate stops downstream output cleanly
    cfg = PipelineSettings(geo="tier1", vertical="high_competition", g_basis="auto")
    mapping = cfg.tariff_mapping()
    analysis_doc = result.to_schema()

    with pytest.raises(TariffsInputError) as exc_info:
        _require_explicit_g_fallback(analysis_doc, mapping)
    assert exc_info.value.code == DiagnosticCode.API_PARTIAL_DATA.value
    assert "non-spam G is unavailable" in str(exc_info.value)


def test_adversarial_boundary_zero_donors() -> None:
    """Extreme boundary 1: 0 donors provided in classified input."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=500, competitor_rd=500)

    result = analyze(raw, {"donors": []})

    # Non-spam population metric is unavailable for client and competitors
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is False
    assert client_ns["value"] is None
    assert result.methods[client]["referring_domains_non_spam"] == "not_available"

    # Averages, gaps, and forecast link_mass under non_spam basis are unavailable
    assert result.schema["averages"]["referring_domains_non_spam"]["available"] is False
    assert result.schema["gaps"]["referring_domains_non_spam"]["available"] is False

    # Diagnostic for empty classified donors is emitted
    codes = [d["code"] for d in result.schema["diagnostics"]]
    assert DiagnosticCode.NOT_AVAILABLE.value in codes

    # Shares dictionaries are empty / zeroed
    assert result.fixture["type_shares"]["with_spam"]["by_domain"] == {}
    assert result.fixture["type_shares"]["without_spam"]["by_domain"] == {}


def test_adversarial_boundary_single_donor_spam() -> None:
    """Extreme boundary 2: exactly 1 donor which is classified as spam."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=250, competitor_rd=300)

    donors = [_donor(client, "single-spam.com", "crowd", spam=True)]
    result = analyze(raw, {"donors": donors})

    # Canonical referring_domains_non_spam is NOT manufactured as 0.0 (must be unavailable)
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is False
    assert client_ns["value"] is None
    assert result.methods[client]["referring_domains_non_spam"] == "not_available"

    # with_spam: the single donor keeps its crowd category and is also marked spam
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    assert client_with["spam"]["count"] == 1
    assert client_with["spam"]["share"] == pytest.approx(1.0)
    assert client_with["categories"]["crowd"]["count"] == 1
    assert client_with["categories"]["crowd"]["share"] == pytest.approx(1.0)
    assert all(
        c["count"] == 0 and c["share"] == 0.0
        for key, c in client_with["categories"].items()
        if key != "crowd"
    )

    # without_spam: non-spam denominator is 0 -> all shares are 0.0 safely
    client_without = result.schema["type_shares"]["without_spam"]["client"]
    assert all(c["count"] == 0 and c["share"] == 0.0 for c in client_without["categories"].values())

    # Fixture shares
    fix_with = result.fixture["type_shares"]["with_spam"]["by_domain"][client]
    fix_without = result.fixture["type_shares"]["without_spam"]["by_domain"][client]
    assert fix_with["spam"] == pytest.approx(1.0)
    assert fix_with["crowd"] == pytest.approx(1.0)
    assert all(v == 0.0 for k, v in fix_with.items() if k not in {"spam", "crowd"})
    assert all(v == 0.0 for v in fix_without.values())


def test_adversarial_boundary_single_donor_non_spam() -> None:
    """Extreme boundary 3: exactly 1 donor which is classified as non-spam."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=250, competitor_rd=300)

    donors = [_donor(client, "single-articles.com", "articles", spam=False)]
    result = analyze(raw, {"donors": donors})

    # Canonical referring_domains_non_spam is NOT manufactured as 1.0 (must be unavailable)
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is False
    assert client_ns["value"] is None
    assert result.methods[client]["referring_domains_non_spam"] == "not_available"

    # with_spam: articles share is 1.0, spam share is 0.0
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    assert client_with["spam"]["count"] == 0
    assert client_with["spam"]["share"] == pytest.approx(0.0)
    assert client_with["categories"]["articles"]["count"] == 1
    assert client_with["categories"]["articles"]["share"] == pytest.approx(1.0)
    assert sum(c["share"] for c in client_with["categories"].values()) == pytest.approx(1.0)

    # without_spam: articles share is 1.0
    client_without = result.schema["type_shares"]["without_spam"]["client"]
    assert client_without["categories"]["articles"]["count"] == 1
    assert client_without["categories"]["articles"]["share"] == pytest.approx(1.0)
    assert sum(c["share"] for c in client_without["categories"].values()) == pytest.approx(1.0)


def test_adversarial_boundary_1000_donors_on_rd_1_and_sample_larger_than_rd() -> None:
    """Extreme boundary 4 & 5: sample size (1000) >> canonical RD (1).

    Verifies:
    - Sample category shares normalize against the 1000-donor sample basis, not RD=1.
    - Sample counts never overwrite canonical RD=1 or invent referring_domains_non_spam.
    - Referring domains averages, gaps, and forecast link_mass_ratio strictly use canonical RD=1.
    """
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    # Client has canonical RD=1, competitors have canonical RD=10
    raw = _minimal_raw(client, competitors, client_rd=1, competitor_rd=10)

    # 1000 distinct donors for client: 600 crowd, 300 articles, 100 spam
    client_donors = (
        [_donor(client, f"d-crowd-{i}.com", "crowd") for i in range(600)]
        + [_donor(client, f"d-art-{i}.com", "articles") for i in range(300)]
        + [_donor(client, f"d-spam-{i}.com", "crowd", spam=True) for i in range(100)]
    )
    # 2000 distinct donors for each competitor
    comp_donors = []
    for comp in competitors:
        comp_donors.extend([_donor(comp, f"d-{comp}-{i}.com", "submits") for i in range(2000)])

    result = analyze(raw, {"donors": client_donors + comp_donors})

    # 1. Canonical RD is strictly preserved as 1.0 (client) and 10.0 (competitors)
    assert result.schema["client"]["metrics"]["referring_domains"]["value"] == pytest.approx(1.0)
    assert result.schema["averages"]["referring_domains"]["value"] == pytest.approx(10.0)
    assert result.schema["gaps"]["referring_domains"]["value"] == pytest.approx(9.0)  # 10.0 - 1.0

    # 2. Canonical referring_domains_non_spam remains UNAVAILABLE (not 900, not min(900, 1), etc.)
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is False
    assert client_ns["value"] is None
    assert result.methods[client]["referring_domains_non_spam"] == "not_available"
    assert result.schema["averages"]["referring_domains_non_spam"]["available"] is False
    assert result.schema["gaps"]["referring_domains_non_spam"]["available"] is False

    # 3. Forecast link_mass_ratio under referring_domains basis uses canonical RD (1.0 / 10.0 = 0.1)
    lm_rd = result.schema["forecast_inputs"]["link_mass_ratio"]
    assert lm_rd["available"] is True
    assert lm_rd["value"] == pytest.approx(0.1)

    # 4. Sample shares normalize against sample basis (1000 with_spam, 900 without_spam)
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    # D3: the 100 spam-marked crowd donors stay crowd donors in the showcase.
    assert client_with["categories"]["crowd"]["count"] == 700
    assert client_with["categories"]["crowd"]["share"] == pytest.approx(0.70)
    assert client_with["categories"]["articles"]["count"] == 300
    assert client_with["categories"]["articles"]["share"] == pytest.approx(0.30)
    assert sum(c["share"] for c in client_with["categories"].values()) == pytest.approx(1.0)
    assert client_with["spam"]["count"] == 100
    assert client_with["spam"]["share"] == pytest.approx(0.10)

    client_without = result.schema["type_shares"]["without_spam"]["client"]
    assert client_without["categories"]["crowd"]["count"] == 600
    assert client_without["categories"]["crowd"]["share"] == pytest.approx(600 / 900)
    assert client_without["categories"]["articles"]["count"] == 300
    assert client_without["categories"]["articles"]["share"] == pytest.approx(300 / 900)
    sum_without = sum(c["share"] for c in client_without["categories"].values())
    assert sum_without == pytest.approx(1.0)


def test_adversarial_boundary_unknown_and_malformed_primary_categories() -> None:
    """Extreme boundary 6: sample donors with unknown, empty, or unexpected primary categories."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=100, competitor_rd=100)

    # 100 donors: 20 crowd, 30 with unknown categories, 50 spam
    donors = (
        [_donor(client, f"c-{i}.com", "crowd") for i in range(20)]
        + [_donor(client, f"u1-{i}.com", "unrecognized_category_xyz") for i in range(10)]
        + [_donor(client, f"u2-{i}.com", "") for i in range(10)]
        + [_donor(client, f"u3-{i}.com", None) for i in range(10)]  # type: ignore[arg-type]
        + [_donor(client, f"s-{i}.com", "crowd", spam=True) for i in range(50)]
    )

    result = analyze(raw, {"donors": donors})

    # Unknown categories must safely land in 'other'
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    # D3: the 50 spam-marked crowd donors keep the crowd category as well.
    assert client_with["categories"]["crowd"]["count"] == 70
    assert client_with["categories"]["other"]["count"] == 30
    assert client_with["spam"]["count"] == 50

    # Total non-spam count is 50, other count is 30 -> other share in non-spam is 30/50 = 0.60 > 0.35 threshold
    assert any(
        d["code"] == DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value
        for d in result.schema["diagnostics"]
    )

    # Normalization holds
    assert client_with["categories"]["other"]["share"] == pytest.approx(30 / 100)
    assert client_with["categories"]["crowd"]["share"] == pytest.approx(70 / 100)
    assert sum(c["share"] for c in client_with["categories"].values()) == pytest.approx(1.0)
    client_without = result.schema["type_shares"]["without_spam"]["client"]
    assert client_without["categories"]["other"]["share"] == pytest.approx(30 / 50)
    assert sum(c["share"] for c in client_without["categories"].values()) == pytest.approx(1.0)


@pytest.mark.parametrize("scale", [1, 2, 5, 10, 50, 100])
def test_adversarial_metamorphic_sample_scaling_invariance(scale: int) -> None:
    """Metamorphic invariant: scaling sample size preserving category distribution preserves category shares exactly."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=1000, competitor_rd=800)

    # Base distribution (proportions: crowd=40, articles=30, submits=20, spam=10)
    base_crowd = 4
    base_articles = 3
    base_submits = 2
    base_spam = 1

    donors = (
        [_donor(client, f"c-{i}.com", "crowd") for i in range(base_crowd * scale)]
        + [_donor(client, f"a-{i}.com", "articles") for i in range(base_articles * scale)]
        + [_donor(client, f"s-{i}.com", "submits") for i in range(base_submits * scale)]
        + [_donor(client, f"sp-{i}.com", "crowd", spam=True) for i in range(base_spam * scale)]
    )

    result = analyze(raw, {"donors": donors})

    # with_spam shares must be exactly 0.50, 0.30, 0.20 regardless of scale: the
    # spam-marked crowd donors stay crowd, and the spam overlay stays 0.10.
    client_with = result.schema["type_shares"]["with_spam"]["client"]
    assert client_with["categories"]["crowd"]["share"] == pytest.approx(0.50)
    assert client_with["categories"]["articles"]["share"] == pytest.approx(0.30)
    assert client_with["categories"]["submits"]["share"] == pytest.approx(0.20)
    assert sum(c["share"] for c in client_with["categories"].values()) == pytest.approx(1.0)
    assert client_with["spam"]["share"] == pytest.approx(0.10)

    # without_spam shares must be exactly 4/9, 3/9, 2/9 regardless of scale
    client_without = result.schema["type_shares"]["without_spam"]["client"]
    assert client_without["categories"]["crowd"]["share"] == pytest.approx(4 / 9)
    assert client_without["categories"]["articles"]["share"] == pytest.approx(3 / 9)
    assert client_without["categories"]["submits"]["share"] == pytest.approx(2 / 9)

    # Metamorphic invariant on population metrics: RD, averages, gaps remain completely unaffected
    assert result.schema["client"]["metrics"]["referring_domains"]["value"] == pytest.approx(1000.0)
    assert result.schema["averages"]["referring_domains"]["value"] == pytest.approx(800.0)
    assert result.schema["gaps"]["referring_domains"]["value"] == pytest.approx(-200.0)
    assert result.schema["client"]["metrics"]["referring_domains_non_spam"]["available"] is False
    assert result.schema["averages"]["referring_domains_non_spam"]["available"] is False


@pytest.mark.parametrize("sample_size", [0, 1, 5, 23, 100, 500, 1000])
def test_adversarial_sample_counts_never_leak_into_canonical_or_forecast(sample_size: int) -> None:
    """Non-leakage invariant: no sample count ever leaks into canonical referring_domains_non_spam, averages, gaps, or forecast."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(client, competitors, client_rd=250, competitor_rd=500)

    donors = [_donor(client, f"d-{i}.com", "crowd") for i in range(sample_size)]
    for comp in competitors:
        donors.extend([_donor(comp, f"cd-{comp}-{i}.com", "articles") for i in range(sample_size)])

    # Analyze with default basis (referring_domains)
    result_rd = analyze(raw, {"donors": donors}, link_mass_basis="referring_domains")

    # Referring domains non-spam population MUST be unavailable
    assert result_rd.schema["client"]["metrics"]["referring_domains_non_spam"]["available"] is False
    assert result_rd.schema["client"]["metrics"]["referring_domains_non_spam"]["value"] is None
    for comp in result_rd.schema["competitors"]:
        assert comp["metrics"]["referring_domains_non_spam"]["available"] is False
        assert comp["metrics"]["referring_domains_non_spam"]["value"] is None

    assert result_rd.schema["averages"]["referring_domains_non_spam"]["available"] is False
    assert result_rd.schema["gaps"]["referring_domains_non_spam"]["available"] is False

    # Canonical referring domains averages, gaps, and forecast link_mass_ratio strictly reflect raw population
    assert result_rd.schema["averages"]["referring_domains"]["value"] == pytest.approx(500.0)
    assert result_rd.schema["gaps"]["referring_domains"]["value"] == pytest.approx(250.0)
    assert result_rd.schema["forecast_inputs"]["link_mass_ratio"]["value"] == pytest.approx(250.0 / 500.0)

    # Analyze with referring_domains_non_spam basis -> link_mass_ratio MUST be unavailable
    result_ns = analyze(raw, {"donors": donors}, link_mass_basis="referring_domains_non_spam")
    assert result_ns.schema["forecast_inputs"]["link_mass_ratio"]["available"] is False
    assert result_ns.schema["forecast_inputs"]["link_mass_ratio"]["value"] is None


@pytest.mark.parametrize(
    "sample_generator",
    [
        lambda client, comps: [],  # 0 donors
        lambda client, comps: [_donor(client, f"sp-{i}.com", "crowd", spam=True) for i in range(50)],  # all spam
        lambda client, comps: [_donor(client, f"cr-{i}.com", "crowd", spam=False) for i in range(200)],  # all non-spam
        lambda client, comps: (
            [_donor(client, f"d-{i}.com", "articles") for i in range(10)]
            + [_donor(client, f"s-{i}.com", "pbn", spam=True) for i in range(90)]
        ),  # heavy spam
        lambda client, comps: [_donor(client, f"d-{i}.com", "outreach") for i in range(1500)],  # sample > RD
    ],
)
def test_adversarial_exact_upstream_preserved_under_diverse_sample_combinations(sample_generator: Any) -> None:
    """Exact upstream preservation invariant: exact referring_domains_non_spam is immutable under all sample combinations."""
    client = "client.test"
    competitors = ["comp1.test", "comp2.test", "comp3.test"]
    raw = _minimal_raw(
        client,
        competitors,
        client_rd=1000,
        competitor_rd=800,
        client_rd_ns=900,
        competitor_rd_ns=700,
    )

    donors = sample_generator(client, competitors)
    result = analyze(raw, {"donors": donors}, link_mass_basis="referring_domains_non_spam")

    # Client exact non-spam population is strictly preserved
    client_ns = result.schema["client"]["metrics"]["referring_domains_non_spam"]
    assert client_ns["available"] is True
    assert client_ns["value"] == pytest.approx(900.0)
    assert result.methods[client]["referring_domains_non_spam"] == "given_not_computed"
    assert result.given_not_computed[client]["referring_domains_non_spam"] == 900.0

    # Competitors exact non-spam population is strictly preserved
    for comp in result.schema["competitors"]:
        c_ns = comp["metrics"]["referring_domains_non_spam"]
        assert c_ns["available"] is True
        assert c_ns["value"] == pytest.approx(700.0)
        assert result.methods[comp["domain"]]["referring_domains_non_spam"] == "given_not_computed"

    # Averages and Gaps strictly computed from exact upstream facts
    assert result.schema["averages"]["referring_domains_non_spam"]["value"] == pytest.approx(700.0)
    assert result.schema["gaps"]["referring_domains_non_spam"]["value"] == pytest.approx(700.0 - 900.0)

    # Forecast link_mass_ratio under referring_domains_non_spam basis is 900.0 / 700.0
    lm = result.schema["forecast_inputs"]["link_mass_ratio"]
    assert lm["available"] is True
    assert lm["value"] == pytest.approx(900.0 / 700.0)
