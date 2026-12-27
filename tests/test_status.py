# -*- coding: utf-8 -*-
"""TZ 12.3 logging and 12.4 status mapping."""

from __future__ import annotations

import json

import pytest

from linkscope.pipeline.diagnostics import (
    DEFAULT_MESSAGES,
    FAILED_OPERATOR_MESSAGE,
    Diagnostic,
    DiagnosticCollector,
    FailureSituation,
    collect,
    generation_passed,
    map_status,
)
from linkscope.pipeline.logging import (
    ALGORITHM_VERSION,
    PIPELINE_MODULES,
    REDACTED,
    RunLog,
    new_run_id,
)
from linkscope.pipeline.status import (
    REQUIRED_RAISE_SITES,
    DiagnosticCode,
    ResultStatus,
)


FAKE_KEY = "fake-ahrefs-key-XYZ-9f3c2b1a0e7d"

WARNING_CODES = tuple(
    code
    for code in DiagnosticCode
    if code
    not in (
        DiagnosticCode.FORECAST_POTENTIAL_ONLY,
        DiagnosticCode.TARIFF_MONOTONICITY_BROKEN,
        DiagnosticCode.NARRATIVE_UNAVAILABLE,
        DiagnosticCode.NARRATIVE_VALIDATION_FAILED,
        DiagnosticCode.NARRATIVE_STALE,
    )
)


def test_every_diagnostic_code_in_required_raise_sites_can_be_constructed() -> None:
    constructed: list[str] = []
    for name in REQUIRED_RAISE_SITES:
        if name not in DiagnosticCode.__members__:
            continue
        item = Diagnostic.construct(name, subject="example.com")
        assert item.code is DiagnosticCode(name)
        assert item.message
        assert item.subject == "example.com"
        constructed.append(name)
    expected = [name for name in REQUIRED_RAISE_SITES if name in DiagnosticCode.__members__]
    assert constructed == expected
    assert expected, "REQUIRED_RAISE_SITES must contain DiagnosticCode members"


def test_all_diagnostic_codes_have_default_message_and_construct() -> None:
    for code in DiagnosticCode:
        item = Diagnostic.construct(code, subject="client.example")
        assert item.code is code
        assert item.message == DEFAULT_MESSAGES[code]
        assert item.subject == "client.example"


def test_required_raise_sites_statuses_are_constructable() -> None:
    assert "FAILED" in REQUIRED_RAISE_SITES
    assert "REQUIRES_REVIEW" in REQUIRED_RAISE_SITES
    assert map_status(failure=FailureSituation.EMPTY_URL) is ResultStatus.FAILED
    assert (
        map_status([DiagnosticCode.FORECAST_POTENTIAL_ONLY])
        is ResultStatus.REQUIRES_REVIEW
    )


def test_unknown_code_is_rejected() -> None:
    with pytest.raises(ValueError):
        Diagnostic.construct("NOT_A_REAL_CODE")


def test_collect_wraps_codes() -> None:
    bag = collect(
        [DiagnosticCode.MISSING_DOMAIN_AGE, "API_PARTIAL_DATA"],
        subject="a.example",
    )
    assert len(bag) == 2
    assert bag[0].code is DiagnosticCode.MISSING_DOMAIN_AGE
    assert bag[1].code is DiagnosticCode.API_PARTIAL_DATA
    assert bag[1].subject == "a.example"


