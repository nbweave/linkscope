# -*- coding: utf-8 -*-
"""SA-01: delivery disposition and client-artifact withholding.

Every SA-01 truth-table row returns ``report_path is None``, so an assertion on
``report_path`` alone cannot tell a correctly firing condition from a blanket
withhold. Each test therefore pins the exact ``withheld_reasons`` tuple in the
canonical registry order, plus the provisional path.

Sockets stay blocked, AHREFS_API_KEY is deleted, no live transport is built and
no live source call is made. Production modules are never patched.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import pytest

from linkscope.pipeline.__main__ import build_parser, main
from linkscope.pipeline.delivery import (
    DEFAULT_DELIVERY_LEVEL,
    DELIVERY_LEVELS,
    WITHHOLDING_REASON_ORDER,
    ArtifactDisposition,
    classify_source_provenance,
    effective_delivery_level,
    evaluate_artifact_disposition,
    normalize_delivery_level,
    resolve_disposition_paths,
)
from linkscope.pipeline.diagnostics import map_status
from linkscope.pipeline.manifest import build_run_manifest, settings_descriptor
from linkscope.pipeline.runner import (
    STAGE_ORDER,
    PipelineError,
    PipelineResult,
    run_pipeline,
)
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.base import MissingApiKeyError
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

pytestmark = pytest.mark.e2e

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
_UNSET = object()


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Opt-in socket guard, exactly as test_pipeline.py and test_boundaries.py."""
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class QuietFixtureSubclass(FixtureSource):
    """A FixtureSource subclass: provenance must still classify as fixture."""


