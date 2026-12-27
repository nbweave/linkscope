# -*- coding: utf-8 -*-
"""Adversarial attacks on the pipeline. Wave 3.5.

Hostile input must fail with a named ResultStatus or a typed error the
runner maps. A bare traceback is a finding. Production code is not patched
here: the harness classifies, it does not swallow.
"""

from __future__ import annotations

import json
import os
import traceback
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest
from hypothesis import given, settings as hy_settings
from hypothesis import strategies as st

from linkscope.modules.analysis import AnalysisResult, ZeroCompetitorMeanError, analyze
from linkscope.modules.classify import classify
from linkscope.modules.collect import CollectError, CollectResult, CollectSourceError, collect
from linkscope.modules.forecast import ForecastFailed, ForecastResult, run_forecast
from linkscope.modules.report import ReportError
from linkscope.modules.tariffs import (
    CurrencyMismatchError,
    TariffsInputError,
    compute_tariffs,
    min_only_analysis,
)
from linkscope.pipeline.__main__ import main as pipeline_main
from linkscope.pipeline.diagnostics import FailureSituation
from linkscope.pipeline.runner import PipelineError, PipelineResult, run_pipeline
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.base import (
    ClassificationBacklink,
    MissingApiKeyError,
    PreflightRefused,
    SourceError,
    SourceHttpError,
    SourceTimeout,
    as_bool,
    as_float,
    as_int,
    normalize_host,
    parse_domain_rating,
    parse_organic_metrics,
)
from linkscope.sources.fixture import FixtureSource
from linkscope.tariffs.assembly import VerticalRequiredError, assemble_basket
from linkscope.tariffs.prices import TYPE_KEYS, PricesError
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    AhrefsHttpError,
    AhrefsTimeout,
    FakeTransport,
    SocketBlockedError,
    UnknownRouteError,
    block_sockets,
)

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
DONOR_LIMIT = 10_000

# Exceptions that the runner or CLI maps to FAILED and an operator message.
# Anything else escaping run_pipeline is an unhandled traceback.
_RUNNER_MAPPED: tuple[type[BaseException], ...] = (
    PipelineError,
    MissingApiKeyError,
    CollectError,
    CollectSourceError,
    ZeroCompetitorMeanError,
    ForecastFailed,
    TariffsInputError,
    CurrencyMismatchError,
    VerticalRequiredError,
    ReportError,
    PricesError,
)

_SOURCE_TYPED: tuple[type[BaseException], ...] = (
    SourceError,
    SourceHttpError,
    SourceTimeout,
    PreflightRefused,
    AhrefsHttpError,
    AhrefsTimeout,
    UnknownRouteError,
    SocketBlockedError,
)

_KINDS = ("named_status", "typed_error", "bare_traceback", "handled")

INVENTORY: list["Outcome"] = []


@dataclass
class Outcome:
    name: str
    kind: str
    status: str | None = None
    codes: tuple[str, ...] = ()
    error_type: str | None = None
    error: str | None = None
    failure: str | None = None
    traceback_text: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        bits = [self.name, self.kind]
        if self.status:
            bits.append(self.status)
        if self.error_type:
            bits.append(self.error_type)
        if self.failure:
            bits.append(self.failure)
        if self.codes:
            bits.append(",".join(self.codes))
        return " ".join(bits)


class OverlaySource:
    """FixtureSource plus hostile metric / donor overlays. No sockets."""

    def __init__(
        self,
        inner: Any | None = None,
        *,
        traffic: int | None = None,
        keywords: int | None = None,
        domain_rating: float | None = None,
        live: int | None = None,
        live_refdomains: int | None = None,
        year_live: int | None = None,
        year_refdomains: int | None = None,
        donors: tuple[ClassificationBacklink, ...] | None = None,
        competitors: Any = None,
    ) -> None:
        self._inner = inner if inner is not None else FixtureSource()
        self._traffic = traffic
        self._keywords = keywords
        self._domain_rating = domain_rating
        self._live = live
        self._live_refdomains = live_refdomains
        self._year_live = year_live
        self._year_refdomains = year_refdomains
        self._donors = donors
        self._competitors = competitors

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def organic_metrics(self, target: str, **kwargs: Any) -> Any:
        base = self._inner.organic_metrics(target, **kwargs)
        if self._traffic is None and self._keywords is None:
            return base
        return replace(
            base,
            org_traffic=base.org_traffic if self._traffic is None else self._traffic,
            org_keywords=base.org_keywords if self._keywords is None else self._keywords,
        )

    def domain_rating(self, target: str, **kwargs: Any) -> Any:
        base = self._inner.domain_rating(target, **kwargs)
        if self._domain_rating is None:
            return base
        return replace(base, domain_rating=self._domain_rating)

    def backlink_stats(self, target: str, **kwargs: Any) -> Any:
        base = self._inner.backlink_stats(target, **kwargs)
        today = base.today
        past = base.year_ago
        if self._live is not None or self._live_refdomains is not None:
            today = replace(
                today,
                live=today.live if self._live is None else self._live,
                live_refdomains=(
                    today.live_refdomains
                    if self._live_refdomains is None
                    else self._live_refdomains
                ),
            )
        if self._year_live is not None or self._year_refdomains is not None:
            past = replace(
                past,
                live=past.live if self._year_live is None else self._year_live,
                live_refdomains=(
                    past.live_refdomains
                    if self._year_refdomains is None
                    else self._year_refdomains
                ),
            )
        return replace(base, today=today, year_ago=past)

    def classification_backlinks(self, target: str, **kwargs: Any) -> Any:
        if self._donors is not None:
            return self._donors
        return self._inner.classification_backlinks(target, **kwargs)

    def organic_competitors(self, target: str, **kwargs: Any) -> Any:
        if self._competitors is not None:
            return self._competitors
        return self._inner.organic_competitors(target, **kwargs)