@pytest.mark.parametrize(
    ("codes", "report_built", "monotonicity", "failure", "expected"),
    [
        ((), True, False, None, ResultStatus.SUCCESS),
        (
            (DiagnosticCode.MISSING_DOMAIN_AGE,),
            True,
            False,
            None,
            ResultStatus.SUCCESS_WITH_WARNINGS,
        ),
        (
            (DiagnosticCode.OUTSIDE_CALIBRATION_RANGE,),
            True,
            False,
            None,
            ResultStatus.SUCCESS_WITH_WARNINGS,
        ),
        (
            (DiagnosticCode.API_PARTIAL_DATA, DiagnosticCode.INSUFFICIENT_COMPETITORS),
            True,
            False,
            None,
            ResultStatus.SUCCESS_WITH_WARNINGS,
        ),
        (
            (DiagnosticCode.FORECAST_POTENTIAL_ONLY,),
            True,
            False,
            None,
            ResultStatus.REQUIRES_REVIEW,
        ),
        (
            (DiagnosticCode.TARIFF_MONOTONICITY_BROKEN,),
            True,
            True,
            None,
            ResultStatus.REQUIRES_REVIEW,
        ),
        (
            (DiagnosticCode.TARIFF_MONOTONICITY_BROKEN,),
            True,
            False,
            None,
            ResultStatus.SUCCESS_WITH_WARNINGS,
        ),
        (
            (),
            True,
            False,
            FailureSituation.ZERO_COMPETITOR_MEAN,
            ResultStatus.FAILED,
        ),
        (
            (),
            True,
            False,
            FailureSituation.AHREFS_BUDGET_EXHAUSTED,
            ResultStatus.FAILED,
        ),
        ((), True, False, FailureSituation.EMPTY_URL, ResultStatus.FAILED),
        ((), False, False, None, ResultStatus.FAILED),
        (
            (DiagnosticCode.MISSING_DOMAIN_AGE,),
            False,
            False,
            None,
            ResultStatus.FAILED,
        ),
        (
            (DiagnosticCode.FORECAST_POTENTIAL_ONLY,),
            False,
            False,
            None,
            ResultStatus.FAILED,
        ),
    ],
)
def test_map_status_table(
    codes: tuple[DiagnosticCode, ...],
    report_built: bool,
    monotonicity: bool,
    failure: FailureSituation | None,
    expected: ResultStatus,
) -> None:
    assert (
        map_status(
            codes,
            report_built=report_built,
            monotonicity=monotonicity,
            failure=failure,
        )
        is expected
    )


@pytest.mark.parametrize("code", WARNING_CODES)
def test_each_plain_warning_is_success_with_warnings(code: DiagnosticCode) -> None:
    assert map_status([code]) is ResultStatus.SUCCESS_WITH_WARNINGS
    assert generation_passed([code]) is True


def test_forecast_potential_only_alone_is_passed_generation() -> None:
    bag = collect([DiagnosticCode.FORECAST_POTENTIAL_ONLY])
    assert map_status(bag) is ResultStatus.REQUIRES_REVIEW
    assert generation_passed(bag) is True


def test_forecast_plus_warning_still_passed_generation() -> None:
    bag = collect(
        [
            DiagnosticCode.FORECAST_POTENTIAL_ONLY,
            DiagnosticCode.MISSING_DOMAIN_AGE,
        ]
    )
    assert map_status(bag) is ResultStatus.REQUIRES_REVIEW
    assert generation_passed(bag) is True


def test_forecast_plus_monotonicity_review_fails_generation() -> None:
    bag = collect(
        [
            DiagnosticCode.FORECAST_POTENTIAL_ONLY,
            DiagnosticCode.TARIFF_MONOTONICITY_BROKEN,
        ]
    )
    assert map_status(bag, monotonicity=True) is ResultStatus.REQUIRES_REVIEW
    assert generation_passed(bag, monotonicity=True) is False
    assert generation_passed(bag, monotonicity=False) is True


def test_failure_overrides_review() -> None:
    assert (
        map_status(
            [DiagnosticCode.FORECAST_POTENTIAL_ONLY],
            failure=FailureSituation.ZERO_COMPETITOR_MEAN,
        )
        is ResultStatus.FAILED
    )
    assert (
        generation_passed(
            [DiagnosticCode.FORECAST_POTENTIAL_ONLY],
            failure=FailureSituation.ZERO_COMPETITOR_MEAN,
        )
        is False
    )


def test_collector_collect_and_status() -> None:
    collector = DiagnosticCollector(monotonicity=True)
    collector.raise_code("TARIFF_MIX_DEVIATES", subject="real")
    collector.raise_code(DiagnosticCode.TARIFF_MONOTONICITY_BROKEN)
    bag = collector.collect()
    assert [item.code for item in bag] == [
        DiagnosticCode.TARIFF_MIX_DEVIATES,
        DiagnosticCode.TARIFF_MONOTONICITY_BROKEN,
    ]
    assert collector.status() is ResultStatus.REQUIRES_REVIEW
    assert collector.generation_passed() is False