class NarrowBombSource(FixtureSource):
    """Narrow bomb: only a real data method explodes.

    A blanket ``__getattr__`` mock is a broken instrument here, because
    ``source_descriptor`` legitimately introspects ``case`` / ``_plan`` /
    ``_raw`` for provenance fingerprinting before the manifest is compared.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def domain_rating(self, target: str, *, on: Any = None) -> Any:  # type: ignore[override]
        self.calls += 1
        raise AssertionError("source was called before the delivery gate")


class InjectedSource:
    """Duck-typed non-FixtureSource delegate, so provenance is 'injected'.

    ``linkscope.collect.inputs.resolve_source`` accepts any object exposing
    ``domain_rating`` and ``backlink_stats``. Delegation keeps the run real
    while the class stays outside the FixtureSource hierarchy. ``bomb=True``
    turns only the first paid metric into a failure, so ``calls == 0`` proves a
    rejection happened before any source call.
    """

    def __init__(self, *, bomb: bool = False) -> None:
        self._inner = FixtureSource()
        self._bomb = bomb
        self.calls = 0

    def domain_rating(self, target: str, *, on: Any = None) -> Any:
        self.calls += 1
        if self._bomb:
            raise AssertionError("source was called before the delivery gate")
        return self._inner.domain_rating(target, on=on)

    def __getattr__(self, name: str) -> Any:
        try:
            inner = self.__dict__["_inner"]
        except KeyError as exc:  # pragma: no cover - defensive
            raise AttributeError(name) from exc
        return getattr(inner, name)


def _settings(**overrides: object) -> dict:
    base: dict = {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "monotonicity": True,
        "horizon": 12,
        "country_code": "US",
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "tariff_targets": {
            "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
        },
    }
    base.update(overrides)
    return base


def _run(
    outdir: Path,
    *,
    domain: str = CLIENT,
    competitors: Sequence[str] | None = RIVALS3,
    source: Any = _UNSET,
    delivery_level: str | None = None,
    settings: Any = None,
    **kwargs: Any,
) -> PipelineResult:
    if settings is None:
        settings = _settings()
    if source is _UNSET:
        source = FixtureSource()
    if delivery_level is not None:
        kwargs["delivery_level"] = delivery_level
    return run_pipeline(
        domain,
        list(competitors) if competitors is not None else None,
        settings,
        outdir=outdir,
        source=source,
        **kwargs,
    )


def _summary(outdir: Path) -> dict:
    return json.loads((outdir / "run.json").read_text(encoding="utf-8"))


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _argv(outdir: Path, *, domain: str = CLIENT, source: str = "fixture") -> list[str]:
    return [
        "--domain",
        domain,
        "--competitors",
        ",".join(RIVALS3),
        "--outdir",
        str(outdir),
        "--geo",
        "tier1",
        "--vertical",
        "standard",
        "--source",
        source,
    ]


def _cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict]:
    code = main(argv)
    captured = capsys.readouterr().out
    lines = [line for line in captured.splitlines() if line.startswith("{")]
    assert lines, f"CLI printed no JSON payload: {captured!r}"
    return code, json.loads(lines[-1])


def _delivery_keys(payload: Any) -> set[str]:
    """Every mapping key anywhere in `payload` that mentions delivery policy."""
    found: set[str] = set()
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if isinstance(key, str) and "delivery" in key.lower():
                found.add(key)
            found |= _delivery_keys(value)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            found |= _delivery_keys(item)
    return found


def _source_form(name: str) -> Any:
    forms: dict[str, Any] = {
        "library_default": None,
        "empty_string": "",
        "fixture_alias": "fixture",
        "offline_alias": "offline",
        "fixture_instance": FixtureSource(),
        "fixture_subclass": QuietFixtureSubclass(),
        "manual": "manual",
        "manual_example": "manual_example",
        "client-gaming": "client-gaming",
    }
    return forms[name]


# ---------------------------------------------------------------------------
# fixture-default
# ---------------------------------------------------------------------------


def test_fixture_default_run_is_demo_and_withholds_report(tmp_path: Path) -> None:
    """An omitted delivery level resolves to demo and never authorizes delivery."""
    result = _run(tmp_path)
    workbook = tmp_path / "report.xlsx"

    assert DEFAULT_DELIVERY_LEVEL == "demo"
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.generation_passed is True
    assert workbook.is_file()
    assert result.delivery_level == "demo"
    assert result.report_path is None
    assert result.provisional_report_path == workbook
    assert result.withheld_reasons == ("DEMO_ONLY",)


# ---------------------------------------------------------------------------
# fixture-cannot-promote
# ---------------------------------------------------------------------------


def test_fixture_and_manual_forms_cannot_be_promoted(tmp_path: Path) -> None:
    """No fixture, offline or manual form reaches a client path at any level.

    The manual aliases fail at the tariffs stage (non-spam G unavailable),
    so their disposition is RUN_FAILED rather than DEMO_ONLY.
    """
    cases = (
        ("library_default", ("DEMO_ONLY",), True),
        ("empty_string", ("DEMO_ONLY",), True),
        ("fixture_alias", ("DEMO_ONLY",), True),
        ("offline_alias", ("DEMO_ONLY",), True),
        ("fixture_instance", ("DEMO_ONLY",), True),
        ("fixture_subclass", ("DEMO_ONLY",), True),
        ("manual", ("RUN_FAILED",), False),
        ("manual_example", ("RUN_FAILED",), False),
    )
    for form, reasons, builds_workbook in cases:
        for requested in ("offline_handoff", "acceptance"):
            outdir = tmp_path / f"{form}-{requested}"
            result = _run(
                outdir,
                source=_source_form(form),
                delivery_level=requested,
            )
            label = f"{form}/{requested}"
            assert result.delivery_level == "demo", label
            assert result.report_path is None, label
            assert result.withheld_reasons == reasons, label
            if builds_workbook:
                assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS, label
                assert result.provisional_report_path == outdir / "report.xlsx", label
                assert (outdir / "report.xlsx").is_file(), label
            else:
                assert result.status is ResultStatus.FAILED, label
                assert result.provisional_report_path is None, label
            assert _summary(outdir)["delivery_level"] == "demo", label
            assert _summary(outdir)["withheld_reasons"] == list(reasons), label


# ---------------------------------------------------------------------------
# demo-status-matrix
# ---------------------------------------------------------------------------


def test_demo_status_matrix_never_exposes_report(tmp_path: Path) -> None:
    """Demo withholds across every source form and every non-failed status."""
    workbook = tmp_path / "matrix" / "report.xlsx"
    matrix = (
        (ResultStatus.SUCCESS, "fixture", ("DEMO_ONLY",)),
        (ResultStatus.SUCCESS_WITH_WARNINGS, "fixture", ("DEMO_ONLY",)),
        (ResultStatus.REQUIRES_REVIEW, "fixture", ("DEMO_ONLY", "REQUIRES_REVIEW")),
        (ResultStatus.SUCCESS, "named", ("DEMO_ONLY",)),
        (ResultStatus.SUCCESS_WITH_WARNINGS, "named", ("DEMO_ONLY",)),
        (ResultStatus.REQUIRES_REVIEW, "named", ("DEMO_ONLY", "REQUIRES_REVIEW")),
        (
            ResultStatus.SUCCESS,
            "injected",
            ("DEMO_ONLY", "SOURCE_PROVENANCE_UNVERIFIED"),
        ),
        (
            ResultStatus.SUCCESS_WITH_WARNINGS,
            "injected",
            ("DEMO_ONLY", "SOURCE_PROVENANCE_UNVERIFIED"),
        ),
        (
            ResultStatus.REQUIRES_REVIEW,
            "injected",
            ("DEMO_ONLY", "SOURCE_PROVENANCE_UNVERIFIED", "REQUIRES_REVIEW"),
        ),
    )
    for status, provenance, reasons in matrix:
        disposition = evaluate_artifact_disposition(
            status=status,
            requested_level="demo",
            source_provenance=provenance,
            workbook_path=workbook,
            workbook_available=True,
        )
        label = f"{status.value}/{provenance}"
        assert disposition.delivery_level == "demo", label
        assert disposition.report_path is None, label
        # A caller-provided path is never exposed without the SA-09 structural
        # and provenance binding, even at demo level.
        assert disposition.provisional_report_path is None, label
        assert disposition.withheld_reasons == reasons, label

    # The named forms are classified as strings only: nothing is constructed
    # and no source call is made for them anywhere in this file.
    assert classify_source_provenance("ahrefs") == "named"
    assert classify_source_provenance("live") == "named"

    fixture_run = _run(tmp_path / "fixture")
    assert fixture_run.delivery_level == "demo"
    assert fixture_run.report_path is None
    assert fixture_run.withheld_reasons == ("DEMO_ONLY",)

    injected = InjectedSource()
    injected_run = _run(tmp_path / "injected", source=injected, delivery_level="demo")
    assert injected.calls > 0
    assert injected_run.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert injected_run.delivery_level == "demo"
    assert injected_run.report_path is None
    assert injected_run.provisional_report_path == tmp_path / "injected" / "report.xlsx"
    assert injected_run.withheld_reasons == (
        "DEMO_ONLY",
        "SOURCE_PROVENANCE_UNVERIFIED",
    )

    review = _run(
        tmp_path / "review",
        source=InjectedSource(),
        settings=_settings(potential_threshold=0.01),
        narrative_mode="host",
    )
    # A missing local host response is a maintained review blocker; the
    # v3 potential threshold alone is now only a forecast warning.
    assert DiagnosticCode.NARRATIVE_UNAVAILABLE.value in review.codes()
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in review.codes()
    assert review.status is ResultStatus.REQUIRES_REVIEW
    assert review.delivery_level == "demo"
    assert review.report_path is None
    assert review.withheld_reasons == (
        "DEMO_ONLY",
        "SOURCE_PROVENANCE_UNVERIFIED",
        "REQUIRES_REVIEW",
    )


# ---------------------------------------------------------------------------
# offline-blocker
# ---------------------------------------------------------------------------


def test_offline_handoff_blocker_withholds_without_changing_status(
    tmp_path: Path,
) -> None:
    """A review blocker withholds the client path and leaves ResultStatus alone."""
    handoff_dir = tmp_path / "handoff"
    source = InjectedSource()
    handoff = _run(
        handoff_dir,
        source=source,
        settings=_settings(potential_threshold=0.01),
        delivery_level="offline_handoff",
        narrative_mode="host",
    )

    assert source.calls > 0
    assert handoff.status is ResultStatus.REQUIRES_REVIEW
    assert DiagnosticCode.NARRATIVE_UNAVAILABLE.value in handoff.codes()
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in handoff.codes()
    assert DiagnosticCode.FORECAST_POTENTIAL_ONLY.value not in handoff.codes()
    # Unlike historical potential-only, unavailable requested narrative has
    # never qualified for the special passed-generation review exception.
    assert handoff.generation_passed is False
    assert handoff.delivery_level == "offline_handoff"
    assert handoff.report_path is None
    assert handoff.provisional_report_path == handoff_dir / "report.xlsx"
    assert (handoff_dir / "report.xlsx").is_file()
    assert handoff.withheld_reasons == (
        "SOURCE_PROVENANCE_UNVERIFIED",
        "REQUIRES_REVIEW",
        "SOURCE_ALIGNMENT_INCOMPLETE",
    )

    # The identical run at demo keeps the identical status: the delivery level
    # moves only the disposition.
    demo_dir = tmp_path / "demo"
    demo = _run(
        demo_dir,
        source=InjectedSource(),
        settings=_settings(potential_threshold=0.01),
        delivery_level="demo",
        narrative_mode="host",
    )
    assert demo.status is handoff.status
    assert demo.generation_passed == handoff.generation_passed
    assert demo.delivery_level == "demo"
    assert demo.report_path is None
    assert demo.withheld_reasons == (
        "DEMO_ONLY",
        "SOURCE_PROVENANCE_UNVERIFIED",
        "REQUIRES_REVIEW",
    )

    # A named source has no provenance blocker, and the level blocker remains.
    named = evaluate_artifact_disposition(
        status=ResultStatus.REQUIRES_REVIEW,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=handoff_dir / "report.xlsx",
        workbook_available=True,
    )
    assert named.report_path is None
    assert named.withheld_reasons == ("REQUIRES_REVIEW", "SOURCE_ALIGNMENT_INCOMPLETE")


# ---------------------------------------------------------------------------
# acceptance-evidence
# ---------------------------------------------------------------------------


def test_acceptance_intent_without_evidence_is_withheld(tmp_path: Path) -> None:
    """Acceptance intent is never self-authorizing in SA-01."""
    outdir = tmp_path / "acceptance"
    source = InjectedSource()
    result = _run(outdir, source=source, delivery_level="acceptance")

    assert source.calls > 0
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.delivery_level == "acceptance"
    assert result.report_path is None
    assert result.provisional_report_path == outdir / "report.xlsx"
    assert result.withheld_reasons == (
        "SOURCE_PROVENANCE_UNVERIFIED",
        "SOURCE_ALIGNMENT_INCOMPLETE",
        "ACCEPTANCE_EVIDENCE_UNVERIFIED",
    )
    assert _summary(outdir)["report"] is None
    assert _summary(outdir)["withheld_reasons"] == list(result.withheld_reasons)

    # Even a clean named-source SUCCESS keeps both acceptance blockers.
    named = evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="acceptance",
        source_provenance="named",
        workbook_path=outdir / "report.xlsx",
        workbook_available=True,
    )
    assert named.delivery_level == "acceptance"
    assert named.report_path is None
    assert named.provisional_report_path == outdir / "report.xlsx"
    assert named.withheld_reasons == (
        "SOURCE_ALIGNMENT_INCOMPLETE",
        "ACCEPTANCE_EVIDENCE_UNVERIFIED",
    )


# ---------------------------------------------------------------------------
# resume-no-promotion
# ---------------------------------------------------------------------------


def test_resume_does_not_promote_cached_workbook(tmp_path: Path) -> None:
    """A cached workbook stays provisional when the run is resumed at any intent."""
    first = _run(tmp_path)
    workbook = tmp_path / "report.xlsx"
    digest = _digest(workbook)
    assert first.report_path is None
    assert first.provisional_report_path == workbook

    second = _run(tmp_path, delivery_level="acceptance")

    assert second.ran == ()
    assert set(second.skipped) == set(STAGE_ORDER)
    assert second.status is ResultStatus.SUCCESS_WITH_WARNINGS
    # A fixture run can never be promoted, so the effective level - and thus
    # the manifest identity - is unchanged and resume is still accepted.
    assert second.delivery_level == "demo"
    assert second.report_path is None
    assert second.provisional_report_path == workbook
    assert second.withheld_reasons == ("DEMO_ONLY",)
    assert _digest(workbook) == digest
    assert _summary(tmp_path)["report"] is None
    assert _summary(tmp_path)["provisional_report"] == str(workbook)


# ---------------------------------------------------------------------------
# status-contract
# ---------------------------------------------------------------------------


def test_result_status_vocabulary_and_mapping_unchanged(tmp_path: Path) -> None:
    """SA-01 adds no status and does not repurpose generation_passed."""
    assert [member.value for member in ResultStatus] == [
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
        "REQUIRES_REVIEW",
        "FAILED",
    ]
    assert len(ResultStatus) == 4
    assert map_status([], report_built=True) is ResultStatus.SUCCESS
    assert map_status(["NOT_MEASURED"], report_built=True) is (
        ResultStatus.SUCCESS_WITH_WARNINGS
    )
    assert map_status(
        [DiagnosticCode.FORECAST_POTENTIAL_ONLY], report_built=True
    ) is ResultStatus.REQUIRES_REVIEW
    assert map_status([], report_built=False) is ResultStatus.FAILED

    assert DELIVERY_LEVELS == ("demo", "offline_handoff", "acceptance")
    assert WITHHOLDING_REASON_ORDER == (
        "RUN_FAILED",
        "DEMO_ONLY",
        "SOURCE_PROVENANCE_UNVERIFIED",
        "REQUIRES_REVIEW",
        "SOURCE_ALIGNMENT_INCOMPLETE",
        "ACCEPTANCE_EVIDENCE_UNVERIFIED",
    )

    # Status is not delivery permission: a passing generation is still withheld.
    result = _run(tmp_path)
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.generation_passed is True
    assert result.report_path is None
    assert result.withheld_reasons == ("DEMO_ONLY",)


# ---------------------------------------------------------------------------
# cli-shape
# ---------------------------------------------------------------------------


def test_cli_distinguishes_report_from_provisional(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI payload carries the disposition and never relabels the provisional."""
    parser = build_parser()
    assert parser.parse_args(_argv(tmp_path / "parse")).delivery_level is None
    promoted = parser.parse_args(
        _argv(tmp_path / "parse") + ["--delivery-level", "acceptance"]
    )
    assert promoted.delivery_level == "acceptance"
    with pytest.raises(SystemExit):
        parser.parse_args(_argv(tmp_path / "parse") + ["--delivery-level", "prod"])

    default_dir = tmp_path / "default"
    code, payload = _cli(capsys, _argv(default_dir))
    workbook = default_dir / "report.xlsx"

    assert code == 0
    assert workbook.is_file()
    for key in ("report", "provisional_report", "delivery_level", "withheld_reasons"):
        assert key in payload, sorted(payload)
    assert payload["status"] == "SUCCESS_WITH_WARNINGS"
    assert payload["generation_passed"] is True
    assert payload["report"] is None
    assert payload["provisional_report"] == str(workbook)
    assert payload["report"] != payload["provisional_report"]
    assert payload["delivery_level"] == "demo"
    assert payload["withheld_reasons"] == ["DEMO_ONLY"]

    promoted_dir = tmp_path / "promoted"
    code2, payload2 = _cli(
        capsys, _argv(promoted_dir) + ["--delivery-level", "acceptance"]
    )
    assert code2 == 0
    assert payload2["delivery_level"] == "demo"
    assert payload2["report"] is None
    assert payload2["provisional_report"] == str(promoted_dir / "report.xlsx")
    assert payload2["withheld_reasons"] == ["DEMO_ONLY"]


