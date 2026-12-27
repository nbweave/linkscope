# -*- coding: utf-8 -*-
"""F2 falsifier: identity and admission (contract LIVE-DONOR-READS-20261004 s7.2, s7.3, s9 Routes/Identity).

Written before the implementation, from the contract only. Donor reads are a
settings field; with them off every identity is the base's. Every refusal
happens through the run's rejection path before ``resolve_source`` runs.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.__main__ import main as pipeline_main
from linkscope.pipeline.manifest import MANIFEST_NAME, build_run_manifest, settings_descriptor
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.donor_read_fakes import (
    CLIENT,
    DONOR_READS_NAME,
    POLICY_ID,
    RIVALS,
    RecordingTransport,
    canonical,
    SessionRecord,
    fetch_module,
    hook_module,
    install_fake_session,
    install_spy_session,
    live_source,
    pipeline_settings,
    policy_sha,
    sha256_text,
    stable_document,
)
from tests.offline_ahrefs import block_sockets

# Base identities (fff1f4e) of the default-off route; contract s0/s7.2: byte-identical when off.
GOLDEN_DESCRIPTOR_LIVE = "656750201ca500a6b56198f1f218fecf4d7e0d4361ce29bc8381b77c62090450"
GOLDEN_DESCRIPTOR_MIN = "b74bca4e50e76473f3a9d39d67eb7d3bf92217fc2efd1112df7dc1e0dbb84c57"
GOLDEN_MANIFEST_INPUT = "994cfd6bbdc86e0689f450c633cd2babeb542ca528c75b6c08121e2686e81ecb"
GOLDEN_RAW = "1ab4c19a50f9bd0bb597e172daa2e0293bc7056d35221715728ad1ca768f453a"
GOLDEN_CLASSIFIED = "9ff5945dd0df8c6e9c49bae30fe9f4b7a309c96608e5fe5b9f07ee7e9931ba2f"
GOLDEN_CLASSIFIED_RULES_014 = "79f419c8907ab02148a1d30b9d8a5ba59b09a7c10487b2b3643007a63aab2002"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class ResolveSpy:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, build: Any = None) -> None:
        self.calls: list[Any] = []
        self.real = runner_module.resolve_source
        self.build = build
        monkeypatch.setattr(runner_module, "resolve_source", self)

    def __call__(self, source: Any, **kwargs: Any) -> Any:
        self.calls.append(source)
        if self.build is not None and isinstance(source, str) and source in {"ahrefs", "live"}:
            return self.build(**kwargs)
        return self.real(source, **kwargs)


def _run(outdir: Path, *, reads: bool, source: Any = None, **kwargs: Any) -> Any:
    cfg = pipeline_settings(POLICY_ID if reads else None)
    if source is None:
        source = live_source(RecordingTransport(spam_only=True))
    return run_pipeline(CLIENT, list(RIVALS), cfg, outdir=outdir, source=source, run_id="ldr-adm", **kwargs)


def _refused(result: Any, outdir: Path, spy: ResolveSpy, *, absent: tuple[str, ...],
             prior_record: bool = False) -> None:
    assert result.status is ResultStatus.FAILED
    assert result.error, "a refusal names its reason"
    assert spy.calls == [], "refused before resolve_source"
    for name in absent:
        assert not (outdir / name).exists(), f"{name} written by a refused run"
    if not prior_record:
        assert not (outdir / DONOR_READS_NAME).exists()


# ---- 7.2 settings and descriptor ---------------------------------------------------

def test_donor_reads_keeps_original_position_and_default_before_classification_append() -> None:
    # Entire original order at e8fbfbd; authorized additions cannot move any
    # existing positional argument or replace the donor-read default.
    original_order = (
        "geo", "vertical", "currency", "client_budget", "horizon", "monotonicity",
        "k", "gamma", "taxonomy", "domain_ages", "indexed_pages", "site_structure",
        "shares", "potential_threshold", "g_basis", "extra", "page_checker",
        "page_transport", "structure_transport", "rdap_transport", "delivery_level",
        "country_code", "region", "language_code", "priority_pages", "anchor_wishes",
        "excluded_link_types", "backlink_sample_limit", "top_pages_limit",
        "organic_keywords_limit", "client_budget_currency", "client_budget_period",
        "tariff_targets", "achievable_mode", "exact_nonspam_row_budget", "narrative_mode",
        "narrative_handoff", "narrative_response", "donor_reads",
    )
    fields = dataclasses.fields(PipelineSettings)
    names = tuple(field.name for field in fields)
    assert names[:39] == original_order
    assert names[39:] == ("classification_mode", "classification_handoff", "tier_profile")
    assert fields[38].name == "donor_reads" and fields[38].default is None
    assert fields[39].default == "off" and fields[40].default is None and fields[41].default is None
    defaults = PipelineSettings("west", "white")
    assert defaults.donor_reads is None
    arguments = [getattr(defaults, name) for name in original_order]
    arguments[-1] = "synthetic-positional-donor-read-policy"
    positional = PipelineSettings(*arguments)
    assert [getattr(positional, name) for name in original_order] == arguments
    assert positional.donor_reads == "synthetic-positional-donor-read-policy"
    assert positional.classification_mode == "off" and positional.classification_handoff is None


def test_default_off_descriptor_and_manifest_input_are_the_base_identities() -> None:
    """Control (passes on the base and must keep passing): no donor_reads key when off."""
    live = settings_descriptor(pipeline_settings())
    minimal = settings_descriptor(parse_pipeline_settings({"geo": "tier1", "vertical": "standard"}))
    assert "donor_reads" not in live and "donor_reads" not in minimal
    assert sha256_text(live) == GOLDEN_DESCRIPTOR_LIVE
    assert sha256_text(minimal) == GOLDEN_DESCRIPTOR_MIN
    manifest = build_run_manifest(
        domain=CLIENT, competitors=list(RIVALS), source=live_source(RecordingTransport()),
        settings=pipeline_settings(), page_checks=None, reference_mode=False, run_id="ldr-golden",
    )
    assert sha256_text(manifest["input"]) == GOLDEN_MANIFEST_INPUT


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
def test_default_off_raw_and_classified_are_the_base_documents(tmp_path: Path, parallel: bool) -> None:
    """Control (passes on the base and must keep passing)."""
    result = run_pipeline(
        CLIENT, list(RIVALS), pipeline_settings(), outdir=tmp_path,
        source=live_source(RecordingTransport(parallel=parallel)), run_id="ldr-golden",
        stop_after="classify",
    )
    assert result.status is not ResultStatus.FAILED
    assert sha256_text(stable_document(tmp_path / "raw.json")) == GOLDEN_RAW
    classified = stable_document(tmp_path / "classified.json")
    assert sha256_text(classified) == GOLDEN_CLASSIFIED_RULES_014
    # Only the independently authorized rule-version envelope changed in
    # this synthetic corpus; all classifications and evidence stay identical.
    legacy_envelope = json.loads(classified)
    for donor in legacy_envelope["donors"]:
        assert donor["rules_version"] == "0.1.4"
        donor["rules_version"] = "0.1.3"
    assert sha256_text(canonical(legacy_envelope)) == GOLDEN_CLASSIFIED
    manifest = json.loads((tmp_path / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert sha256_text(manifest["input"]) == GOLDEN_MANIFEST_INPUT
    assert not (tmp_path / DONOR_READS_NAME).exists()


def test_descriptor_carries_the_policy_only_when_on() -> None:
    on = settings_descriptor(pipeline_settings(POLICY_ID))
    assert on["donor_reads"] == {"policy_id": POLICY_ID, "policy_sha256": policy_sha()}
    off = settings_descriptor(pipeline_settings())
    assert {k: v for k, v in on.items() if k != "donor_reads"} == off


def test_reads_on_changes_only_the_settings_identity() -> None:
    def manifest(reads: bool) -> dict[str, Any]:
        return build_run_manifest(
            domain=CLIENT, competitors=list(RIVALS), source=live_source(RecordingTransport()),
            settings=pipeline_settings(POLICY_ID if reads else None), page_checks=None,
            reference_mode=False, run_id="ldr-id",
        )

    on, off = manifest(True), manifest(False)
    assert on["hashes"]["settings_sha256"] != off["hashes"]["settings_sha256"]
    for key in ("domain_sha256", "competitors_sha256", "source_sha256", "page_checks_sha256",
                "delivery_level_sha256"):
        assert on["hashes"][key] == off["hashes"][key]
    assert on["input"]["settings"]["donor_reads"]["policy_sha256"] == policy_sha()


# ---- 7.2 CLI: the policy sha must match before any source ---------------------------------

def _cli(outdir: Path, *extra: str) -> list[str]:
    return [
        "--domain=" + CLIENT, "--competitors=" + ",".join(RIVALS), "--outdir=" + str(outdir),
        "--geo=tier1", "--vertical=standard", "--source=ahrefs", "--currency=USD",
        "--country-code=US", "--backlink-sample-limit=100", "--top-pages-limit=25",
        "--organic-keywords-limit=25", "--exact-nonspam-row-budget=10",
        "--preflight-unknown=refuse", "--stop-after=collect", *extra,
    ]


def test_cli_parses_the_policy_and_refuses_a_foreign_sha_before_any_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    good = ResolveSpy(monkeypatch, build=lambda **kw: live_source(RecordingTransport(spam_only=True)))
    code = pipeline_main(_cli(tmp_path / "good", f"--donor-reads={POLICY_ID}",
                              f"--donor-reads-policy-sha256={policy_sha()}"))
    capsys.readouterr()
    assert code == 0 and good.calls == ["ahrefs"]
    manifest = json.loads((tmp_path / "good" / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["input"]["settings"]["donor_reads"] == {"policy_id": POLICY_ID, "policy_sha256": policy_sha()}

    bad = ResolveSpy(monkeypatch, build=lambda **kw: pytest.fail("source built for a foreign policy"))
    try:
        code = pipeline_main(_cli(tmp_path / "bad", f"--donor-reads={POLICY_ID}",
                                  "--donor-reads-policy-sha256=" + "0" * 64))
    except SystemExit as exc:  # a parser refusal is also a refusal before any source
        code = exc.code
    capsys.readouterr()
    assert code not in (0, None) and bad.calls == []
    assert not (tmp_path / "bad" / "raw.json").exists()


# ---- 7.3 refusals: before any source, resolver or socket -------------------------------

@pytest.mark.parametrize("kind", ["fixture", "manual", "fixture_object"])
def test_reads_on_with_a_non_live_source_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    kind: str) -> None:
    spy = ResolveSpy(monkeypatch)
    source: Any = FixtureSource() if kind == "fixture_object" else kind
    result = _run(tmp_path, reads=True, source=source)
    _refused(result, tmp_path, spy, absent=("raw.json",))


def test_reads_on_in_reference_mode_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spy = ResolveSpy(monkeypatch)
    result = _run(tmp_path, reads=True, reference_mode=True)
    _refused(result, tmp_path, spy, absent=("raw.json",))


@pytest.mark.parametrize("module", ["html5lib", "resource"])
def test_reads_on_without_the_parser_or_posix_resource_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str,
) -> None:
    spy = ResolveSpy(monkeypatch)
    monkeypatch.setitem(sys.modules, module, None)  # import fails and find_spec returns None
    result = _run(tmp_path, reads=True)
    _refused(result, tmp_path, spy, absent=("raw.json",))


def _collected_bundle(outdir: Path, *, reads: bool) -> None:
    """A valid bundle through collect only: no session is needed (classify not planned)."""
    result = _run(outdir, reads=reads, stop_after="collect")
    assert result.status is not ResultStatus.FAILED, result.error
    assert (outdir / "raw.json").is_file() and not (outdir / "classified.json").exists()


@pytest.mark.parametrize(
    "plan",
    [
        {"force_from": "classify"},
        {},  # resume: collect reused, classify planned
        {"rebuild_saved": True, "force_from": "classify"},
        {"rebuild_saved": True},  # default rebuild plans classify here: classified.json is absent
    ],
    ids=["force-from-classify", "resume", "rebuild-saved-classify", "rebuild-saved-default"],
)
def test_reads_on_without_a_fresh_collect_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     plan: dict[str, Any]) -> None:
    _collected_bundle(tmp_path, reads=True)
    before = (tmp_path / "raw.json").read_bytes()
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    spy = ResolveSpy(monkeypatch)
    result = _run(tmp_path, reads=True, stop_after="classify", **plan)
    _refused(result, tmp_path, spy, absent=("classified.json",))
    assert record.constructions == []
    assert (tmp_path / "raw.json").read_bytes() == before


def test_reads_on_with_force_from_collect_is_a_fresh_collect_and_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _collected_bundle(tmp_path, reads=True)
    record = SessionRecord()
    install_spy_session(monkeypatch, record)
    spy = ResolveSpy(monkeypatch)
    result = _run(tmp_path, reads=True, stop_after="classify", force_from="collect")
    assert result.status is not ResultStatus.FAILED, result.error
    assert len(spy.calls) == 1 and len(record.constructions) == 1


@pytest.mark.parametrize("first, second", [(True, False), (False, True)], ids=["on-then-off", "off-then-on"])
def test_a_donor_reads_identity_change_is_refused_never_rerun_on_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: bool, second: bool,
) -> None:
    _collected_bundle(tmp_path, reads=first)
    manifest_before = (tmp_path / MANIFEST_NAME).read_bytes()
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    spy = ResolveSpy(monkeypatch)
    result = _run(tmp_path, reads=second, stop_after="classify")
    _refused(result, tmp_path, spy, absent=("classified.json",))
    assert (tmp_path / MANIFEST_NAME).read_bytes() == manifest_before
    assert record.constructions == []


# ---- 9 Routes: reads off / default / fixture / manual / saved never build a fetcher --------

@pytest.mark.parametrize("route", ["live-off", "fixture-default", "manual", "saved"])
def test_routes_without_reads_construct_no_session_fetcher_or_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    fetch = fetch_module()
    hook = hook_module()
    built: list[str] = []
    monkeypatch.setattr(fetch.Fetcher, "__init__", lambda self, *a, **k: built.append("fetcher"))
    monkeypatch.setattr(hook, "bind", lambda *a, **k: built.append("bind"))
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    if route == "live-off":
        result = _run(tmp_path, reads=False, stop_after="classify")
    elif route == "fixture-default":
        result = run_pipeline(CLIENT, list(RIVALS), {"geo": "tier1", "vertical": "standard"},
                              outdir=tmp_path, stop_after="classify")
    elif route == "manual":
        result = run_pipeline(CLIENT, list(RIVALS), {"geo": "tier1", "vertical": "standard"},
                              outdir=tmp_path, source="manual", stop_after="classify")
    else:
        first = run_pipeline(CLIENT, list(RIVALS), {"geo": "tier1", "vertical": "standard"},
                             outdir=tmp_path, stop_after="plan")
        assert first.status is not ResultStatus.FAILED, first.error
        result = run_pipeline(CLIENT, list(RIVALS), {"geo": "tier1", "vertical": "standard"},
                              outdir=tmp_path, rebuild_saved=True)
    assert result.status is not ResultStatus.FAILED or route == "manual", result.error
    assert built == [] and record.constructions == []
    assert not (tmp_path / DONOR_READS_NAME).exists()


# ---- 7.3 / 10 (ruling D): no fresh collect means refusal, except the host report suffix ---------

def _planned_bundle(outdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reads-on bundle through plan (spam-only rows: the real session dispatches nothing)."""
    with monkeypatch.context() as scoped:
        install_spy_session(scoped, SessionRecord())
        result = _run(outdir, reads=True, stop_after="plan")
    assert result.status is not ResultStatus.FAILED, result.error
    for name in ("raw.json", "classified.json", "analysis.json", "plan.json"):
        assert (outdir / name).is_file(), name