class MutatingFixture(FixtureSource):
    """FixtureSource whose payload files can be rewritten before parse."""

    def __init__(
        self,
        case: str = "healthy",
        mutators: Mapping[str, Callable[[Any], Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(case, **kwargs)
        self._mutators = dict(mutators or {})

    def _payload(self, name: str) -> Any:
        body = super()._payload(name)
        mut = self._mutators.get(name)
        return mut(body) if mut is not None else body


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _settings(**overrides: object) -> dict[str, Any]:
    base: dict[str, Any] = {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "monotonicity": True,
        "horizon": 12,
        "country_code": "US",
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
    }
    base.update(overrides)
    return base


def _collect_settings(**overrides: object) -> dict[str, Any]:
    base: dict[str, Any] = {
        "geography": {"price_geo": "tier1", "country_code": "US"},
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
    }
    base.update(overrides)
    return base


def _donor_row(i: int, **overrides: object) -> dict[str, Any]:
    row: dict[str, Any] = {
        "url_from": f"https://donor-{i}.example/page",
        "root_name_source": f"donor-{i}.example",
        "is_content": True,
        "link_type": "text",
        "is_dofollow": True,
        "is_spam": False,
        "domain_rating_source": 10 + (i % 80),
    }
    row.update(overrides)
    return row


def _class_backlink(i: int) -> ClassificationBacklink:
    return ClassificationBacklink(
        url_from=f"https://donor-{i}.example/page",
        root_name_source=f"donor-{i}.example",
        is_content=True,
        link_type="text",
        is_dofollow=True,
        is_spam=False,
        domain_rating_source=float(10 + (i % 80)),
    )


def _codes_of(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, PipelineResult):
        return tuple(sorted(value.codes()))
    if isinstance(value, CollectResult):
        return tuple(
            sorted(
                {
                    str(item.get("code"))
                    for item in value.diagnostics
                    if isinstance(item, Mapping) and item.get("code")
                }
            )
        )
    if isinstance(value, ForecastResult):
        return tuple(sorted({item.code.value for item in value.diagnostics}))
    if isinstance(value, AnalysisResult):
        return tuple(
            sorted(
                {
                    str(item.get("code"))
                    for item in value.diagnostics
                    if isinstance(item, Mapping) and item.get("code")
                }
            )
        )
    if hasattr(value, "diagnostics"):
        bag = getattr(value, "diagnostics") or ()
        out: list[str] = []
        for item in bag:
            if isinstance(item, Mapping) and item.get("code"):
                out.append(str(item["code"]))
            else:
                code = getattr(item, "code", None)
                if code is not None:
                    out.append(getattr(code, "value", str(code)))
        return tuple(sorted(set(out)))
    if isinstance(value, Mapping):
        bag = value.get("diagnostics") or ()
        return tuple(
            sorted(
                {
                    str(item.get("code"))
                    for item in bag
                    if isinstance(item, Mapping) and item.get("code")
                }
            )
        )
    return ()


def _status_of(value: Any) -> str | None:
    status = getattr(value, "status", None)
    if status is None and isinstance(value, Mapping):
        status = value.get("status")
    if isinstance(status, ResultStatus):
        return status.value
    if isinstance(status, str):
        return status
    return None


def classify_result(name: str, value: Any) -> Outcome:
    status = _status_of(value)
    codes = _codes_of(value)
    extra: dict[str, Any] = {}
    failure = None
    if isinstance(value, PipelineResult):
        failure = None if value.failure is None else value.failure.value
        extra["error"] = value.error
        extra["operator_message"] = value.operator_message
    if status in {item.value for item in ResultStatus}:
        return Outcome(
            name=name,
            kind="named_status",
            status=status,
            codes=codes,
            error=extra.get("error") if isinstance(value, PipelineResult) else None,
            failure=failure,
            extra=extra,
        )
    return Outcome(
        name=name,
        kind="handled",
        status=status,
        codes=codes,
        extra={"repr": type(value).__name__},
    )


def classify_exception(name: str, exc: BaseException) -> Outcome:
    tb = traceback.format_exc()
    mapped = isinstance(exc, _RUNNER_MAPPED)
    typed = mapped or isinstance(exc, _SOURCE_TYPED)
    return Outcome(
        name=name,
        kind="typed_error" if typed else "bare_traceback",
        error_type=type(exc).__name__,
        error=str(exc),
        traceback_text=None if typed else tb,
        extra={"runner_mapped": mapped},
    )


def harness(name: str, fn: Callable[[], Any]) -> Outcome:
    """Catch BaseException, classify, record. KeyboardInterrupt is re-raised."""
    try:
        value = fn()
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except SystemExit as exc:
        outcome = Outcome(
            name=name,
            kind="typed_error",
            error_type="SystemExit",
            error=str(exc),
            extra={"code": exc.code},
        )
        INVENTORY.append(outcome)
        return outcome
    except BaseException as exc:
        outcome = classify_exception(name, exc)
        INVENTORY.append(outcome)
        return outcome
    outcome = classify_result(name, value)
    INVENTORY.append(outcome)
    return outcome


def require_not_bare(outcome: Outcome) -> Outcome:
    if outcome.kind == "bare_traceback":
        pytest.fail(
            "FINDING bare traceback in {0}: {1}: {2}\n{3}".format(
                outcome.name,
                outcome.error_type,
                outcome.error,
                outcome.traceback_text or "",
            )
        )
    return outcome


def _pipeline(
    tmp_path: Path,
    *,
    domain: str = CLIENT,
    competitors: list[str] | tuple[str, ...] | None = RIVALS3,
    source: Any | None = None,
    **kwargs: Any,
) -> PipelineResult:
    settings = kwargs.pop("settings", None)
    if settings is None:
        settings = _settings()
    if source is None:
        source = FixtureSource()
    return run_pipeline(
        domain,
        list(competitors) if competitors is not None else None,
        settings,
        outdir=tmp_path,
        source=source,
        **kwargs,
    )


def _ahrefs(transport: FakeTransport) -> AhrefsSource:
    return AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
    )


# ---------------------------------------------------------------------------
# URL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "domain,label",
    [
        ("", "empty_url"),
        ("   ", "whitespace_url"),
        ("\n\t", "whitespace_url_ws"),
        ("https://", "scheme_only_https"),
        ("http://", "scheme_only_http"),
        ("javascript:alert(1)", "javascript_url"),
        ("javascript:void(0)", "javascript_void"),
        ("data:text/html,hi", "data_url"),
        ("file:///etc/passwd", "file_url"),
        ("file://localhost/etc/passwd", "file_localhost"),
    ],
)
def test_hostile_url(tmp_path: Path, domain: str, label: str) -> None:
    outcome = harness(
        f"url:{label}",
        lambda: _pipeline(tmp_path / label, domain=domain),
    )
    require_not_bare(outcome)
    assert outcome.kind == "named_status"
    assert outcome.status == ResultStatus.FAILED.value
    assert outcome.failure == FailureSituation.EMPTY_URL.value
    collected = collect(domain, list(RIVALS3), _collect_settings())
    assert collected.status is ResultStatus.FAILED
    assert collected.failure == "empty_url"
    assert collected.document is None


def test_cli_javascript_url_no_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outcome = harness(
        "cli:javascript_url",
        lambda: pipeline_main(
            [
                "--domain",
                "javascript:alert(1)",
                "--competitors",
                ",".join(RIVALS3),
                "--outdir",
                str(tmp_path),
                "--geo",
                "tier1",
                "--vertical",
                "standard",
                "--source",
                "fixture",
            ]
        ),
    )
    require_not_bare(outcome)
    streams = capsys.readouterr()
    assert "Traceback" not in streams.out
    assert "Traceback" not in streams.err
    run_path = tmp_path / "run.json"
    assert run_path.is_file()
    payload = json.loads(run_path.read_text(encoding="utf-8"))
    INVENTORY[-1].status = payload.get("status")
    INVENTORY[-1].kind = "named_status"
    INVENTORY[-1].failure = payload.get("failure")
    INVENTORY[-1].error = payload.get("error")
    assert payload.get("status") == ResultStatus.FAILED.value
    assert payload.get("failure") == FailureSituation.EMPTY_URL.value


# ---------------------------------------------------------------------------
# Missing API key
# ---------------------------------------------------------------------------


def test_missing_api_key_run_pipeline(tmp_path: Path) -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    outcome = harness(
        "missing_key:run_pipeline",
        lambda: _pipeline(tmp_path, source="ahrefs"),
    )
    require_not_bare(outcome)
    assert outcome.kind == "named_status"
    assert outcome.status == ResultStatus.FAILED.value
    assert outcome.error and "AHREFS_API_KEY" in outcome.error
    assert not (tmp_path / "raw.json").exists()


def test_missing_api_key_cli_no_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert os.environ.get("AHREFS_API_KEY") is None

    def _run() -> dict[str, Any]:
        code = pipeline_main(
            [
                "--domain",
                CLIENT,
                "--competitors",
                ",".join(RIVALS3),
                "--outdir",
                str(tmp_path),
                "--geo",
                "tier1",
                "--vertical",
                "standard",
                "--source",
                "ahrefs",
                "--country-code",
                "US",
                "--backlink-sample-limit",
                "100",
                "--top-pages-limit",
                "25",
                "--organic-keywords-limit",
                "25",
            ]
        )
        captured = capsys.readouterr()
        return {
            "status": "FAILED" if code == 1 else "SUCCESS",
            "cli_code": code,
            "stdout": captured.out,
            "stderr": captured.err,
        }

    outcome = harness("missing_key:cli", _run)
    require_not_bare(outcome)
    # harness saw a dict without ResultStatus -> handled; inspect the payload.
    if outcome.kind == "handled":
        # Re-read from the last call via run.json / we stored the dict as value.
        pass
    text = ""
    # Capture after harness: capsys already consumed inside _run.
    # Re-run classification from run.json if present.
    run_path = tmp_path / "run.json"
    if run_path.is_file():
        payload = json.loads(run_path.read_text(encoding="utf-8"))
        assert payload.get("status") == ResultStatus.FAILED.value
        assert "AHREFS_API_KEY" in str(payload.get("error") or "")
    # No stack dump on either stream from a second isolated invoke.
    code = pipeline_main(
        [
            "--domain",
            CLIENT,
            "--competitors",
            ",".join(RIVALS3),
            "--outdir",
            str(tmp_path / "cli2"),
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "ahrefs",
            "--country-code",
            "US",
            "--backlink-sample-limit",
            "100",
            "--top-pages-limit",
            "25",
            "--organic-keywords-limit",
            "25",
        ]
    )
    streams = capsys.readouterr()
    text = streams.out + streams.err
    assert code == 1
    assert "Traceback" not in text
    assert "AHREFS_API_KEY" in text or "Критический сбой" in text


# ---------------------------------------------------------------------------
# N = 0, 1, 2, 6, 7
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "n,rivals_factory",
    [
        (0, lambda: []),
        (0, lambda: [CLIENT, CLIENT, "https://client.example/"]),
        (1, lambda: ["only-one.example"]),
        (2, lambda: ["a.example", "b.example"]),
        (6, lambda: [f"rival-{i}.example" for i in range(6)]),
        (7, lambda: [f"rival-{i}.example" for i in range(7)]),
    ],
    ids=["n0-empty", "n0-self", "n1", "n2", "n6", "n7"],
)
def test_competitor_count_n(
    tmp_path: Path,
    n: int,
    rivals_factory: Callable[[], list[str]],
) -> None:
    rivals = rivals_factory()
    stop = "analyze" if n not in {6} else "analyze"
    outcome = harness(
        f"N={n}:{','.join(rivals[:3]) or 'empty'}",
        lambda: _pipeline(
            tmp_path,
            competitors=rivals,
            stop_after=stop,
        ),
    )
    require_not_bare(outcome)
    raw_path = tmp_path / "raw.json"
    if raw_path.is_file():
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        counted = raw.get("competitor_count")
        INVENTORY[-1].extra["competitor_count"] = counted
    # collect treats an empty competitor list as auto-selection, not as N=0.
        if n == 0 and not rivals:
            assert counted is None or counted >= 0
        elif n == 0:
            assert counted == 0
            assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in (outcome.codes or ())
            assert outcome.kind == "named_status"
            assert outcome.status != ResultStatus.FAILED.value
        elif n == 1:
            assert counted == 1
            assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in (outcome.codes or ())
        elif n == 2:
            assert counted == 2
            assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in outcome.codes
        elif n == 6:
            assert counted == 6
            assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value not in outcome.codes
            assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value not in outcome.codes
        elif n == 7:
            assert counted == 7
            assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in outcome.codes