# ---------------------------------------------------------------------------
# run-summary-shape
# ---------------------------------------------------------------------------


def test_run_summary_matches_result_disposition(tmp_path: Path) -> None:
    """run.json repeats the four disposition fields; paths.report stays inventory."""
    built = tmp_path / "built"
    result = _run(built)
    summary = _summary(built)
    workbook = built / "report.xlsx"

    for key in ("report", "provisional_report", "delivery_level", "withheld_reasons"):
        assert key in summary, sorted(summary)
    assert summary["report"] is None
    assert result.report_path is None
    assert summary["provisional_report"] == str(workbook)
    assert summary["provisional_report"] == str(result.provisional_report_path)
    assert summary["delivery_level"] == result.delivery_level == "demo"
    assert summary["withheld_reasons"] == list(result.withheld_reasons) == ["DEMO_ONLY"]

    # paths.report is stage inventory, never delivery authorization.
    assert summary["paths"]["report"] == str(workbook)
    assert summary["paths"]["report"] != summary["report"]

    # It is emitted even when no workbook was ever produced.
    empty = tmp_path / "empty"
    failed = _run(empty, domain="")
    empty_summary = _summary(empty)
    assert failed.status is ResultStatus.FAILED
    assert empty_summary["paths"]["report"] == str(empty / "report.xlsx")
    assert not (empty / "report.xlsx").exists()
    assert empty_summary["report"] is None
    assert empty_summary["provisional_report"] is None
    assert empty_summary["withheld_reasons"] == ["RUN_FAILED"]
    assert empty_summary["delivery_level"] == "demo"


