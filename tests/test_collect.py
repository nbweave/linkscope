# -*- coding: utf-8 -*-
"""Module 1 collection: FixtureSource, FakeTransport, manual_example/raw.json."""

from __future__ import annotations

import json
import inspect
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Barrier, Event, Lock, enumerate as thread_enumerate
from typing import Any, Mapping

import pytest

import linkscope.modules.collect as collect_facade
from linkscope.budget.gate import evaluate_collect_preflight
from linkscope.budget.units import RowLimits, estimate_collect_upper_units
from linkscope.modules.collect import (
    MAX_COMPETITORS,
    MIN_COMPETITORS,
    CollectResult,
    CollectSourceError,
    collect,
    is_empty_or_invalid_url,
    resolve_source,
    split_host,
)
from linkscope.modules.rdap import FakeTransport as RdapTransport
from linkscope.modules.structure import FakeTransport as StructureTransport
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.base import (
    CLASSIFICATION_FIELDS,
    ClassificationBacklink,
    as_date,
    normalize_host,
    parse_limits_and_usage,
    resolve_homepage_ur,
)
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    block_sockets,
    load_fixture,
)

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "design" / "schemas" / "raw.schema.json"
MANUAL_RAW = Path(__file__).resolve().parent / "fixtures" / "manual_example" / "raw.json"

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
AHREFS_DAY = date(2026, 8, 17)


@pytest.fixture(autouse=True)
def _no_network() -> None:
    with block_sockets():
        yield


def _form(**overrides: object) -> dict:
    base: dict = {
        "run_id": "test-collect-1",
        "geography": {
            "country_code": "US",
            "region": None,
            "language_code": "en",
            "price_geo": "tier1",
        },
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
        "client_budget": {"amount": 2000, "currency": "USD", "period": "month"},
    }
    base.update(overrides)
    return base


def _fixture(case: str = "healthy") -> FixtureSource:
    return FixtureSource(case, today=AHREFS_DAY)


def _ahrefs(case: str = "healthy") -> tuple[AhrefsSource, FakeTransport]:
    transport = FakeTransport.for_case(case)
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
    )
    return source, transport


class _ConcurrentAhrefsTransport:
    """Thread-safe fixture wrapper with a barrier on each subject's first call."""

    supports_concurrent_requests = True

    def __init__(
        self,
        base: FakeTransport,
        subjects: int,
        *,
        fatal_targets: set[str] | None = None,
        wave_started: Event | None = None,
        await_aux_start: Event | None = None,
    ) -> None:
        self.base = base
        self._first_wave = Barrier(subjects)
        self._base_lock = Lock()
        self._state_lock = Lock()
        self._wave_subjects: set[str] = set()
        self._fatal_targets = fatal_targets or set()
        self._wave_started = wave_started
        self._await_aux_start = await_aux_start
        self._fatal_response_seen = Event()
        self.starts_after_fatal_response: list[tuple[str, str]] = []
        self.active = 0
        self.max_active = 0

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        target = str((params or {}).get("target") or "")
        with self._state_lock:
            if self._fatal_response_seen.is_set():
                self.starts_after_fatal_response.append((path, target))
            first_parallel_call = target not in self._wave_subjects and ((
                target == CLIENT and path.endswith("/backlinks-stats")
            ) or (
                target != CLIENT and path.endswith("/domain-rating")
            ))
            if first_parallel_call:
                self._wave_subjects.add(target)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if first_parallel_call:
                if self._wave_started is not None:
                    self._wave_started.set()
                if self._await_aux_start is not None and not self._await_aux_start.wait(3):
                    raise AssertionError("auxiliary work did not overlap Ahrefs wave")
                self._first_wave.wait(timeout=3)
            with self._base_lock:
                response = self.base.request(
                    method,
                    path,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                )
            if (
                target in self._fatal_targets
                and path.endswith("/domain-rating")
                and int(getattr(response, "status_code", 0)) >= 400
            ):
                self._fatal_response_seen.set()
            return response
        finally:
            with self._state_lock:
                self.active -= 1


class _AuxOverlapProbe:
    """Event-only proof that each labelled auxiliary worker entered a fetch."""

    def __init__(self, labels: set[str]) -> None:
        self._labels = set(labels)
        self._seen: set[str] = set()
        self._lock = Lock()
        self.ready = Event()

    def mark(self, label: str) -> None:
        with self._lock:
            self._seen.add(label)
            if self._labels <= self._seen:
                self.ready.set()


class _OverlapAuxTransport(RdapTransport):
    """Thread-safe offline fetch transport that records overlap without sleeps."""

    supports_concurrent_fetches = True

    def __init__(
        self,
        pages: Mapping[str, Any],
        *,
        label: str,
        probe: _AuxOverlapProbe,
        ahrefs_wave_started: Event,
    ) -> None:
        super().__init__(pages)
        self._label = label
        self._probe = probe
        self._ahrefs_wave_started = ahrefs_wave_started
        self._marked = False
        self._mark_lock = Lock()

    def fetch(self, url: str):  # type: ignore[override]
        with self._mark_lock:
            if not self._marked:
                self._marked = True
                self._probe.mark(self._label)
        if not self._ahrefs_wave_started.wait(3):
            raise AssertionError("Ahrefs wave did not start while auxiliary worker ran")
        return super().fetch(url)


class _SerialOnlyAuxTransport(RdapTransport):
    """Fails if an unadvertised auxiliary transport overlaps Ahrefs work."""

    def __init__(self, pages: Mapping[str, Any], ahrefs: _ConcurrentAhrefsTransport) -> None:
        super().__init__(pages)
        self._ahrefs = ahrefs

    def fetch(self, url: str):  # type: ignore[override]
        assert self._ahrefs.active == 0
        return super().fetch(url)


class _SharedAuxTransport(RdapTransport):
    """Records active fetches for the one-worker shared-transport contract."""

    supports_concurrent_fetches = True

    def __init__(self, pages: Mapping[str, Any]) -> None:
        super().__init__(pages)
        self._lock = Lock()
        self.active = 0
        self.max_active = 0

    def fetch(self, url: str):  # type: ignore[override]
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            return super().fetch(url)
        finally:
            with self._lock:
                self.active -= 1


class _AbortAwareRdapTransport(RdapTransport):
    """Keeps bootstrap in flight until a sibling Ahrefs fatal response arrives."""

    supports_concurrent_fetches = True

    def __init__(
        self,
        pages: Mapping[str, Any],
        *,
        aux_started: Event,
        fatal_response_seen: Event,
        bootstrap_url: str,
    ) -> None:
        super().__init__(pages)
        self._aux_started = aux_started
        self._fatal_response_seen = fatal_response_seen
        self._bootstrap_url = bootstrap_url
        self.starts_after_fatal_response: list[str] = []

    def fetch(self, url: str):  # type: ignore[override]
        if self._fatal_response_seen.is_set():
            self.starts_after_fatal_response.append(url)
        if url == self._bootstrap_url:
            self._aux_started.set()
            if not self._fatal_response_seen.wait(3):
                raise AssertionError("Ahrefs fatal response did not arrive")
        return super().fetch(url)


def _rdap_pages(*hosts: str) -> tuple[str, str, dict[str, Any]]:
    """Build one deterministic offline IANA/registry fixture set."""
    bootstrap = "https://data.iana.org/rdap/dns.json"
    registry = "https://rdap.registry.example/v1"
    pages: dict[str, Any] = {
        bootstrap: {"services": [[["example"], [registry]]]},
    }
    for index, host in enumerate(hosts):
        pages[f"{registry}/domain/{host}"] = {
            "events": [
                {
                    "eventAction": "registration",
                    "eventDate": f"201{index}-01-01",
                }
            ]
        }
    return bootstrap, registry, pages


def _run(
    *,
    domain: str = CLIENT,
    competitors: list[str] | tuple[str, ...] | None = RIVALS3,
    case: str = "healthy",
    source: object | None = None,
    out_path: Path | None = None,
    **kwargs: object,
) -> CollectResult:
    if source is None:
        source = _fixture(case)
    settings = kwargs.pop("settings", None)
    if settings is None:
        settings = _form()
    if not isinstance(source, FixtureSource) or bool(getattr(source, "is_live", False)):
        settings = dict(settings)
        settings.setdefault("backlink_sample_limit", 100)
        settings.setdefault("top_pages_limit", 25)
        settings.setdefault("organic_keywords_limit", 25)
    return collect(
        domain,
        list(competitors) if competitors is not None else None,
        settings,
        source=source,
        out_path=out_path,
        ahrefs_date=AHREFS_DAY,
        **kwargs,
    )


def _codes(result: CollectResult) -> set[str]:
    return {item["code"] for item in result.diagnostics}