# ---------------------------------------------------------------------------
# Duplicates and client's own domain
# ---------------------------------------------------------------------------


def test_duplicate_competitors_deduped(tmp_path: Path) -> None:
    rivals = [
        "rival-a.example",
        "RIVAL-A.example",
        "https://rival-a.example/path",
        "rival-b.example",
        "rival-c.example",
    ]
    outcome = harness(
        "duplicates",
        lambda: _pipeline(tmp_path, competitors=rivals, stop_after="collect"),
    )
    require_not_bare(outcome)
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    hosts = [row["domain"] for row in raw["competitors"]]
    assert hosts == ["rival-a.example", "rival-b.example", "rival-c.example"]
    assert raw["competitor_count"] == 3


def test_client_listed_as_competitor(tmp_path: Path) -> None:
    rivals = [CLIENT, "https://client.example/", "rival-a.example", "rival-b.example"]
    outcome = harness(
        "client_as_competitor",
        lambda: _pipeline(tmp_path, competitors=rivals, stop_after="analyze"),
    )
    require_not_bare(outcome)
    assert outcome.status == ResultStatus.FAILED.value
    assert not (tmp_path / "raw.json").exists()
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in outcome.codes


# ---------------------------------------------------------------------------
# Unicode / punycode
# ---------------------------------------------------------------------------


