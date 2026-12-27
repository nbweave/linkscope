# -*- coding: utf-8 -*-
"""Hidden-contract regressions for the analysis engine extraction.

Formulas stay in test_analysis/boundaries/properties. These cases pin
extraction magnets that those files leave loose: diagnostic cluster order,
asymmetric given keys, insertion order, falsy type_counts, www hosts,
half-open DR edges, and zero-mean precedence.
"""

from __future__ import annotations

from typing import Any

import pytest

from linkscope.modules.analysis import (
    AVERAGED_SCHEMA,
    SCHEMA_CATEGORIES,
    THIRTEEN_FIXTURE,
    THIRTEEN_SCHEMA,
    ZeroCompetitorMeanError,
    analyze,
)
from linkscope.pipeline.status import DiagnosticCode

FIXED_AT = "2024-01-15T12:00:00+00:00"
FIXED_RUN = "analysis-oracle"


def _metrics(**values: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "backlinks": 100,
        "referring_domains": 50,
        "url_rating": 10,
        "domain_rating": 20,
        "url_traffic": 1000,
        "keywords": 30,
        "dofollow_share": 0.6,
        "nofollow_share": 0.4,
        "links_growth": 10,
        "referring_domains_growth": 5,
        "referring_domains_growth_non_spam": 3,
        "domain_age_years": 4.0,
        "indexed_pages": 80,
    }
    base.update(values)
    return base


def _raw(n: int = 3, **client_extra: Any) -> dict[str, Any]:
    client = {"domain": "c.test", **_metrics(**client_extra)}
    competitors = [
        {"domain": f"{chr(ord('a') + i)}.com", **_metrics(url_traffic=1000 + i)}
        for i in range(n)
    ]
    domains = {client["domain"]: {**client, "role": "client"}}
    names: list[str] = []
    for row in competitors:
        names.append(row["domain"])
        domains[row["domain"]] = {**row, "role": "competitor"}
    return {"client": {"domain": client["domain"]}, "competitors": names, "domains": domains}


def _run(raw: dict[str, Any], classified: dict[str, Any] | None = None, **kwargs: Any):
    kwargs.setdefault("produced_at", FIXED_AT)
    kwargs.setdefault("run_id", FIXED_RUN)
    return analyze(raw, classified, **kwargs)


def test_diagnostic_cluster_order_and_given_key_literals() -> None:
    raw = _raw(n=7, referring_domains=1001)
    raw["domains"]["a.com"]["backlinks"] = 100000
    raw["domains"]["a.com"]["url_traffic"] = 500000
    for row in raw["domains"].values():
        row.pop("domain_age_years", None)
        row.pop("indexed_pages", None)
    classified = {
        "type_counts": {
            "c.test": {"other": 5, "crowd": 1},
            **{f"{chr(ord('a') + i)}.com": {"crowd": 10} for i in range(7)},
        }
    }
    result = _run(raw, classified)
    codes = [item["code"] for item in result.diagnostics]
    assert codes[:2] == [
        DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value,
        DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value,
    ]
    assert "N=7" in result.diagnostics[0]["detail"]
    assert "client referring_domains=1001" in result.diagnostics[1]["detail"]
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in codes
    assert codes.index(DiagnosticCode.ANOMALOUS_COMPETITOR.value) < codes.index(
        DiagnosticCode.MISSING_DOMAIN_AGE.value
    )
    assert codes.index(DiagnosticCode.MISSING_DOMAIN_AGE.value) < codes.index(
        DiagnosticCode.MISSING_INDEXED_PAGES.value
    )
    given = _run(_raw(), {}).given_not_computed["c.test"]
    assert set(given) == {
        "links_growth",
        "referring_domains_growth",
        "referring_domains_growth_non_spam",
        "dinamika_f_non_spam",
    }
    assert "dynamics_f_non_spam" not in given
    assert "links_growth_year" not in given


def test_schema_fixture_insertion_order_and_omitted_host() -> None:
    result = _run(_raw(), {"type_counts": {"c.test": {"crowd": 1}, "a.com": {"crowd": 1}, "b.com": {"crowd": 1}, "c.com": {"crowd": 1}}})
    assert list(result.schema) == [
        "schema_version", "run_id", "produced_at", "diagnostics", "competitor_count",
        "client", "competitors", "averages", "gaps", "type_shares", "dr_distribution",
        "forecast_inputs",
    ]
    assert list(result.fixture) == [
        "contract", "tz_section", "client", "indicator_order_tz_5_2", "competitors",
        "competitor_count", "metrics", "averages", "gaps", "type_counts", "type_shares",
        "type_count_averages", "donor_dr_distribution", "forecast_inputs", "methods",
        "given_not_computed",
    ]
    assert list(result.schema["client"]["metrics"]) == list(THIRTEEN_SCHEMA)
    assert list(result.schema["averages"]) == list(AVERAGED_SCHEMA)
    assert list(result.fixture["indicator_order_tz_5_2"]) == list(THIRTEEN_FIXTURE)
    assert list(result.schema["type_shares"]["without_spam"]["client"]["categories"]) == list(SCHEMA_CATEGORIES)
    assert "input_host" not in result.schema["client"]