def _validate(document: dict) -> None:
    from jsonschema import Draft202012Validator, FormatChecker

    Draft202012Validator(_load_schema(), format_checker=FormatChecker()).validate(
        document
    )


def _load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class RaisingSource(FixtureSource):
    """FixtureSource whose every metrics call fails."""

    def __init__(self, exc: Exception) -> None:
        super().__init__("healthy", today=AHREFS_DAY)
        self._exc = exc

    def domain_rating(self, target: str, *, on=None):  # type: ignore[override]
        raise self._exc

    def backlink_stats(self, target: str, *, today=None, year_ago=None):  # type: ignore[override]
        raise self._exc

    def organic_metrics(self, target: str, *, on=None):  # type: ignore[override]
        raise self._exc

    def homepage_url_rating(self, target: str, *, on=None):  # type: ignore[override]
        raise self._exc

    def top_pages(self, target: str, *, on=None, limit=None):  # type: ignore[override]
        raise self._exc

    def classification_backlinks(self, target: str, *, fields=None, limit=None):  # type: ignore[override]
        raise self._exc

    def dofollow_sample(self, target: str, *, limit=None):  # type: ignore[override]
        raise self._exc

    def organic_keywords(self, target: str, *, country: str, on=None, limit=None):  # type: ignore[override]
        raise self._exc

    def anchors(self, target: str, *, on=None, limit=None):  # type: ignore[override]
        raise self._exc


class EmptyHomepageSource(FixtureSource):
    """top-pages without the homepage must fall back to url-rating-history."""

    def homepage_url_rating(self, target: str, *, on=None):  # type: ignore[override]
        host = normalize_host(target)
        day = as_date(on, AHREFS_DAY)
        history = load_fixture(self.case, "url-rating-history").get("url_ratings", [])
        return resolve_homepage_ur(
            [{"url": f"https://{host}/blog", "ur": 9}],
            history,
            host,
            day,
            history_fetched=True,
        )


class WwwHomepageSource(FixtureSource):
    def homepage_url_rating(self, target: str, *, on=None):  # type: ignore[override]
        host = normalize_host(target)
        day = as_date(on, AHREFS_DAY)
        return resolve_homepage_ur(
            [{"url": "https://www.client.example/", "ur": 17.0}],
            None,
            host,
            day,
            history_fetched=False,
        )


def test_split_host_keeps_input_and_strips_scheme() -> None:
    host, original = split_host("https://www.client-gaming.example/en")
    assert host == "client-gaming.example"
    assert original == "https://www.client-gaming.example/en"


def test_collect_facade_preserves_the_compatible_public_surface() -> None:
    # Keep the union of the preflight name used by d70472d and the
    # source-aware name used by the preceding executable collector. Removing
    # either would turn an existing direct import into a breaking change.
    expected = {
        "AGE_SOURCES", "AHREFS_LINK_TYPES", "ANCHORS_LIMIT", "AnchorRow", "Any",
        "BACKLINK_SAMPLE_LIMIT", "CLASSIFICATION_FIELDS", "CURRENCIES",
        "ClassificationBacklink", "CollectError", "CollectIncompleteError",
        "CollectResult", "CollectSourceError", "DiagnosticCode", "DofollowSample",
        "FAILURE_CREDENTIALS", "FAILURE_EMPTY_URL", "FAILURE_INCOMPLETE",
        "FAILURE_PREFLIGHT", "FAILURE_RATE_LIMIT", "FixtureSource",
        "HomepageUrlRating", "INDEX_SOURCES", "MAX_COMPETITORS",
        "MIN_COMPETITORS", "Mapping", "MetricSource", "ORGANIC_COMPETITORS_LIMIT",
        "ORGANIC_KEYWORDS_LIMIT", "OrganicCompetitor", "OrganicKeyword", "Path",
        "PreflightRefused", "ResultStatus", "SCHEMA_VERSION", "SELECTION_MODES",
        "SOLD_LINK_TYPES", "STRUCTURE_SOURCES", "Sequence", "SourceHttpError",
        "SourceTimeout", "TOP_PAGES_LIMIT", "TopPage", "VERTICALS", "annotations",
        "build_dofollow_sample", "collect", "dataclass", "date", "datetime",
        "discover_structure", "evaluate_collect_preflight", "evaluate_preflight", "field",
        "is_empty_or_invalid_url", "json", "lookup_domain_age", "math",
        "normalize_host", "resolve_source", "split_host", "timedelta", "timezone",
        "urlsplit", "uuid",
    }

    assert "__all__" not in vars(collect_facade)
    assert {name for name in vars(collect_facade) if not name.startswith("_")} == expected
    assert collect_facade.CollectResult.__module__ == "linkscope.collect.models"
    assert collect_facade.resolve_source.__module__ == "linkscope.collect.inputs"
    assert str(inspect.signature(collect_facade.collect)) == (
        "(domain: 'str', competitors: 'Sequence[str] | None' = None, "
        "settings: 'Mapping[str, Any] | None' = None, *, source: 'Any' = None, "
        "out_path: 'str | Path | None' = None, run_id: 'str | None' = None, "
        "ahrefs_date: 'date | str | None' = None, "
        "domain_ages: 'Mapping[str, Any] | None' = None, "
        "indexed_pages: 'Mapping[str, Any] | None' = None, "
        "site_structure: 'Any' = None, n_select: 'int | None' = None, "
        "now: 'datetime | None' = None) -> 'CollectResult'"
    )