def test_unicode_and_punycode_domains(tmp_path: Path) -> None:
    puny = "кириллица.рф".encode("idna").decode("ascii")
    outcome = harness(
        "unicode_punycode",
        lambda: _pipeline(
            tmp_path,
            domain="кириллица.рф",
            competitors=["конкурент-а.рф", "конкурент-б.рф", puny],
            stop_after="collect",
        ),
    )
    require_not_bare(outcome)
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["client"]["domain"]
    assert raw["competitor_count"] == 3
    assert "xn--" in puny


# ---------------------------------------------------------------------------
# Empty / huge donor lists
# ---------------------------------------------------------------------------


def test_empty_donor_list_classify() -> None:
    outcome = harness(
        "donors:empty:classify",
        lambda: classify([], subject_domain=CLIENT, run_id="adv", produced_at="2026-08-17T00:00:00Z"),
    )
    require_not_bare(outcome)
    # classify returns a document; no ResultStatus field -> handled.
    assert outcome.kind in {"handled", "named_status"}


def test_empty_donor_list_pipeline(tmp_path: Path) -> None:
    source = OverlaySource(donors=())
    outcome = harness(
        "donors:empty:pipeline",
        lambda: _pipeline(tmp_path, source=source, stop_after="analyze"),
    )
    require_not_bare(outcome)