# ---------------------------------------------------------------------------
# failed-stale-report
# ---------------------------------------------------------------------------


def test_failed_run_hides_stale_report(tmp_path: Path) -> None:
    """FAILED exposes neither path even when a valid workbook is on disk."""
    seeded = _run(tmp_path)
    workbook = tmp_path / "report.xlsx"
    digest = _digest(workbook)
    assert seeded.provisional_report_path == workbook

    for label, kwargs in (
        ("empty-url", {"domain": ""}),
        ("rejected-resume", {"domain": "other.example"}),
    ):
        failed = _run(tmp_path, **kwargs)
        assert failed.status is ResultStatus.FAILED, label
        assert failed.report_path is None, label
        assert failed.provisional_report_path is None, label
        assert failed.withheld_reasons == ("RUN_FAILED",), label
        summary = _summary(tmp_path)
        assert summary["report"] is None, label
        assert summary["provisional_report"] is None, label
        assert summary["withheld_reasons"] == ["RUN_FAILED"], label
        # The physical artifact legitimately survives; only exposure is denied.
        assert workbook.is_file(), label
        assert _digest(workbook) == digest, label

    assert "run manifest mismatch" in str(_run(tmp_path, domain="other.example").error)

    # The boundary itself withholds both paths on FAILED even when a valid
    # workbook is handed to it, which is the state a stale report.xlsx creates.
    for level, provenance, effective in (
        ("acceptance", "injected", "acceptance"),
        ("offline_handoff", "fixture", "demo"),
    ):
        stale = evaluate_artifact_disposition(
            status=ResultStatus.FAILED,
            requested_level=level,
            source_provenance=provenance,
            workbook_path=workbook,
            workbook_available=True,
        )
        assert stale.delivery_level == effective, level
        assert stale.report_path is None, level
        assert stale.provisional_report_path is None, level
        assert stale.withheld_reasons == ("RUN_FAILED",), level