def test_collector_fail_empty_url() -> None:
    collector = DiagnosticCollector()
    collector.fail("EMPTY_URL")
    assert collector.failure is FailureSituation.EMPTY_URL
    assert collector.report_built is False
    assert collector.status() is ResultStatus.FAILED
    assert collector.generation_passed() is False


def test_failed_operator_message_matches_tz() -> None:
    assert FAILED_OPERATOR_MESSAGE == (
        "Критический сбой, аудит не готов, обратитесь к ИИ-инженеру"
    )


def test_run_id_is_set() -> None:
    log = RunLog()
    assert log.run_id
    assert isinstance(log.run_id, str)
    start = log.module_start("collection")
    assert start["run_id"] == log.run_id
    dumped = json.loads(log.dumps())
    assert dumped["run_id"] == log.run_id
    assert dumped["algorithm_version"] == ALGORITHM_VERSION


def test_run_id_can_be_supplied() -> None:
    given = new_run_id()
    log = RunLog(given)
    assert log.run_id == given


def test_module_start_finish_duration_and_objects() -> None:
    ticks = iter([100.0, 102.5])

    def clock() -> float:
        return next(ticks)

    log = RunLog(clock=clock)
    log.module_start("analysis")
    finish = log.module_finish("analysis", objects_processed=4)
    assert finish["event"] == "module_finish"
    assert finish["module"] == "analysis"
    assert finish["duration_s"] == 2.5
    assert finish["objects_processed"] == 4
    assert finish["algorithm_version"] == ALGORITHM_VERSION


def test_track_module_records_error_text() -> None:
    log = RunLog()
    with pytest.raises(RuntimeError, match="boom"):
        with log.track_module("forecast") as scope:
            scope.objects_processed = 1
            raise RuntimeError("boom")
    finish = log.records()[-1]
    assert finish["event"] == "module_finish"
    assert finish["error"] == "boom"
    assert finish["objects_processed"] == 1


def test_external_call_records_units_without_keys() -> None:
    log = RunLog()
    with log.track_module("collection") as scope:
        log.record_external_call(
            "https://api.ahrefs.com/v3/site-explorer/metrics",
            status_code=200,
            retries=1,
            units=50,
            headers={"Accept": "application/json"},
        )
        scope.objects_processed = 1
    assert log.units_spent == 50
    call = next(item for item in log.records() if item["event"] == "external_call")
    assert call["endpoint"].endswith("/metrics")
    assert call["status_code"] == 200
    assert call["retries"] == 1
    assert call["units"] == 50
    assert call["units_spent"] == 50
    finish = log.records()[-1]
    assert finish["units"] == 50


def test_fake_key_in_header_does_not_land_in_serialized_log() -> None:
    log = RunLog()
    log.record_external_call(
        f"https://api.ahrefs.com/v3/site-explorer/metrics?api_key={FAKE_KEY}",
        status_code=200,
        units=50,
        headers={
            "Authorization": f"Bearer {FAKE_KEY}",
            "AHREFS_API_KEY": FAKE_KEY,
            "X-Debug": f"Bearer {FAKE_KEY}",
        },
        params={"api_key": FAKE_KEY, "target": "example.com"},
        error=f"AHREFS_API_KEY={FAKE_KEY} rejected",
    )
    serialized = log.dumps()
    assert FAKE_KEY not in serialized
    assert f"Bearer {FAKE_KEY}" not in serialized
    payload = json.loads(serialized)
    call = payload["records"][0]
    assert call["headers"]["Authorization"] == REDACTED
    assert call["headers"]["AHREFS_API_KEY"] == REDACTED
    assert FAKE_KEY not in call["headers"]["X-Debug"]
    assert call["params"]["api_key"] == REDACTED
    assert call["params"]["target"] == "example.com"
    assert FAKE_KEY not in call["endpoint"]
    assert FAKE_KEY not in (call["error"] or "")


def test_pipeline_modules_match_section_3_1() -> None:
    assert PIPELINE_MODULES == (
        "collection",
        "classifier",
        "analysis",
        "tariffs",
        "forecast",
        "plan",
        "report",
    )