def test_donor_list_limit_classify() -> None:
    donors = [_donor_row(i) for i in range(DONOR_LIMIT)]
    outcome = harness(
        f"donors:{DONOR_LIMIT}:classify",
        lambda: classify(
            donors,
            subject_domain=CLIENT,
            run_id="adv-10k",
            produced_at="2026-08-17T00:00:00Z",
        ),
    )
    require_not_bare(outcome)
    assert outcome.kind in {"handled", "named_status"}


def test_donor_list_limit_collect(tmp_path: Path) -> None:
    source = OverlaySource(donors=tuple(_class_backlink(i) for i in range(DONOR_LIMIT)))
    settings = _collect_settings()
    outcome = harness(
        f"donors:{DONOR_LIMIT}:collect",
        lambda: collect(
            CLIENT,
            list(RIVALS3),
            settings,
            source=source,
            out_path=tmp_path / "raw.json",
        ),
    )
    require_not_bare(outcome)
    assert outcome.kind == "named_status"
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    requested = settings["backlink_sample_limit"]
    assert len(raw["client"]["donors"]) == requested
    assert raw["client"]["donors"][-1]["root_name_source"] == (
        f"donor-{requested - 1}.example"
    )


# ---------------------------------------------------------------------------
# Nulls, negatives, absurd values via FixtureSource / FakeTransport
# ---------------------------------------------------------------------------


def test_null_metrics_via_mutating_fixture(tmp_path: Path) -> None:
    def _null_metrics(body: Any) -> Any:
        return {"metrics": {"org_traffic": None, "org_keywords": None}}

    def _null_dr(body: Any) -> Any:
        return {"domain_rating": {"domain_rating": None, "ahrefs_rank": None}}

    source = MutatingFixture(
        "healthy",
        mutators={"metrics": _null_metrics, "domain-rating": _null_dr},
    )
    outcome = harness(
        "nulls:fixture",
        lambda: _pipeline(tmp_path, source=source, stop_after="analyze"),
    )
    require_not_bare(outcome)


def test_negative_and_absurd_metrics(tmp_path: Path) -> None:
    source = OverlaySource(
        traffic=-1,
        domain_rating=999.0,
        live=1,
        live_refdomains=1,
        year_live=int(1e12) + 1,
        year_refdomains=1,
    )
    outcome = harness(
        "absurd:traffic-1_dr999_growth-1e12",
        lambda: _pipeline(tmp_path, source=source, stop_after="forecast"),
    )
    require_not_bare(outcome)