# ---------------------------------------------------------------------------
# invalid-level
# ---------------------------------------------------------------------------


def test_invalid_delivery_level_is_rejected_before_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad level fails closed in all three input forms, before any source work."""
    assert normalize_delivery_level(None) == DEFAULT_DELIVERY_LEVEL
    assert normalize_delivery_level("  Acceptance ") == "acceptance"
    for bad in ("prod", "", "offline", 7, 3.5, object()):
        with pytest.raises(PipelineError):
            normalize_delivery_level(bad)
    with pytest.raises(PipelineError) as unit_exc:
        normalize_delivery_level("prod")
    message = str(unit_exc.value)
    assert "prod" in message
    for level in DELIVERY_LEVELS:
        assert level in message

    # 1. Settings mapping.
    mapping_dir = tmp_path / "mapping"
    mapping_bomb = NarrowBombSource()
    with pytest.raises(PipelineError) as mapping_exc:
        _run(
            mapping_dir,
            source=mapping_bomb,
            settings=_settings(delivery_level="prod"),
        )
    assert "prod" in str(mapping_exc.value)
    assert mapping_bomb.calls == 0
    assert not (mapping_dir / "raw.json").exists()
    assert not (mapping_dir / "run-manifest.json").exists()
    assert not (mapping_dir / "run.json").exists()

    # 2. Already-constructed PipelineSettings instance.
    instance_dir = tmp_path / "instance"
    instance_bomb = NarrowBombSource()
    cfg = PipelineSettings(geo="tier1", vertical="standard", delivery_level="prod")
    with pytest.raises(PipelineError) as instance_exc:
        _run(instance_dir, source=instance_bomb, settings=cfg)
    assert "prod" in str(instance_exc.value)
    assert instance_bomb.calls == 0
    assert not (instance_dir / "run-manifest.json").exists()

    # The common tail validates every parse branch.
    with pytest.raises(PipelineError):
        parse_pipeline_settings(cfg)
    with pytest.raises(PipelineError):
        parse_pipeline_settings(_settings(delivery_level="prod"))
    assert parse_pipeline_settings(_settings()).delivery_level == DEFAULT_DELIVERY_LEVEL
    assert (
        parse_pipeline_settings(_settings(delivery_level="acceptance")).delivery_level
        == "acceptance"
    )

    # 3. Explicit keyword. A named source whose credential is absent proves the
    # ordering without any network: the delivery level is rejected first.
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    named_dir = tmp_path / "named"
    with pytest.raises(PipelineError) as named_exc:
        _run(named_dir, source="ahrefs", delivery_level="prod")
    assert not isinstance(named_exc.value, MissingApiKeyError)
    assert "prod" in str(named_exc.value)
    assert not (named_dir / "run-manifest.json").exists()
    assert not (named_dir / "run.json").exists()

    # 4. CLI.
    cli_dir = tmp_path / "cli"
    with pytest.raises(SystemExit) as cli_exc:
        main(_argv(cli_dir) + ["--delivery-level", "prod"])
    assert cli_exc.value.code == 2
    assert not (cli_dir / "run.json").exists()
    assert not (cli_dir / "raw.json").exists()


# ---------------------------------------------------------------------------
# resume-intent
# ---------------------------------------------------------------------------


def test_changing_non_fixture_intent_rejects_resume_before_source(
    tmp_path: Path,
) -> None:
    """Intent belongs to the resume fingerprint, not to the source contract."""
    seed = InjectedSource()
    first = _run(
        tmp_path,
        source=seed,
        delivery_level="offline_handoff",
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED
    assert seed.calls > 0
    raw_before = (tmp_path / "raw.json").read_bytes()

    bomb = InjectedSource(bomb=True)
    second = _run(
        tmp_path,
        source=bomb,
        delivery_level="acceptance",
        stop_after="collect",
        force_from="collect",
    )

    assert second.status is ResultStatus.FAILED
    assert "run manifest mismatch" in str(second.error)
    assert second.ran == ()
    assert bomb.calls == 0
    assert second.report_path is None
    assert second.provisional_report_path is None
    assert second.withheld_reasons == ("RUN_FAILED",)
    assert (tmp_path / "raw.json").read_bytes() == raw_before

    # The unchanged intent still resumes: the level is what invalidated it.
    again = _run(
        tmp_path,
        source=InjectedSource(),
        delivery_level="offline_handoff",
        stop_after="collect",
    )
    assert again.status is not ResultStatus.FAILED

    # The manifest carries the intent; raw/source inputs do not.
    cfg = parse_pipeline_settings(_settings(delivery_level="acceptance"))
    assert cfg.delivery_level == "acceptance"
    assert _delivery_keys(cfg.collect_mapping()) == set()
    assert _delivery_keys(cfg.tariff_mapping()) == set()
    assert _delivery_keys(settings_descriptor(cfg)["collect"]) == set()
    assert _delivery_keys(settings_descriptor(cfg)) == set()
    assert "delivery_level" not in cfg.extra
    assert _delivery_keys(json.loads((tmp_path / "raw.json").read_text("utf-8"))) == set()

    base = dict(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source=seed,
        settings=parse_pipeline_settings(_settings()),
        page_checks=None,
        reference_mode=False,
        run_id="sa01-intent",
    )
    handoff_manifest = build_run_manifest(**base, delivery_level="offline_handoff")
    acceptance_manifest = build_run_manifest(**base, delivery_level="acceptance")
    defaulted_manifest = build_run_manifest(**base)

    assert (
        handoff_manifest["hashes"]["delivery_level_sha256"]
        != acceptance_manifest["hashes"]["delivery_level_sha256"]
    )
    assert handoff_manifest["fingerprint"] != acceptance_manifest["fingerprint"]
    assert handoff_manifest["input"]["delivery_level"] == "offline_handoff"
    assert acceptance_manifest["input"]["delivery_level"] == "acceptance"
    assert defaulted_manifest["input"]["delivery_level"] == DEFAULT_DELIVERY_LEVEL
    for manifest in (handoff_manifest, acceptance_manifest, defaulted_manifest):
        assert manifest["client_output_eligible"] is False
        # Structural compatibility is metadata only and never delivery
        # authority; report_path/run.json remain the authoritative boundary.
        assert manifest["client_schema_compatible"] is True
    assert _delivery_keys(handoff_manifest["input"]["source"]) == set()
    assert _delivery_keys(handoff_manifest["input"]["settings"]) == set()


# ---------------------------------------------------------------------------
# reason-order
# ---------------------------------------------------------------------------


def test_reason_order_is_canonical_in_every_surface(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each applicable reason appears once, in registry order, on every surface."""
    expected = (
        "SOURCE_PROVENANCE_UNVERIFIED",
        "REQUIRES_REVIEW",
        "SOURCE_ALIGNMENT_INCOMPLETE",
        "ACCEPTANCE_EVIDENCE_UNVERIFIED",
    )
    outdir = tmp_path / "review-acceptance"
    result = _run(
        outdir,
        source=InjectedSource(),
        settings=_settings(potential_threshold=0.01),
        delivery_level="acceptance",
        narrative_mode="host",
    )

    assert DiagnosticCode.NARRATIVE_UNAVAILABLE.value in result.codes()
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in result.codes()
    assert result.status is ResultStatus.REQUIRES_REVIEW
    assert result.delivery_level == "acceptance"
    assert result.report_path is None
    assert result.provisional_report_path == outdir / "report.xlsx"
    assert result.withheld_reasons == expected
    assert len(set(result.withheld_reasons)) == len(result.withheld_reasons)
    positions = [WITHHOLDING_REASON_ORDER.index(item) for item in result.withheld_reasons]
    assert positions == sorted(positions)

    summary = _summary(outdir)
    assert summary["withheld_reasons"] == list(expected)
    assert summary["report"] is None
    assert summary["provisional_report"] == str(outdir / "report.xlsx")
    assert summary["delivery_level"] == "acceptance"

    disposition = evaluate_artifact_disposition(
        status=ResultStatus.REQUIRES_REVIEW,
        requested_level="acceptance",
        source_provenance="injected",
        workbook_path=outdir / "report.xlsx",
        workbook_available=True,
    )
    assert disposition.withheld_reasons == expected

    # Exercise the CLI serializer with the exact same result.  The CLI cannot
    # construct an injected source itself, so invoking the live source path
    # would test credentials/networking rather than this serialization
    # boundary.
    cli_dir = tmp_path / "cli"
    monkeypatch.setattr(
        "linkscope.pipeline.__main__.run_pipeline", lambda *args, **kwargs: result
    )
    code, payload = _cli(capsys, _argv(cli_dir) + ["--delivery-level", "acceptance"])
    assert code == 0
    assert payload["withheld_reasons"] == list(expected)
    assert payload["report"] is None
    assert payload["provisional_report"] == str(outdir / "report.xlsx")
    assert payload["delivery_level"] == "acceptance"
    cli_positions = [
        WITHHOLDING_REASON_ORDER.index(item) for item in payload["withheld_reasons"]
    ]
    assert cli_positions == sorted(cli_positions)
    assert len(set(payload["withheld_reasons"])) == len(payload["withheld_reasons"])