def test_www_host_snapshots_beat_given_and_type_count_precedence() -> None:
    host_raw = _raw()
    host_raw["client"] = {"domain": "www.Client.Example"}
    host_raw["domains"]["www.client.example"] = host_raw["domains"].pop("c.test")
    host_raw["competitors"] = ["z.com", "www.a.com", "m.com"]
    host_raw["domains"]["z.com"] = {**_metrics(), "role": "competitor"}
    host_raw["domains"]["www.a.com"] = {**_metrics(), "role": "competitor"}
    host_raw["domains"]["m.com"] = {**_metrics(), "role": "competitor"}
    host = _run(host_raw, {})
    assert host.schema["client"]["domain"] == "www.client.example"
    assert "input_host" not in host.schema["client"]
    assert [row["domain"] for row in host.schema["competitors"]] == ["z.com", "www.a.com", "m.com"]

    snap = _raw()
    snap["domains"]["c.test"]["backlinks"] = 120
    snap["domains"]["c.test"]["backlinks_year_ago"] = 100
    snap["domains"]["c.test"]["links_growth"] = 999
    grown = _run(snap, {})
    assert grown.schema["client"]["metrics"]["links_growth_year"]["value"] == pytest.approx(20.0)
    assert grown.methods["c.test"]["links_growth_year"] == "computed"
    assert "links_growth" not in grown.given_not_computed["c.test"]

    classified = {"type_counts": {"c.test": {"crowd": 4}, "a.com": {"crowd": 4}, "b.com": {"crowd": 4}, "c.com": {"crowd": 4}}}
    empty_kw = _run(_raw(), classified, type_counts={})
    assert empty_kw.schema["type_shares"]["without_spam"]["client"]["categories"]["crowd"]["count"] == 4
    donors = {
        "donors": [{"subject_domain": "c.test", "donor_domain": "only.test", "primary_category": "pbn", "placement": "inner", "is_spam": False}],
        "type_counts": {"c.test": {"crowd": 99}},
    }
    donor_win = _run(_raw(), donors)
    assert donor_win.fixture["type_counts"]["c.test"]["pbn"] == 1
    assert donor_win.fixture["type_counts"]["c.test"]["crowd"] == 0
    homepage = _run(_raw(), {}, type_counts={"c.test": {"homepage": 2, "crowd": 2}, "a.com": {"crowd": 1}, "b.com": {"crowd": 1}, "c.com": {"crowd": 1}})
    assert homepage.fixture["type_counts"]["c.test"]["homepage"] == 2
    assert homepage.schema["type_shares"]["without_spam"]["client"]["categories"]["other"]["count"] == 2


def test_zero_mean_precedence_dr_edges_and_unknown_mode_cause() -> None:
    both = _raw()
    for name in both["competitors"]:
        both["domains"][name]["url_traffic"] = 0
        both["domains"][name]["referring_domains"] = 0
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        _run(both, {})
    assert exc.value.metric == "url_traffic"
    assert exc.value.__cause__ is None

    dr_raw = _raw()
    dr_raw["domains"]["c.test"]["donors"] = [
        {"domain_rating_source": 10},
        {"domain_rating_source": 90},
        {"domain_rating_source": 100},
    ]
    counts = [bucket["count"] for bucket in _run(dr_raw, {}).schema["dr_distribution"]["client"]["buckets"]]
    assert counts[0] == 0 and counts[1] == 1 and counts[8] == 0 and counts[9] == 2

    one = _raw()
    one["domains"]["a.com"]["url_traffic"] = 1_000_000
    flagged = _run(one, {})
    assert flagged.schema["competitors"][0]["anomalous"] is False

    with pytest.raises(ValueError) as mode:
        _run(_raw(), {}, negative_growth="drop_all")
    assert str(mode.value) == "unknown negative_growth mode: drop_all"
    assert isinstance(mode.value.__cause__, ValueError)
    with pytest.raises(ValueError) as basis:
        _run(_raw(), {}, link_mass_basis="backlinks")
    assert str(basis.value) == "unknown link_mass_basis: backlinks"
    assert basis.value.__cause__ is None