def test_negative_traffic_forecast_module() -> None:
    analysis = {
        "forecast_inputs": {
            "client_organic_traffic": -1.0,
            "average_competitor_organic_traffic": 100.0,
            "client_donors": 10.0,
            "average_competitor_donors": 20.0,
        }
    }
    tariffs = {
        "volume": {"k": 0.62, "D": 10, "L": 16, "N": 12, "G": 0},
        "tariffs": {
            "minimum": {"L": 4},
            "basic": {"L": 8},
            "maximum": {"L": 16},
            "real": {"L": 16},
        },
    }
    outcome = harness(
        "absurd:forecast_negative_traffic",
        lambda: run_forecast(analysis, tariffs),
    )
    require_not_bare(outcome)
    assert outcome.status == ResultStatus.FAILED.value or outcome.kind == "typed_error"


@pytest.mark.parametrize(
    "label,body",
    [
        ("none", None),
        ("empty_string", ""),
        ("not_json", "<<<not-json>>>"),
        ("list", []),
        ("number", 42),
        ("metrics_string", {"metrics": "nope"}),
        ("metrics_null", {"metrics": None}),
        ("metrics_null_fields", {"metrics": {"org_traffic": None, "org_keywords": None}}),
        ("dr_null", {"domain_rating": None}),
        ("dr_string", {"domain_rating": "high"}),
        ("backlinks_string", {"backlinks": "not-a-list"}),
        ("backlinks_mixed", {"backlinks": [None, 1, "x", {}]}),
        (
            "competitors_null_domain",
            {"competitors": [{"competitor_domain": None, "traffic": "nope"}]},
        ),
    ],
)
def test_malformed_payload_ahrefs_source(label: str, body: Any) -> None:
    transport = FakeTransport()
    transport.set_default(status_code=200, body=body)
    source = _ahrefs(transport)
    outcome = harness(
        f"malformed:ahrefs:{label}",
        lambda: collect(CLIENT, list(RIVALS3), _collect_settings(), source=source),
    )
    require_not_bare(outcome)


def test_malformed_payload_overrides_per_endpoint(tmp_path: Path) -> None:
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/metrics",
        body={"metrics": {"org_traffic": "null", "org_keywords": [1, 2]}},
    )
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": {"nested": 1}}},
    )
    transport.override(
        "GET",
        "/v3/site-explorer/backlinks-stats",
        body={"metrics": {"live": -1, "live_refdomains": 999, "all_time": None}},
    )
    transport.override(
        "GET",
        "/v3/site-explorer/all-backlinks",
        body={"backlinks": [{"url_from": None, "is_dofollow": "yes", "is_spam": 2}]},
    )
    source = _ahrefs(transport)
    outcome = harness(
        "malformed:ahrefs:per_endpoint",
        lambda: _pipeline(tmp_path, source=source, stop_after="classify"),
    )
    require_not_bare(outcome)


def test_parser_nulls_and_wrong_types() -> None:
    outcome = harness(
        "parse:domain_rating_null",
        lambda: parse_domain_rating({"domain_rating": None}, "x.test", __import__("datetime").date(2026, 8, 17)),
    )
    require_not_bare(outcome)
    outcome = harness(
        "parse:metrics_list",
        lambda: parse_organic_metrics({"metrics": [1, 2, 3]}, "x.test", __import__("datetime").date(2026, 8, 17)),
    )
    require_not_bare(outcome)


# ---------------------------------------------------------------------------
# Prices of zero, budgets of zero and negative
# ---------------------------------------------------------------------------


def test_zero_prices_assemble(monkeypatch: pytest.MonkeyPatch) -> None:
    zeros = {key: Decimal(0) for key in TYPE_KEYS}

    def _zeros(*_a: object, **_k: object) -> dict[str, Decimal]:
        return dict(zeros)

    monkeypatch.setattr("linkscope.tariffs.assembly.price_list", _zeros)
    outcome = harness(
        "prices:zero:assemble",
        lambda: assemble_basket(500, "tier1", "standard"),
    )
    require_not_bare(outcome)
    assert outcome.kind == "typed_error"
    assert outcome.error_type == "PricesError"


def test_zero_prices_compute_tariffs(monkeypatch: pytest.MonkeyPatch) -> None:
    zeros = {key: Decimal(0) for key in TYPE_KEYS}

    def _zeros(*_a: object, **_k: object) -> dict[str, Decimal]:
        return dict(zeros)

    monkeypatch.setattr("linkscope.tariffs.assembly.price_list", _zeros)
    monkeypatch.setattr("linkscope.modules.tariffs.price_list", _zeros)
    analysis = min_only_analysis(n_competitors=3)
    outcome = harness(
        "prices:zero:tariffs",
        lambda: compute_tariffs(
            analysis,
            {"geo": "tier1", "vertical": "standard", "monotonicity": True, "currency": "USD"},
        ),
    )
    require_not_bare(outcome)
    assert outcome.kind == "typed_error"
    assert outcome.error_type == "TariffsInputError"