# ---------------------------------------------------------------------------
# injected-source-provenance
# ---------------------------------------------------------------------------


def test_injected_source_provenance_blocks_promotion(tmp_path: Path) -> None:
    """An injected source keeps its own blocker at every requested level."""
    assert classify_source_provenance(None) == "fixture"
    for alias in ("", "fixture", "offline", "manual", "manual_example"):
        assert classify_source_provenance(alias) == "fixture", alias
    for alias in ("ahrefs", "live", "totally-unknown"):
        assert classify_source_provenance(alias) == "named", alias
    assert classify_source_provenance(FixtureSource()) == "fixture"
    assert classify_source_provenance(QuietFixtureSubclass()) == "fixture"
    assert classify_source_provenance(InjectedSource()) == "injected"

    assert effective_delivery_level("acceptance", "fixture") == "demo"
    assert effective_delivery_level("offline_handoff", "fixture") == "demo"
    assert effective_delivery_level("acceptance", "injected") == "acceptance"
    assert effective_delivery_level("offline_handoff", "named") == "offline_handoff"

    cases = (
        (
            "offline_handoff",
            ("SOURCE_PROVENANCE_UNVERIFIED", "SOURCE_ALIGNMENT_INCOMPLETE"),
        ),
        (
            "acceptance",
            (
                "SOURCE_PROVENANCE_UNVERIFIED",
                "SOURCE_ALIGNMENT_INCOMPLETE",
                "ACCEPTANCE_EVIDENCE_UNVERIFIED",
            ),
        ),
    )
    for level, reasons in cases:
        outdir = tmp_path / level
        source = InjectedSource()
        result = _run(outdir, source=source, delivery_level=level)
        assert source.calls > 0, level
        assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS, level
        assert result.delivery_level == level, level
        assert result.report_path is None, level
        assert result.provisional_report_path == outdir / "report.xlsx", level
        assert result.withheld_reasons == reasons, level
        assert _summary(outdir)["withheld_reasons"] == list(reasons), level

    disposition = evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="injected",
        workbook_path=tmp_path / "offline_handoff" / "report.xlsx",
        workbook_available=False,
    )
    assert isinstance(disposition, ArtifactDisposition)
    assert dataclasses.is_dataclass(disposition)
    assert disposition.report_path is None
    assert disposition.provisional_report_path is None
    assert disposition.withheld_reasons == (
        "SOURCE_PROVENANCE_UNVERIFIED",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        disposition.delivery_level = "demo"  # type: ignore[misc]


def test_disposition_boundary_fails_closed_and_derives_the_client_path() -> None:
    """Pin the two rules that no truth-table row can observe on its own.

    Every SA-01 row yields at least one withholding reason, so report_path is
    always None end to end. That hides two regressions: a boundary that grants
    delivery for a level outside the closed vocabulary, and a report_path
    hardcoded to None instead of derived from the reasons. Both are pinned
    here directly.
    """
    workbook = Path("/tmp/sa01-derivation/report.xlsx")

    # Fail closed: an out-of-vocabulary level must never fall through to a
    # deliverable path just because no blocker happens to match it.
    for bogus in ("future_verified_level", "", "DEMO ONLY", "acceptance_v2"):
        with pytest.raises(PipelineError):
            evaluate_artifact_disposition(
                status=ResultStatus.SUCCESS,
                requested_level=bogus,
                source_provenance="named",
                workbook_path=workbook,
                workbook_available=True,
            )

    # Derivation: no reason plus an available workbook is the only state that
    # grants the client path. This is unreachable through the SA-01 rows and
    # would otherwise go unguarded.
    assert resolve_disposition_paths((), workbook, True) == (workbook, None)
    assert resolve_disposition_paths((), workbook, False) == (None, None)
    assert resolve_disposition_paths(("DEMO_ONLY",), workbook, True) == (
        None,
        workbook,
    )
    assert resolve_disposition_paths(("RUN_FAILED",), workbook, False) == (
        None,
        None,
    )