@pytest.mark.parametrize(
    "plan, cleared, absent",
    [
        ({}, ("forecast.json", "plan.json"), ("forecast.json",)),  # rerun after a failure at forecast
        ({"force_from": "analyze", "stop_after": "plan"}, (), ()),
        ({"rebuild_saved": True, "force_from": "report"}, (), ("report.xlsx",)),  # not a narrative continuation
    ],
    ids=["rerun-after-forecast-failure", "force-from-analyze", "non-narrative-report-rebuild"],
)
def test_reads_on_plans_without_a_fresh_collect_are_refused_before_any_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any],
    cleared: tuple[str, ...], absent: tuple[str, ...],
) -> None:
    _planned_bundle(tmp_path, monkeypatch)
    for name in cleared:
        (tmp_path / name).unlink()
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.json") if p.name != "run.json"}
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    spy = ResolveSpy(monkeypatch)
    assert DONOR_READS_NAME in before, "the reads-on bundle keeps its record (5.5)"
    result = _run(tmp_path, reads=True, **plan)
    _refused(result, tmp_path, spy, absent=absent, prior_record=True)
    assert record.constructions == []
    assert (tmp_path / DONOR_READS_NAME).read_bytes() == before[DONOR_READS_NAME]
    after = {p.name: p.read_bytes() for p in tmp_path.glob("*.json") if p.name != "run.json"}
    assert {k: v for k, v in after.items() if k in before} == before, "a refusal rewrites no stage"