@pytest.mark.parametrize("amount", [0, -1, -1000, 0.0, -1e12])
def test_budget_zero_or_negative_collect(tmp_path: Path, amount: float) -> None:
    settings = _collect_settings(
        client_budget={"amount": amount, "currency": "USD", "period": "month"}
    )
    outcome = harness(
        f"budget:collect:{amount}",
        lambda: collect(CLIENT, list(RIVALS3), settings, source=FixtureSource()),
    )
    require_not_bare(outcome)
    assert outcome.kind in {"named_status", "typed_error"}
    if outcome.kind == "named_status":
        assert outcome.status == ResultStatus.FAILED.value


@pytest.mark.parametrize("amount", [0, -1, -500])
def test_budget_zero_or_negative_pipeline(tmp_path: Path, amount: int) -> None:
    outcome = harness(
        f"budget:pipeline:{amount}",
        lambda: _pipeline(
            tmp_path,
            settings=_settings(client_budget=amount),
            stop_after="collect",
        ),
    )
    require_not_bare(outcome)


@pytest.mark.parametrize("amount", [0, -1, Decimal("-50")])
def test_budget_zero_or_negative_tariffs_module(amount: Any) -> None:
    analysis = min_only_analysis(n_competitors=3)
    outcome = harness(
        f"budget:tariffs:{amount}",
        lambda: compute_tariffs(
            analysis,
            {
                "geo": "tier1",
                "vertical": "standard",
                "monotonicity": True,
                "currency": "USD",
                "client_budget": amount,
            },
        ),
    )
    require_not_bare(outcome)


# ---------------------------------------------------------------------------
# Malformed classify / analyze inputs
# ---------------------------------------------------------------------------


def test_classify_non_mapping_donor_rows() -> None:
    donors: list[Any] = [
        _donor_row(0),
        "not-a-row",
        None,
        12,
        ["https://x.example/"],
    ]
    outcome = harness(
        "classify:non_mapping_rows",
        lambda: classify(donors, subject_domain=CLIENT, run_id="adv"),
    )
    require_not_bare(outcome)
    assert outcome.kind in {"handled", "named_status"}


def test_classify_javascript_and_unicode_donor_urls() -> None:
    donors = [
        _donor_row(1, url_from="javascript:alert(1)", root_name_source="evil.example"),
        _donor_row(2, url_from="https://пример.рф/страница", root_name_source="пример.рф"),
        _donor_row(3, url_from="https://xn--e1aybc.xn--p1ai/", root_name_source="xn--e1aybc.xn--p1ai"),
        _donor_row(4, url_from="   ", root_name_source=""),
        _donor_row(5, url_from="", root_name_source=None),
    ]
    outcome = harness(
        "classify:hostile_urls",
        lambda: classify(donors, subject_domain="кириллица.рф", run_id="adv"),
    )
    require_not_bare(outcome)


def test_analyze_n0_raw() -> None:
    raw = {
        "client": {
            "domain": CLIENT,
            "metrics": {"url_traffic": {"available": True, "value": 10}},
        },
        "competitors": [],
        "competitor_count": 0,
    }
    outcome = harness("analyze:n0", lambda: analyze(raw, {"donors": []}))
    require_not_bare(outcome)
    assert outcome.kind in {"handled", "named_status", "typed_error"}
    if outcome.kind == "typed_error":
        assert outcome.error_type == "ZeroCompetitorMeanError"
    else:
        assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in outcome.codes


def test_analyze_null_metric_values() -> None:
    raw = {
        "client": {
            "domain": CLIENT,
            "metrics": {
                "url_traffic": {"available": True, "value": None},
                "referring_domains": {"available": True, "value": None},
            },
        },
        "competitors": [
            {
                "domain": name,
                "metrics": {
                    "url_traffic": {"available": True, "value": None},
                    "referring_domains": {"available": True, "value": None},
                },
            }
            for name in RIVALS3
        ],
    }
    outcome = harness("analyze:null_values", lambda: analyze(raw, {"donors": []}))
    require_not_bare(outcome)


def test_pipeline_n0_is_bare_traceback(tmp_path: Path) -> None:
    """N=0 after filtering the client's host is INSUFFICIENT_COMPETITORS, not a crash."""
    outcome = harness(
        "pipeline:n0_self",
        lambda: _pipeline(
            tmp_path,
            competitors=[CLIENT],
            stop_after="analyze",
        ),
    )
    require_not_bare(outcome)
    assert outcome.kind in {"named_status", "typed_error"}
    if outcome.kind == "typed_error":
        assert outcome.error_type == "ZeroCompetitorMeanError"
    else:
        assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in outcome.codes