def test_facade_sample_limit_reaches_preflight_and_source(monkeypatch) -> None:
    seen: dict[str, object] = {}
    original_gate = evaluate_collect_preflight

    def gate_spy(*args, **kwargs):
        seen["preflight_limit"] = kwargs.get("backlink_sample_limit")
        return original_gate(*args, **kwargs)

    class RecordingSource(FixtureSource):
        def classification_backlinks(  # type: ignore[override]
            self, target: str, *, fields=None, limit=None
        ):
            seen.setdefault("source_limits", []).append(limit)
            return super().classification_backlinks(
                target, fields=fields, limit=limit
            )

    monkeypatch.setattr(collect_facade, "BACKLINK_SAMPLE_LIMIT", 17)
    monkeypatch.setattr(collect_facade, "evaluate_collect_preflight", gate_spy)
    source = RecordingSource("healthy", today=AHREFS_DAY)

    result = collect_facade.collect(
        CLIENT,
        list(RIVALS3),
        _form(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.ok
    assert seen["preflight_limit"] == 17
    assert seen["source_limits"] == [17, 17, 17, 17]


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    (
        ("BACKLINK_SAMPLE_LIMIT", 101, "100"),
        ("TOP_PAGES_LIMIT", 26, "25"),
        ("ORGANIC_KEYWORDS_LIMIT", 26, "25"),
        ("BACKLINK_SAMPLE_LIMIT", 100.9, "positive integer"),
        ("TOP_PAGES_LIMIT", 25.9, "positive integer"),
        ("ORGANIC_KEYWORDS_LIMIT", 25.9, "positive integer"),
    ),
)
def test_facade_depth_rebind_above_mvp_cap_fails_before_source(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: int | float,
    expected: str,
) -> None:
    class BombSource(FixtureSource):
        def domain_rating(self, target: str, *, on=None):  # type: ignore[override]
            raise AssertionError(f"source called for {target}")

    monkeypatch.setattr(collect_facade, name, value)
    result = collect_facade.collect(
        CLIENT,
        list(RIVALS3),
        _form(),
        source=BombSource("healthy", today=AHREFS_DAY),
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert expected in str(result.error)


def test_missing_optional_launch_fields_are_omitted() -> None:
    required_only = {
        "geography": {"country_code": "US", "price_geo": "tier1"},
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
    }

    result = _run(settings=required_only)

    assert result.document is not None
    assert result.document["settings"] == required_only


def test_raw_json_serialization_remains_byte_stable(tmp_path: Path) -> None:
    output = tmp_path / "raw.json"

    result = _run(out_path=output)

    assert result.document is not None
    expected = json.dumps(result.document, ensure_ascii=False, indent=2) + "\n"
    assert output.read_bytes() == expected.encode("utf-8")


def test_n3_healthy_fills_schema_shaped_raw() -> None:
    result = _run()
    assert result.document is not None
    doc = result.document
    assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    assert doc["schema_version"] == "1.0.0"
    assert doc["run_id"] == "test-collect-1"
    assert doc["ahrefs_date"] == "2026-08-17"
    assert doc["ahrefs_date_year_ago"] == "2025-08-17"
    assert doc["competitor_count"] == 3
    assert len(doc["competitors"]) == 3
    assert doc["client"]["domain"] == CLIENT
    client = doc["client"]
    assert client["metrics"]["domain_rating"] == {"available": True, "value": 42.0}
    assert client["metrics"]["backlinks"] == {"available": True, "value": 1200.0}
    assert client["metrics"]["backlinks_year_ago"] == {"available": True, "value": 900.0}
    assert client["metrics"]["referring_domains"] == {"available": True, "value": 180.0}
    assert client["metrics"]["referring_domains_year_ago"] == {
        "available": True,
        "value": 140.0,
    }
    assert client["metrics"]["organic_traffic"] == {"available": True, "value": 3500.0}
    assert client["metrics"]["organic_keywords_count"] == {
        "available": True,
        "value": 420.0,
    }
    assert client["metrics"]["url_rating"]["available"] is True
    assert client["metrics"]["url_rating"]["value"] == 28.5
    assert client["metrics"]["dofollow_sample"]["available"] is True
    assert client["metrics"]["dofollow_sample"]["sample_size"] == 5
    assert client["metrics"]["dofollow_sample"]["dofollow_count"] == 3
    assert client["metrics"]["dofollow_sample"]["nofollow_count"] == 2
    assert len(client["donors"]) == 5
    assert {item["url"] for item in client["top_pages"]} == {
        "https://client.example/",
        "https://client.example/widgets",
        "https://client.example/pricing",
    }
    assert len(client["organic_keywords"]) == 5
    assert client["organic_keywords"][0]["keyword"] == "client example"
    assert client["anchors"]
    assert client["anchors"][0]["anchor"] == "client example"
    for rival in doc["competitors"]:
        assert "organic_keywords" not in rival
        assert "anchors" not in rival
        assert "site_structure" not in rival
        assert rival["selection"] == "client_list"
    _validate(doc)


def test_classification_retains_returned_rows_and_samples_unique_donors() -> None:
    class DuplicateDonorSource(FixtureSource):
        def __init__(self):
            super().__init__()
            self.classification_calls = []

        def classification_backlinks(  # type: ignore[override]
            self, target: str, *, fields=None, limit=None
        ) -> tuple[ClassificationBacklink, ...]:
            self.classification_calls.append((target, tuple(fields), limit))
            rows = (
                ClassificationBacklink(
                    url_from="https://donor-a.example/page-1",
                    root_name_source="donor-a.example",
                    is_dofollow=True,
                ),
                ClassificationBacklink(
                    url_from="https://donor-a.example/page-2",
                    root_name_source="donor-a.example",
                    is_dofollow=False,
                ),
                ClassificationBacklink(
                    url_from="https://donor-b.example/page",
                    root_name_source="donor-b.example",
                    is_dofollow=False,
                ),
            )
            return tuple(rows[index % len(rows)] for index in range(100))

        def dofollow_sample(self, *args, **kwargs):
            raise AssertionError("retaining returned rows must not request another dofollow sample")

    source = DuplicateDonorSource()
    result = _run(source=source)
    assert result.document is not None
    client = result.document["client"]
    source_order = [
        ("https://donor-a.example/page-1", "donor-a.example", True),
        ("https://donor-a.example/page-2", "donor-a.example", False),
        ("https://donor-b.example/page", "donor-b.example", False),
    ]
    assert [(row["url_from"], row["root_name_source"], row["is_dofollow"])
            for row in client["donors"]] == [source_order[index % 3] for index in range(100)]
    assert sorted(source.classification_calls) == sorted(
        (subject, CLASSIFICATION_FIELDS, 100) for subject in (CLIENT, *RIVALS3)
    )
    _validate(result.document)
    sample = client["metrics"]["dofollow_sample"]
    assert sample["sample_size"] == 2
    assert sample["dofollow_count"] == 1
    assert sample["nofollow_count"] == 1
    assert any(
        item["code"] == DiagnosticCode.API_PARTIAL_DATA.value
        and "classification unique donor sample 2 of requested 100" in item["detail"]
        for item in result.document.get("diagnostics", [])
    )


def test_classification_sample_caps_source_over_return_at_requested_unique_count() -> None:
    class OverReturningSource(FixtureSource):
        def classification_backlinks(  # type: ignore[override]
            self, target: str, *, fields=None, limit=None
        ) -> tuple[ClassificationBacklink, ...]:
            del target, fields, limit
            return tuple(
                ClassificationBacklink(
                    url_from=f"https://donor-{index}.example/page",
                    root_name_source=f"donor-{index}.example",
                    is_dofollow=index % 2 == 0,
                )
                for index in range(150)
            )

    result = _run(source=OverReturningSource())
    assert result.document is not None
    client = result.document["client"]
    assert len(client["donors"]) == 100
    assert client["donors"][-1]["root_name_source"] == "donor-99.example"
    sample = client["metrics"]["dofollow_sample"]
    assert sample["sample_size"] == 100
    assert sample["dofollow_count"] == 50
    assert sample["nofollow_count"] == 50
    assert not any(
        "classification unique donor sample" in item.get("detail", "")
        for item in result.document.get("diagnostics", [])
    )


def test_n_other_than_three_does_not_exit() -> None:
    for n in (4, 5, 6):
        rivals = [f"rival-{i}.example" for i in range(n)]
        result = _run(competitors=rivals)
        assert result.document is not None
        assert result.document["competitor_count"] == n
        assert len(result.document["competitors"]) == n
        assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value not in _codes(result)
        if n <= MAX_COMPETITORS:
            assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value not in _codes(result)


def test_n2_insufficient_still_collects() -> None:
    result = _run(competitors=["rival-a.example", "rival-b.example"])
    assert result.document is not None
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.document["competitor_count"] == 2
    assert len(result.document["competitors"]) == 2
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes(result)
    assert result.document["client"]["metrics"]["domain_rating"]["available"] is True


def test_n7_from_manual_example_collects_all_and_marks_calibration() -> None:
    raw = json.loads(MANUAL_RAW.read_text(encoding="utf-8"))
    assert raw["competitor_count"] == 7
    competitors = list(raw["competitors"])
    result = collect(
        raw["client"]["domain"],
        competitors,
        _form(vertical="high_competition", run_id="client-gaming-manual"),
        source=FixtureSource.from_manual_example(MANUAL_RAW, today=AHREFS_DAY),
        ahrefs_date=AHREFS_DAY,
    )
    assert result.document is not None
    doc = result.document
    assert doc["competitor_count"] == 7
    assert [row["domain"] for row in doc["competitors"]] == competitors
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in _codes(result)
    client = doc["client"]
    assert client["domain"] == "client-gaming.example"
    assert client["metrics"]["backlinks"]["value"] == 14600
    assert client["metrics"]["referring_domains"]["value"] == 3700
    assert client["metrics"]["url_rating"]["value"] == 10
    assert client["metrics"]["domain_rating"]["value"] == 69
    assert client["metrics"]["organic_traffic"]["value"] == 5900
    assert client["metrics"]["organic_keywords_count"]["value"] == 178
    assert client["domain_age"]["available"] is False
    assert client["domain_age"]["age_years"] is None
    assert client["indexed_pages"]["available"] is False
    assert client["indexed_pages"]["count"] is None
    assert client["donors"] == []
    assert client["organic_keywords"] == []
    peer_delta = next(row for row in doc["competitors"] if row["domain"] == "peer-delta.example")
    assert peer_delta["metrics"]["backlinks"]["value"] == 664000
    assert peer_delta["metrics"]["backlinks_year_ago"]["value"] == 664000 - (-413000)


def test_auto_selects_organic_competitors_when_list_absent() -> None:
    result = _run(competitors=None)
    assert result.document is not None
    doc = result.document
    assert doc["competitor_count"] == MIN_COMPETITORS
    picked = [row["domain"] for row in doc["competitors"]]
    assert picked == ["directory-hub.example", "rival-a.example", "rival-b.example"]
    assert doc["competitor_candidates"]
    assert len(doc["competitor_candidates"]) >= 6
    for rival in doc["competitors"]:
        assert rival["selection"] == "auto_visibility"


def test_supplied_competitors_skip_organic_competitors_call() -> None:
    source, transport = _ahrefs("healthy")
    result = _run(source=source)
    assert result.document is not None
    assert "competitor_candidates" not in result.document
    assert not any(
        item["path"].endswith("organic-competitors") for item in transport.calls
    )


def test_homepage_ur_fallback_is_counted() -> None:
    result = _run(source=EmptyHomepageSource("healthy", today=AHREFS_DAY))
    assert result.extra_homepage_ur_calls >= 1
    assert result.document is not None
    ur = result.document["client"]["metrics"]["url_rating"]
    assert ur["available"] is True
    assert ur["value"] == 28.5


def test_www_homepage_matches_without_history() -> None:
    result = _run(source=WwwHomepageSource("healthy", today=AHREFS_DAY))
    assert result.document is not None
    assert result.document["client"]["metrics"]["url_rating"]["value"] == 17.0
    client_extra = [
        item
        for item in result.call_log
        if item["subject"] == CLIENT and item["call"] == "url_rating_history"
    ]
    assert client_extra == []


def test_partial_api_keeps_going() -> None:
    result = _run(case="partial")
    assert result.document is not None
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert DiagnosticCode.API_PARTIAL_DATA.value in _codes(result)
    client = result.document["client"]
    assert client["metrics"]["domain_rating"]["available"] is False
    assert client["metrics"]["domain_rating"]["value"] is None
    assert client["metrics"]["backlinks"]["available"] is True
    assert client["metrics"]["referring_domains"]["available"] is False
    assert client["metrics"]["organic_traffic"]["available"] is False
    assert client["metrics"]["organic_keywords_count"]["available"] is True
    assert client["donors"]
    assert client["donors"][0]["url_from"]
    assert client["metrics"]["dofollow_sample"]["available"] is False


def test_source_error_returns_failed_and_writes_nothing(tmp_path: Path) -> None:
    from linkscope.sources.base import SourceHttpError

    out = tmp_path / "raw.json"
    result = _run(source=RaisingSource(SourceHttpError(401, "no")), out_path=out)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert result.error
    assert not out.exists()
    assert not list(tmp_path.glob("*.partial.json"))
    assert result.payload()["status"] == "FAILED"


def test_timeout_without_any_success_is_failed(tmp_path: Path) -> None:
    from linkscope.sources.base import SourceTimeout

    out = tmp_path / "raw.json"
    result = _run(source=RaisingSource(SourceTimeout("timed out")), out_path=out)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not out.exists()


def test_writes_only_complete_document(tmp_path: Path) -> None:
    out = tmp_path / "raw.json"
    result = _run(out_path=out)
    assert result.document is not None
    assert out.is_file()
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["client"]["domain"] == CLIENT
    assert saved["competitor_count"] == 3


def test_injected_age_and_index_fill_subjects() -> None:
    ages = {
        CLIENT: {"registration_date": "2018-01-01", "source": "rdap"},
        "rival-a.example": 9.5,
    }
    pages = {CLIENT: 1200, "rival-a.example": {"count": 800, "source": "serper"}}
    result = _run(
        competitors=["rival-a.example", "rival-b.example", "rival-c.example"],
        domain_ages=ages,
        indexed_pages=pages,
    )
    assert result.document is not None
    client = result.document["client"]
    assert client["domain_age"]["available"] is True
    assert client["domain_age"]["registration_date"] == "2018-01-01"
    assert client["domain_age"]["source"] == "rdap"
    assert client["domain_age"]["age_years"] == pytest.approx(
        (AHREFS_DAY - date(2018, 1, 1)).days / 365.25
    )
    assert client["indexed_pages"] == {
        "available": True,
        "count": 1200,
        "source": "google_cse",
        "captured_at": result.document["produced_at"],
    }
    rival_a = result.document["competitors"][0]
    assert rival_a["domain_age"]["age_years"] == 9.5
    assert rival_a["indexed_pages"]["source"] == "serper"
    missing_age = [
        item
        for item in result.diagnostics
        if item["code"] == DiagnosticCode.MISSING_DOMAIN_AGE.value
    ]
    assert missing_age
    assert "rival-b.example" in missing_age[0]["subjects"]


def test_absent_age_and_index_stay_unavailable() -> None:
    result = _run()
    assert result.document is not None
    for profile in [result.document["client"], *result.document["competitors"]]:
        assert profile["domain_age"]["available"] is False
        assert profile["domain_age"]["age_years"] is None
        assert profile["indexed_pages"]["available"] is False
        assert profile["indexed_pages"]["count"] is None
    assert "site_structure" not in result.document["client"]
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in _codes(result)
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in _codes(result)


def test_site_structure_is_injected_not_crawled() -> None:
    result = _run(
        site_structure={
            "available": True,
            "source": "sitemap",
            "pages": [
                {"url": "https://client.example/", "path": "/", "depth": 0},
                {"url": "https://client.example/widgets", "depth": 1},
            ],
        }
    )
    assert result.document is not None
    structure = result.document["client"]["site_structure"]
    assert structure["source"] == "sitemap"
    assert structure["available"] is True
    assert structure["pages"][0]["url"] == "https://client.example/"
    for rival in result.document["competitors"]:
        assert "site_structure" not in rival


def test_structure_transport_fills_client_only() -> None:
    transport = StructureTransport(
        {
            "https://client.example/sitemap.xml": (
                "<urlset>"
                "<url><loc>https://client.example/</loc></url>"
                "<url><loc>https://client.example/widgets</loc></url>"
                "</urlset>"
            )
        }
    )
    result = _run(settings=_form(structure_transport=transport))
    assert result.document is not None
    structure = result.document["client"]["site_structure"]
    assert structure["available"] is True
    assert structure["source"] == "sitemap"
    assert [row["url"] for row in structure["pages"]] == [
        "https://client.example/",
        "https://client.example/widgets",
    ]
    for rival in result.document["competitors"]:
        assert "site_structure" not in rival


def test_injected_structure_wins_over_transport() -> None:
    transport = StructureTransport(
        {
            "https://client.example/sitemap.xml": (
                "<urlset><url><loc>https://client.example/from-fetch</loc></url></urlset>"
            )
        }
    )
    result = _run(
        settings=_form(structure_transport=transport),
        site_structure={
            "available": True,
            "source": "menu_crawl",
            "pages": [{"url": "https://client.example/injected", "depth": 1}],
        },
    )
    assert result.document is not None
    structure = result.document["client"]["site_structure"]
    assert structure["source"] == "menu_crawl"
    assert structure["pages"][0]["url"] == "https://client.example/injected"
    assert transport.calls == []


def test_rdap_transport_fills_missing_ages() -> None:
    bootstrap = "https://data.iana.org/rdap/dns.json"
    registry = "https://rdap.registry.example/v1"
    transport = RdapTransport(
        {
            bootstrap: {"services": [[ ["example"], [registry] ]]},
            f"{registry}/domain/client.example": {
                "events": [
                    {
                        "eventAction": "registration",
                        "eventDate": "2018-01-01T00:00:00Z",
                    }
                ]
            },
            f"{registry}/domain/rival-a.example": {
                "events": [{"action": "registered", "eventDate": "2020-08-17"}]
            },
        }
    )
    result = _run(settings=_form(rdap_transport=transport))
    assert result.document is not None
    client = result.document["client"]["domain_age"]
    assert client["available"] is True
    assert client["registration_date"] == "2018-01-01"
    assert client["source"] == "rdap"
    assert client["age_years"] == pytest.approx(
        (AHREFS_DAY - date(2018, 1, 1)).days / 365.25
    )
    rival_a = result.document["competitors"][0]["domain_age"]
    assert rival_a["available"] is True
    assert rival_a["registration_date"] == "2020-08-17"
    missing = [
        item
        for item in result.diagnostics
        if item["code"] == DiagnosticCode.MISSING_DOMAIN_AGE.value
    ]
    assert missing
    subjects = missing[0]["subjects"]
    assert "rival-b.example" in subjects
    assert "rival-c.example" in subjects
    assert "client.example" not in subjects


def test_injected_age_wins_over_rdap_transport() -> None:
    bootstrap = "https://data.iana.org/rdap/dns.json"
    registry = "https://rdap.registry.example/v1"
    transport = RdapTransport(
        {
            bootstrap: {"services": [[ ["example"], [registry] ]]},
            f"{registry}/domain/client.example": {
                "events": [
                    {"eventAction": "registration", "eventDate": "1999-01-01"}
                ]
            }
        }
    )
    result = _run(
        settings=_form(rdap_transport=transport),
        domain_ages={CLIENT: {"registration_date": "2018-01-01", "source": "rdap"}},
    )
    assert result.document is not None
    age = result.document["client"]["domain_age"]
    assert age["registration_date"] == "2018-01-01"
    assert f"{registry}/domain/client.example" not in transport.calls
    assert any(
        call.startswith(f"{registry}/domain/rival-") for call in transport.calls
    )


def test_settings_pass_through_from_launch_form() -> None:
    settings = _form(
        geography={
            "country_code": "DE",
            "region": "Bavaria",
            "language_code": "de",
            "price_geo": "tier1",
        },
        currency="",
    )
    result = _run(settings=settings)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert "currency" in (result.error or "")

    settings = _form(
        geography={
            "country_code": "DE",
            "region": "Bavaria",
            "language_code": "de",
            "price_geo": "tier1",
        },
        currency="USD",
        vertical="competitive",
        horizon_months=18,
        monotonicity=False,
        client_budget={"amount": 500, "currency": "USD", "period": "month"},
        max_pages_in_plan=12,
        excluded_link_types=["pbn"],
        languages=["de", "en"],
        priority_pages=["https://client.example/pricing"],
        anchor_wishes=["brand"],
    )
    result = _run(settings=settings)
    assert result.document is not None
    snap = result.document["settings"]
    assert snap["geography"]["country_code"] == "DE"
    assert snap["geography"]["region"] == "Bavaria"
    assert snap["geography"]["language_code"] == "de"
    assert snap["geography"]["price_geo"] == "tier1"
    assert snap["currency"] == "USD"
    assert snap["vertical"] == "competitive"
    assert snap["horizon_months"] == 18
    assert snap["monotonicity"] is False
    assert snap["client_budget"] == {
        "amount": 500.0,
        "currency": "USD",
        "period": "month",
    }
    assert snap["max_pages_in_plan"] == 12
    assert snap["excluded_link_types"] == ["pbn"]
    assert snap["languages"] == ["de", "en"]
    assert snap["priority_pages"] == ["https://client.example/pricing"]
    assert snap["anchor_wishes"] == ["brand"]


def test_empty_domain_fails_clean() -> None:
    result = collect("", ["a.example", "b.example", "c.example"], _form())
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert result.failure == "empty_url"


@pytest.mark.parametrize(
    "domain",
    [
        "javascript:alert(1)",
        "javascript:void(0)",
        "data:text/html,hi",
        "file:///etc/passwd",
        "file://localhost/etc/passwd",
        "https://",
        "http://",
    ],
)
def test_invalid_schemes_are_empty_url(domain: str) -> None:
    assert is_empty_or_invalid_url(domain)
    host, original = split_host(domain)
    assert host == ""
    assert original == domain
    result = collect(domain, list(RIVALS3), _form())
    assert result.status is ResultStatus.FAILED
    assert result.failure == "empty_url"
    assert result.document is None


def test_drops_client_and_duplicates_from_competitor_list() -> None:
    result = _run(
        competitors=[
            CLIENT,
            "rival-a.example",
            "https://rival-a.example/page",
            "rival-b.example",
        ]
    )
    assert result.document is not None
    names = [row["domain"] for row in result.document["competitors"]]
    assert names == ["rival-a.example", "rival-b.example"]
    assert result.document["competitor_count"] == 2
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes(result)


def test_resolve_source_defaults_to_fixture_and_rejects_transport() -> None:
    source = resolve_source(None)
    assert isinstance(source, FixtureSource)
    with pytest.raises(CollectSourceError):
        resolve_source(FakeTransport.for_case("healthy"))


def test_does_not_read_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AHREFS_API_KEY", "forbidden-env-value-not-used")
    result = _run()
    assert result.document is not None
    assert result.document["client"]["metrics"]["domain_rating"]["available"] is True


def test_empty_case_still_builds_profiles() -> None:
    result = _run(case="empty")
    assert result.document is not None
    client = result.document["client"]
    assert client["metrics"]["backlinks"]["value"] == 0
    assert client["donors"] == []
    assert client["organic_keywords"] == []
    assert client["top_pages"] == []
    assert result.extra_homepage_ur_calls >= 1
    assert client["metrics"]["url_rating"]["available"] is False


def test_uses_fixture_source() -> None:
    result = collect(
        CLIENT,
        list(RIVALS3),
        _form(),
        source=FixtureSource("healthy", today=AHREFS_DAY),
        ahrefs_date=AHREFS_DAY,
    )
    assert result.document is not None
    assert result.document["client"]["domain"] == CLIENT


def test_n_bounds_constants_match_customer_decision() -> None:
    assert MIN_COMPETITORS == 3
    assert MAX_COMPETITORS == 6


def test_produced_at_is_timezone_aware() -> None:
    result = _run(now=datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc))
    assert result.document is not None
    assert result.document["produced_at"].endswith("Z")


def test_fake_transport_through_ahrefs_source_never_opens_sockets() -> None:
    source, transport = _ahrefs("healthy")
    result = _run(source=source)
    assert result.document is not None
    assert transport.calls
    assert result.document["client"]["metrics"]["domain_rating"]["value"] == 42.0


def test_n3_healthy_client_does_not_need_history() -> None:
    result = _run()
    client_history = [
        item
        for item in result.call_log
        if item["subject"] == CLIENT and item["call"] == "url_rating_history"
    ]
    assert client_history == []
    assert result.extra_homepage_ur_calls == 3


class _BoomAfter(FixtureSource):
    """Allow the first ok_calls, then return 500 to simulate a mid-run outage."""

    def __init__(self, ok_calls: int, exc: Exception) -> None:
        super().__init__("healthy", today=AHREFS_DAY)
        self._ok = ok_calls
        self._seen = 0
        self._exc = exc

    def _hit(self):
        self._seen += 1
        if self._seen > self._ok:
            raise self._exc

    def domain_rating(self, target: str, *, on=None):  # type: ignore[override]
        self._hit()
        return super().domain_rating(target, on=on)

    def backlink_stats(self, target: str, *, today=None, year_ago=None):  # type: ignore[override]
        self._hit()
        return super().backlink_stats(target, today=today, year_ago=year_ago)

    def organic_metrics(self, target: str, *, on=None):  # type: ignore[override]
        self._hit()
        return super().organic_metrics(target, on=on)


def test_empty_200_is_data_not_failure() -> None:
    result = _run(case="empty")
    assert result.document is not None
    assert result.status is not ResultStatus.FAILED


def test_http_404_is_partial_data_not_truncation(tmp_path: Path) -> None:
    from linkscope.sources.base import SourceHttpError

    out = tmp_path / "raw.json"
    result = _run(source=RaisingSource(SourceHttpError(404, "gone")), out_path=out)
    # Every required call returns 404, so no successful response exists.
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not out.exists()


def test_mid_collection_500_writes_nothing(tmp_path: Path) -> None:
    from linkscope.sources.base import SourceHttpError

    out = tmp_path / "raw.json"
    source = _BoomAfter(2, SourceHttpError(500, "down"))
    result = _run(source=source, out_path=out)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not out.exists()
    assert "HTTP 500" in (result.error or "")
    assert result.diagnostics or result.error


def test_mid_collection_429_is_budget_failure(tmp_path: Path) -> None:
    from linkscope.sources.base import SourceHttpError

    out = tmp_path / "raw.json"
    source = _BoomAfter(1, SourceHttpError(429, "rate"))
    result = _run(source=source, out_path=out)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not out.exists()
    assert "429" in (result.error or "")
    assert result.failure == "rate_limit"


def test_low_balance_preflight_writes_nothing(tmp_path: Path) -> None:
    from tests.test_boundaries import LowBalanceSource

    out = tmp_path / "raw.json"
    result = _run(source=LowBalanceSource(), out_path=out)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not out.exists()
    assert result.failure == "preflight"


@pytest.mark.parametrize(
    ("n_competitors", "expected_healthy_ledger", "expected_upper"),
    # Healthy ledger drops 50 units per subject (one reused top-pages call).
    # The estimator still reserves both reads, so expected_upper is unchanged.
    [(3, 6_000, 6_650), (6, 9_900, 11_000)],
)
def test_collect_preflight_covers_the_ahrefs_request_ledger(
    n_competitors: int,
    expected_healthy_ledger: int,
    expected_upper: int,
) -> None:
    source, transport = _ahrefs()
    competitors = [f"rival-{index}.example" for index in range(n_competitors)]
    needed = estimate_collect_upper_units(
        n_competitors,
        source._plan,
        source._row_limits,
        field_cost_mode=source._field_cost_mode,
        auto_selection=False,
    )
    gate = evaluate_collect_preflight(
        source,
        n_competitors,
        today=AHREFS_DAY,
        remaining=needed,
        auto_selection=False,
    )

    result = _run(
        competitors=competitors,
        source=source,
        settings=_form(preflight_unknown="skip"),
    )

    assert result.ok
    assert gate.needed == needed
    assert needed == expected_upper
    planned = sum(row.planned_upper_units for row in source.ledger)
    assert planned == expected_healthy_ledger
    assert planned <= needed
    top_page_limits = {
        int(call["params"]["limit"])
        for call in transport.calls
        if call["path"].endswith("top-pages")
    }
    keyword_limits = {
        int(call["params"]["limit"])
        for call in transport.calls
        if call["path"].endswith("organic-keywords")
    }
    classification_calls = [
        call
        for call in transport.calls
        if call["path"].endswith("all-backlinks")
        and call["params"].get("aggregation") == "1_per_domain"
    ]
    assert top_page_limits == {25}
    assert keyword_limits == {25}
    assert {int(call["params"]["limit"]) for call in classification_calls} == {100}


def test_generic_preflight_fallback_uses_mvp_source_depths() -> None:
    class GenericSource:
        _plan = "Standard"
        _field_cost_mode = "vendor"

    gate = evaluate_collect_preflight(
        GenericSource(),
        3,
        today=AHREFS_DAY,
        remaining=6_650,
        auto_selection=False,
    )
    assert gate.allowed is True
    assert gate.needed == 6_650


@pytest.mark.parametrize("n_competitors", [3, 6])
def test_collect_preflight_refuses_needed_minus_one_and_allows_needed(
    n_competitors: int,
) -> None:
    competitors = [f"rival-{index}.example" for index in range(n_competitors)]
    probe, _transport = _ahrefs()
    needed = estimate_collect_upper_units(
        n_competitors,
        probe._plan,
        probe._row_limits,
        field_cost_mode=probe._field_cost_mode,
        auto_selection=False,
    )

    refused, _transport = _ahrefs()
    rejected = _run(
        competitors=competitors,
        source=refused,
        settings=_form(remaining_units=needed - 1),
    )
    assert rejected.failure == "preflight"
    assert refused.paid_calls == 0

    allowed, _transport = _ahrefs()
    accepted = _run(
        competitors=competitors,
        source=allowed,
        settings=_form(remaining_units=needed),
    )
    assert accepted.ok
    assert allowed.paid_calls > 0


def test_collect_preflight_uses_the_ahrefs_plan_and_source_row_limits() -> None:
    row_limits = RowLimits(top_pages=25, url_rating_history=1)
    source = AhrefsSource(
        transport=FakeTransport.for_case("healthy", plan_row_cap=100),
        api_key=DUMMY_API_KEY,
        plan="Lite",
        row_limits=row_limits,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    expected = estimate_collect_upper_units(
        3,
        "Lite",
        row_limits,
        field_cost_mode=source._field_cost_mode,
        auto_selection=False,
    )
    standard_default = estimate_collect_upper_units(3, auto_selection=False)

    gate = evaluate_collect_preflight(
        source,
        3,
        today=AHREFS_DAY,
        remaining=expected,
        auto_selection=False,
    )

    assert gate.needed == expected
    assert expected != standard_default


@pytest.mark.parametrize("n_competitors", [3, 6])
def test_parallel_ahrefs_subjects_match_serial_output_and_telemetry(
    n_competitors: int,
) -> None:
    competitors = [f"rival-{index}.example" for index in range(n_competitors)]
    fixed_now = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)

    serial_source, _serial_transport = _ahrefs()
    serial = _run(
        competitors=competitors,
        source=serial_source,
        now=fixed_now,
    )

    concurrent_transport = _ConcurrentAhrefsTransport(
        FakeTransport.for_case("healthy"),
        subjects=1 + n_competitors,
    )
    parallel_source = AhrefsSource(
        transport=concurrent_transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    parallel = _run(
        competitors=competitors,
        source=parallel_source,
        now=fixed_now,
    )

    assert parallel.document == serial.document
    assert parallel.diagnostics == serial.diagnostics
    assert parallel.call_log == serial.call_log
    assert [row.to_dict() for row in parallel_source.ledger] == [
        row.to_dict() for row in serial_source.ledger
    ]
    assert parallel_source.paid_calls == serial_source.paid_calls
    assert parallel_source.planned_upper_units == serial_source.planned_upper_units
    assert parallel_source.measured_units == serial_source.measured_units
    assert concurrent_transport.max_active == 1 + n_competitors


def test_parallel_ahrefs_never_exceeds_eight_subject_workers() -> None:
    competitors = [f"rival-{index}.example" for index in range(7)]
    transport = _ConcurrentAhrefsTransport(
        FakeTransport.for_case("healthy"),
        subjects=8,
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )

    result = _run(competitors=competitors, source=source)

    assert result.ok
    assert result.document is not None
    assert result.document["competitor_count"] == 7
    assert transport.max_active == 8
    # Eight subjects, one reused top-pages response each: 65 - 8 = 57.
    assert source.paid_calls == len(source.ledger) == 57
    assert source.measured_units == sum(
        row.measured_units for row in source.ledger
    )


def test_parallel_wave_does_not_start_after_client_credentials_fail() -> None:
    base = FakeTransport.for_case("healthy")
    base.register(
        "GET",
        "/v3/site-explorer/domain-rating",
        status_code=401,
        body={"error": "invalid token"},
        params_contains={"target": CLIENT},
    )
    transport = _ConcurrentAhrefsTransport(base, subjects=4)
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )

    result = _run(
        source=source,
        settings=_form(preflight_unknown="skip"),
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure == "credentials"
    assert result.document is None
    assert source.paid_calls == 0
    assert source.ledger == []
    assert len(base.calls) == 1
    assert base.calls[0]["params"]["target"] == CLIENT


def test_parallel_rival_401_stops_starts_after_fatal_response() -> None:
    base = FakeTransport.for_case("healthy")
    base.register(
        "GET",
        "/v3/site-explorer/domain-rating",
        status_code=401,
        body={"error": "invalid token"},
        params_contains={"target": RIVALS3[0]},
    )
    transport = _ConcurrentAhrefsTransport(
        base,
        subjects=4,
        fatal_targets={RIVALS3[0]},
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )

    result = _run(source=source, settings=_form(preflight_unknown="skip"))

    assert result.status is ResultStatus.FAILED
    assert result.failure == "credentials"
    assert result.error == "source rejected credentials on domain_rating"
    # The first wave can finish a request while the fatal response is being
    # delivered, but no later source request may start after it.
    assert len(base.calls) >= 5
    assert source.paid_calls == len(source.ledger)
    assert transport.starts_after_fatal_response == []


def test_parallel_cancellation_keeps_lowest_non_cancelled_primary_error() -> None:
    base = FakeTransport.for_case("healthy")
    for target, status_code in ((RIVALS3[0], 401), (RIVALS3[1], 500)):
        base.register(
            "GET",
            "/v3/site-explorer/domain-rating",
            status_code=status_code,
            body={"error": f"offline {status_code}"},
            params_contains={"target": target},
        )
    transport = _ConcurrentAhrefsTransport(
        base,
        subjects=4,
        fatal_targets={RIVALS3[0], RIVALS3[1]},
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )

    result = _run(source=source, settings=_form(preflight_unknown="skip"))

    # RIVALS3[0] has lower input order than the simultaneous 500 and must win.
    assert result.status is ResultStatus.FAILED
    assert result.failure == "credentials"
    assert result.error == "source rejected credentials on domain_rating"
    assert len(base.calls) >= 5
    assert source.paid_calls == len(source.ledger)
    assert transport.starts_after_fatal_response == []


def test_opt_in_auxiliary_enrichment_overlaps_ahrefs_and_keeps_output_canonical() -> None:
    """RDAP and structure may overlap only when both sources explicitly opt in."""
    hosts = (CLIENT, *RIVALS3)
    fixed_now = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    _bootstrap, _registry, serial_rdap_pages = _rdap_pages(*hosts)
    structure_pages = {
        "https://client.example/sitemap.xml": (
            "<urlset><url><loc>https://client.example/</loc></url></urlset>"
        )
    }

    serial_source, _serial_transport = _ahrefs()
    serial = _run(
        source=serial_source,
        now=fixed_now,
        settings=_form(
            rdap_transport=RdapTransport(serial_rdap_pages),
            structure_transport=StructureTransport(structure_pages),
        ),
    )

    wave_started = Event()
    probe = _AuxOverlapProbe({"rdap", "structure"})
    source_transport = _ConcurrentAhrefsTransport(
        FakeTransport.for_case("healthy"),
        subjects=1 + len(RIVALS3),
        wave_started=wave_started,
        await_aux_start=probe.ready,
    )
    parallel_source = AhrefsSource(
        transport=source_transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    _bootstrap, _registry, parallel_rdap_pages = _rdap_pages(*hosts)
    parallel = _run(
        source=parallel_source,
        now=fixed_now,
        settings=_form(
            rdap_transport=_OverlapAuxTransport(
                parallel_rdap_pages,
                label="rdap",
                probe=probe,
                ahrefs_wave_started=wave_started,
            ),
            structure_transport=_OverlapAuxTransport(
                structure_pages,
                label="structure",
                probe=probe,
                ahrefs_wave_started=wave_started,
            ),
        ),
    )

    assert probe.ready.is_set()
    assert wave_started.is_set()
    assert parallel.document == serial.document
    assert parallel.diagnostics == serial.diagnostics
    assert parallel.call_log == serial.call_log
    assert [row.to_dict() for row in parallel_source.ledger] == [
        row.to_dict() for row in serial_source.ledger
    ]

def test_opt_in_auxiliary_session_does_not_fetch_injected_values() -> None:
    """Injected ages and structure retain precedence over opt-in fetchers."""
    hosts = (CLIENT, *RIVALS3)
    _bootstrap, _registry, rdap_pages = _rdap_pages(*hosts)
    structure_pages = {
        "https://client.example/sitemap.xml": "<urlset></urlset>",
    }
    source_transport = _ConcurrentAhrefsTransport(
        FakeTransport.for_case("healthy"), subjects=1 + len(RIVALS3)
    )
    source = AhrefsSource(
        transport=source_transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    rdap = _SharedAuxTransport(rdap_pages)
    structure = _SharedAuxTransport(structure_pages)

    result = _run(
        source=source,
        settings=_form(
            rdap_transport=rdap,
            structure_transport=structure,
        ),
        domain_ages={host: float(index + 1) for index, host in enumerate(hosts)},
        site_structure={
            "available": True,
            "source": "sitemap",
            "pages": [{"url": "https://client.example/injected"}],
        },
    )

    assert result.ok
    assert result.document is not None
    assert result.document["client"]["domain_age"]["age_years"] == 1.0
    assert result.document["client"]["site_structure"]["pages"] == [
        {"url": "https://client.example/injected"}
    ]
    assert rdap.calls == []
    assert structure.calls == []


def test_unadvertised_auxiliary_transport_stays_serial_to_ahrefs() -> None:
    """A legacy fetcher is never moved into the concurrent auxiliary lane."""
    hosts = (CLIENT, *RIVALS3)
    _bootstrap, _registry, rdap_pages = _rdap_pages(*hosts)
    source_transport = _ConcurrentAhrefsTransport(
        FakeTransport.for_case("healthy"), subjects=1 + len(RIVALS3)
    )
    source = AhrefsSource(
        transport=source_transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    rdap = _SerialOnlyAuxTransport(rdap_pages, source_transport)

    result = _run(source=source, settings=_form(rdap_transport=rdap))

    assert result.ok
    assert rdap.calls


def test_shared_opt_in_auxiliary_transport_uses_one_worker() -> None:
    """RDAP and sitemap work share one worker when they share one transport."""
    hosts = (CLIENT, *RIVALS3)
    _bootstrap, _registry, pages = _rdap_pages(*hosts)
    pages["https://client.example/sitemap.xml"] = (
        "<urlset><url><loc>https://client.example/</loc></url></urlset>"
    )
    source_transport = _ConcurrentAhrefsTransport(
        FakeTransport.for_case("healthy"), subjects=1 + len(RIVALS3)
    )
    source = AhrefsSource(
        transport=source_transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    shared = _SharedAuxTransport(pages)

    result = _run(
        source=source,
        settings=_form(rdap_transport=shared, structure_transport=shared),
    )

    assert result.ok
    assert result.document is not None
    assert result.document["client"]["site_structure"]["available"] is True
    assert shared.max_active == 1


def test_auxiliary_fetch_stops_after_fatal_ahrefs_response_and_joins_threads() -> None:
    """A source fatal cancels future auxiliary fetches without leaking workers."""
    bootstrap, _registry, rdap_pages = _rdap_pages(CLIENT, *RIVALS3)
    base = FakeTransport.for_case("healthy")
    base.register(
        "GET",
        "/v3/site-explorer/domain-rating",
        status_code=401,
        body={"error": "invalid token"},
        params_contains={"target": RIVALS3[0]},
    )
    aux_started = Event()
    source_transport = _ConcurrentAhrefsTransport(
        base,
        subjects=1 + len(RIVALS3),
        fatal_targets={RIVALS3[0]},
        await_aux_start=aux_started,
    )
    source = AhrefsSource(
        transport=source_transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    rdap = _AbortAwareRdapTransport(
        rdap_pages,
        aux_started=aux_started,
        fatal_response_seen=source_transport._fatal_response_seen,
        bootstrap_url=bootstrap,
    )

    result = _run(
        source=source,
        settings=_form(rdap_transport=rdap, preflight_unknown="skip"),
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure == "credentials"
    assert source_transport._fatal_response_seen.is_set()
    assert rdap.calls == [bootstrap]
    assert rdap.starts_after_fatal_response == []
    assert not any(
        thread.is_alive()
        and thread.name.startswith(("collect-aux", "ahrefs-subject"))
        for thread in thread_enumerate()
    )


def test_parse_limits_and_usage_pilot_shape() -> None:
    payload = {
        "limits_and_usage": {
            "subscription": "Standard",
            "units_limit_workspace": 400000,
            "units_usage_workspace": 308206,
            "units_limit_api_key": 50000,
            "units_usage_api_key": 5100,
            "usage_reset_date": "2026-09-14",
        }
    }
    parsed = parse_limits_and_usage(payload)
    # Workspace remaining: 400000 - 308206 = 91794
    # API key remaining: 50000 - 5100 = 44900
    # Effective remaining is min(91794, 44900) == 44900
    assert parsed.remaining == 44900


def test_parse_limits_and_usage_workspace_missing_key_present_stays_none() -> None:
    payload = {
        "limits_and_usage": {
            "subscription": "Standard",
            "units_limit_api_key": 50000,
            "units_usage_api_key": 5100,
            "usage_reset_date": "2026-09-14",
        }
    }
    parsed = parse_limits_and_usage(payload)
    assert parsed.units_limit_workspace is None
    assert parsed.units_usage_workspace is None
    assert parsed.units_limit_api_key == 50000
    assert parsed.units_usage_api_key == 5100
    # Anti-widening guard: parser remaining stays None when workspace pair missing
    assert parsed.remaining is None


def test_parse_limits_and_usage_stricter_api_key_remaining() -> None:
    payload = {
        "limits_and_usage": {
            "subscription": "Standard",
            "units_limit_workspace": 500000,
            "units_usage_workspace": 0,
            "units_limit_api_key": 50000,
            "units_usage_api_key": 49000,
            "usage_reset_date": "2026-09-14",
        }
    }
    parsed = parse_limits_and_usage(payload)
    assert parsed.units_limit_workspace == 500000
    assert parsed.units_usage_workspace == 0
    assert parsed.units_limit_api_key == 50000
    assert parsed.units_usage_api_key == 49000
    assert parsed.remaining == 1000


def test_parse_limits_and_usage_stricter_workspace_remaining() -> None:
    payload = {
        "limits_and_usage": {
            "subscription": "Enterprise",
            "units_limit_workspace": 20000,
            "units_usage_workspace": 15000,
            "units_limit_api_key": 100000,
            "units_usage_api_key": 0,
            "usage_reset_date": "2026-09-14",
        }
    }
    parsed = parse_limits_and_usage(payload)
    assert parsed.remaining == 5000


def test_parse_limits_and_usage_missing_api_key_fields_falls_back_to_workspace() -> None:
    payload = {
        "limits_and_usage": {
            "units_limit_workspace": 100000,
            "units_usage_workspace": 25000,
        }
    }
    parsed = parse_limits_and_usage(payload)
    assert parsed.units_limit_api_key is None
    assert parsed.units_usage_api_key is None
    assert parsed.remaining == 75000


def test_ahrefs_source_anchors_exact_request_parameters() -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    class InterceptTransport(FakeTransport):
        def request(
            self,
            method: str,
            path: str,
            *,
            params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None,
            timeout: float | None = None,
        ) -> Any:
            calls.append((method, path, dict(params or {})))
            return super().request(method, path, params=params, headers=headers, timeout=timeout)

    transport = InterceptTransport.for_case("healthy")
    source = AhrefsSource(api_key=DUMMY_API_KEY, transport=transport)
    anchors = source.anchors("client.example", on=date(2026, 8, 17), limit=100)
    assert len(anchors) > 0
    assert len(calls) == 1
    method, path, params = calls[0]
    assert method == "GET"
    assert "anchors" in path
    assert params.get("target") == "client.example"
    assert params.get("mode") == "subdomains"
    assert params.get("select") == "anchor"
    assert "date" not in params
    assert params.get("history") == "live"
    assert params.get("limit") == 100


def test_failed_400_record_survives_prior_partial_and_units_zero(tmp_path: Path) -> None:
    from linkscope.sources.base import SourceHttpError
    from linkscope.collect.models import Scratch

    scratch = Scratch()
    # 1. Simulate prior API_PARTIAL_DATA from preflight warning
    scratch.note(DiagnosticCode.API_PARTIAL_DATA, subjects=[], detail="preflight warn detail")

    # 2. Simulate 400 error on fetch
    from linkscope.collect.constants import MISSING
    from linkscope.collect.telemetry import fetch

    def raising_call() -> Any:
        raise SourceHttpError(400, "Bad request parameter")

    val = fetch(scratch, "client.example", "anchors", raising_call)
    assert val is MISSING

    # Verify diagnostic message is byte-identical
    assert any(
        d.get("code") in {DiagnosticCode.API_PARTIAL_DATA, DiagnosticCode.API_PARTIAL_DATA.value}
        and d.get("detail") == "preflight warn detail"
        for d in scratch.diagnostics
    )
    # Verify call_log contains 400 status, units=0, and truncated error
    call_entries = [e for e in scratch.call_log if e.get("call") == "anchors"]
    assert len(call_entries) == 1
    entry = call_entries[0]
    assert entry.get("status_code") == 400
    assert entry.get("units") == 0
    assert "Bad request parameter" in str(entry.get("error"))


def test_public_field_tuples_unchanged() -> None:
    from dataclasses import fields
    from linkscope.sources.base import LimitsAndUsage
    from linkscope.budget.gate import PreflightGate
    from linkscope.collect.models import CollectResult, Scratch

    lu_fields = tuple(f.name for f in fields(LimitsAndUsage))
    assert lu_fields == (
        "subscription",
        "units_limit_workspace",
        "units_usage_workspace",
        "units_limit_api_key",
        "units_usage_api_key",
        "usage_reset_date",
        "remaining",
        "reset_day",
    )

    gate_fields = tuple(f.name for f in fields(PreflightGate))
    assert gate_fields == (
        "allowed",
        "reason",
        "needed",
        "remaining_after_dept",
        "n_estimated",
        "unknown",
        "skipped",
        "message",
    )

    cr_fields = tuple(f.name for f in fields(CollectResult))
    assert "preflight_evidence" not in cr_fields
    assert cr_fields == (
        "status",
        "document",
        "diagnostics",
        "error",
        "run_id",
        "extra_homepage_ur_calls",
        "call_log",
        "failure",
    )

    scratch_fields = tuple(f.name for f in fields(Scratch))
    assert "preflight_evidence" not in scratch_fields
    assert scratch_fields == (
        "diagnostics",
        "extra_homepage_ur_calls",
        "call_log",
        "successful_calls",
    )


def test_collect_preflight_refusal_records_preflight_in_call_log(tmp_path: Path) -> None:
    # Running collect with insufficient remaining units (e.g. 1000 < 6650)
    # must fail with preflight and have preflight evidence in call_log
    settings = _form(remaining_units=1000)
    result = collect(
        CLIENT,
        RIVALS3,
        settings,
        source=FixtureSource(),
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )
    assert result.status is ResultStatus.FAILED
    assert result.failure == "preflight"
    assert result.document is None
    assert len(result.call_log) >= 1
    preflight_entries = [e for e in result.call_log if e.get("kind") == "preflight"]
    assert len(preflight_entries) == 1
    p = preflight_entries[0]
    assert p["allowed"] is False
    assert p["reason"] == "insufficient_after_dept"
    assert p["operator_ceiling"] == 1000
    assert p["effective"] == 1000
    assert p["needed"] == 6650


def test_facade_wrapped_preflight_refusal_keeps_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import linkscope.modules.collect as collect_facade
    from linkscope.budget.gate import evaluate_collect_preflight as real_gate

    def wrapped_gate(*args: Any, **kwargs: Any) -> Any:
        return real_gate(*args, **kwargs)

    monkeypatch.setattr(collect_facade, "evaluate_collect_preflight", wrapped_gate)
    result = collect_facade.collect(
        CLIENT,
        RIVALS3,
        _form(remaining_units=1000),
        source=FixtureSource(),
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    rows = [row for row in result.call_log if row.get("kind") == "preflight"]
    assert len(rows) == 1
    assert rows[0]["allowed"] is False
    assert rows[0]["operator_ceiling"] == 1000
    assert rows[0]["effective"] == 1000
    assert rows[0]["remaining_after_dept"] == 1000
    assert rows[0]["needed"] == 6650


def test_public_evaluate_preflight_dynamic_type_is_exact_preflight_gate() -> None:
    from linkscope.budget.gate import evaluate_preflight, evaluate_collect_preflight, PreflightGate

    gate1 = evaluate_preflight(FixtureSource(), 3, remaining=50000)
    assert type(gate1) is PreflightGate

    gate2 = evaluate_collect_preflight(FixtureSource(), 3, remaining=50000)
    assert type(gate2) is PreflightGate


def test_preflight_signatures_unchanged() -> None:
    import inspect
    from linkscope.budget.gate import evaluate_preflight, evaluate_collect_preflight

    sig1 = inspect.signature(evaluate_preflight)
    params1 = list(sig1.parameters.keys())
    assert params1 == [
        "source",
        "n_competitors",
        "today",
        "remaining",
        "reset_day",
        "dept_daily_use",
        "unknown_policy",
        "reserve",
    ]

    sig2 = inspect.signature(evaluate_collect_preflight)
    params2 = list(sig2.parameters.keys())
    assert params2 == [
        "source",
        "n_competitors",
        "today",
        "remaining",
        "reset_day",
        "dept_daily_use",
        "unknown_policy",
        "backlink_sample_limit",
        "auto_selection",
        "top_pages_limit",
        "organic_keywords_limit",
    ]


def test_collect_all_backlinks_parameters_and_ordering() -> None:
    """Verify that during full collection, no all-backlinks call contains offset and ordering is stable."""
    source, transport = _ahrefs("healthy")
    res = _run(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source=source,
    )
    assert res.ok
    assert res.document is not None

    all_bl_calls = [c for c in transport.calls if c["path"].endswith("all-backlinks")]
    assert len(all_bl_calls) >= 1
    for c in all_bl_calls:
        assert "offset" not in c["params"]
        assert c["params"]["aggregation"] == "1_per_domain"
        assert c["params"]["mode"] == "subdomains"
        assert "limit" in c["params"]


def test_collect_requests_only_active_links() -> None:
    """G74 "только активные": the donor sample and the anchors ask for live links.

    A healthy run reads dofollow from the classification rows, so the separate
    dofollow request (a fallback, pinned in test_sources) does not appear here.
    Anchors still send no date (LIVE-ANCHORS-01); exact-G's own history=live is
    pinned in test_sources and test_d01_snapshots.
    """
    source, transport = _ahrefs("healthy")
    res = _run(domain=CLIENT, competitors=list(RIVALS3), source=source)
    assert res.ok

    samples = [c for c in transport.calls if c["path"].endswith("/all-backlinks")]
    assert len(samples) == 1 + len(RIVALS3)
    assert all(c["params"]["history"] == "live" for c in samples)

    anchors = [c for c in transport.calls if c["path"].endswith("/anchors")]
    assert anchors
    assert all(c["params"]["history"] == "live" and "date" not in c["params"] for c in anchors)


def test_concurrent_collect_telemetry_atomic_aggregation() -> None:
    """Verify thread-safe ledger commit and unit aggregation across concurrent workers."""
    class ConcurrentTelemetryTransport:
        supports_concurrent_requests = True

        def __init__(self) -> None:
            self.inner = FakeTransport.for_case("healthy")
            self.lock = Lock()
            self.calls: list[dict[str, Any]] = []

        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            with self.lock:
                self.calls.append({"path": path, "params": kwargs.get("params")})
            resp = self.inner.request(method, path, **kwargs)
            # 77 is deliberately not the 50-unit floor, so a passing test
            # proves the vendor override actually reached the ledger rather
            # than merely reproducing the local model.
            resp.headers["X-Api-Units-Cost-Total-Actual"] = "77"
            resp.headers["X-Api-Units-Cost-Total"] = "77"
            resp.headers["X-Api-Rows"] = "1"
            resp.headers["X-Api-Cache"] = "miss"
            return resp

    transport = ConcurrentTelemetryTransport()
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
    )

    res = _run(
        domain=CLIENT,
        competitors=[f"rival-{i}.example" for i in range(6)],
        source=source,
    )
    assert res.ok
    assert res.document is not None
    assert len(source.ledger) > 0

    # Discriminator: recorded vendor units must actually be present on the
    # ledger and must have overridden the local 50-unit floor model. If
    # header capture or the override were removed this would fail.
    entries_with_vendor_units = [
        entry for entry in source.ledger if dict(entry.headers).get(
            "x-api-units-cost-total-actual"
        ) == 77
    ]
    assert len(entries_with_vendor_units) == len(source.ledger)
    for entry in entries_with_vendor_units:
        assert entry.measured_units == 77
        assert entry.modeled_units != 77
        assert dict(entry.headers).get("x-api-cache") == "miss"

    ledger_sum = sum(entry.measured_units for entry in source.ledger)
    assert source.measured_units == ledger_sum
    assert source.units_consumed == ledger_sum
    assert len(source.ledger) == source.paid_calls