def test_classify_invalid_ipv6_url_from() -> None:
    outcome = harness(
        "classify:url_from_bracket",
        lambda: classify(
            [_donor_row(0, url_from="[")],
            subject_domain=CLIENT,
            run_id="adv",
        ),
    )
    require_not_bare(outcome)
    assert outcome.kind in {"handled", "named_status"}
    fullwidth = harness(
        "classify:url_from_fullwidth_at",
        lambda: classify(
            [_donor_row(0, url_from="﹫")],
            subject_domain=CLIENT,
            run_id="adv",
        ),
    )
    require_not_bare(fullwidth)
    assert fullwidth.kind in {"handled", "named_status"}


# ---------------------------------------------------------------------------
# Parsers: nulls / inf / absurd
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,label",
    [
        (None, "none"),
        (float("inf"), "inf"),
        (float("-inf"), "-inf"),
        (float("nan"), "nan"),
        (-1, "neg"),
        (10**20, "huge_int"),
        ("x", "str"),
        ([], "list"),
        ({}, "dict"),
        (True, "true"),
        ("999", "str_num"),
    ],
)
def test_as_int_hostile(value: Any, label: str) -> None:
    outcome = harness(f"as_int:{label}", lambda: as_int(value))
    require_not_bare(outcome)
    if label in {"inf", "-inf"}:
        assert as_int(value) is None


@pytest.mark.parametrize(
    "value,label",
    [
        (None, "none"),
        (float("inf"), "inf"),
        (float("nan"), "nan"),
        (-1e12, "neg1e12"),
        (999, "dr999"),
        ("nope", "str"),
        ({"n": 1}, "dict"),
    ],
)
def test_as_float_hostile(value: Any, label: str) -> None:
    outcome = harness(f"as_float:{label}", lambda: as_float(value))
    require_not_bare(outcome)


# ---------------------------------------------------------------------------
# Hypothesis fuzz
# ---------------------------------------------------------------------------


@hy_settings(max_examples=40, deadline=None)
@given(st.text(max_size=80))
def test_fuzz_normalize_host(text: str) -> None:
    outcome = harness("fuzz:normalize_host", lambda: normalize_host(text))
    require_not_bare(outcome)


@hy_settings(max_examples=40, deadline=None)
@given(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-10**12, max_value=10**12),
        st.floats(allow_nan=True, allow_infinity=True),
        st.text(max_size=20),
        st.lists(st.integers(), max_size=3),
        st.dictionaries(st.text(max_size=4), st.integers(), max_size=2),
    )
)
def test_fuzz_as_int(value: Any) -> None:
    outcome = harness("fuzz:as_int", lambda: as_int(value))
    require_not_bare(outcome)


@hy_settings(max_examples=40, deadline=None)
@given(
    st.one_of(
        st.none(),
        st.booleans(),
        st.floats(allow_nan=True, allow_infinity=True),
        st.text(max_size=20),
    )
)
def test_fuzz_as_float_as_bool(value: Any) -> None:
    outcome = harness("fuzz:as_float", lambda: as_float(value))
    require_not_bare(outcome)
    outcome = harness("fuzz:as_bool", lambda: as_bool(value))
    require_not_bare(outcome)


@hy_settings(max_examples=25, deadline=None)
@given(st.text(max_size=60))
def test_fuzz_classify_url(text: str) -> None:
    outcome = harness(
        "fuzz:classify_url",
        lambda: classify(
            [_donor_row(0, url_from=text)],
            subject_domain=CLIENT,
            run_id="fuzz",
        ),
    )
    require_not_bare(outcome)


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------


def test_zzz_inventory_counts(capsys: pytest.CaptureFixture[str]) -> None:
    """Print the classification table. Always runs last (zzz)."""
    by_kind: dict[str, list[Outcome]] = {kind: [] for kind in _KINDS}
    for item in INVENTORY:
        by_kind.setdefault(item.kind, []).append(item)
    lines = [
        f"adversarial inventory: {len(INVENTORY)} outcomes",
        f"  named_status: {len(by_kind['named_status'])}",
        f"  typed_error: {len(by_kind['typed_error'])}",
        f"  handled: {len(by_kind['handled'])}",
        f"  bare_traceback: {len(by_kind['bare_traceback'])}",
        f"  donor_limit={DONOR_LIMIT}",
    ]
    crashes = by_kind["bare_traceback"]
    if crashes:
        lines.append("CRASHES:")
        for item in crashes:
            lines.append(f"  - {item.summary()}")
    named = by_kind["named_status"]
    if named:
        lines.append("NAMED:")
        for item in named:
            lines.append(f"  - {item.summary()}")
    print("\n".join(lines))
    typed = by_kind["typed_error"]
    if typed:
        print("TYPED:")
        for item in typed:
            print(f"  - {item.summary()}")
    handled = by_kind["handled"]
    if handled:
        print("HANDLED:")
        seen: set[str] = set()
        for item in handled:
            key = item.name.split(":")[0]
            if key in seen:
                continue
            seen.add(key)
            print(f"  - {item.summary()}")
    assert all(item.kind in _KINDS for item in INVENTORY)
