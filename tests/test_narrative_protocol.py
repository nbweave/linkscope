# -*- coding: utf-8 -*-
"""Handoff protocol: prepare/generate/validate/finalize, clock, host, deadline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from linkscope.narrative.cli import build_parser
from linkscope.narrative.constants import (
    CODE_OWNED_NOT_CLIENT_AGREEMENT,
    CODE_OWNED_RESULT,
    HANDOFF_DIRNAME,
    NARRATIVE_DOCUMENT_VERSION,
    NARRATIVE_NAME,
)
from linkscope.narrative.errors import (
    HostResponseMissing,
    NarrativeDeadlineExceeded,
    NarrativeProviderDisabled,
    StaleNarrativeError,
)
from linkscope.narrative.protocol import (
    finalize_handoff,
    generate_handoff,
    prepare_handoff,
    remaining_deadline,
    validate_handoff,
)
from linkscope.narrative.providers import DisabledLiveProvider, FakeNarrativeProvider
from tests.test_report import make_contracts


def _write_stages(outdir: Path, **kwargs: Any) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3, **kwargs)
    outdir.mkdir(parents=True, exist_ok=True)
    documents = {
        "analysis.json": analysis,
        "tariffs.json": tariffs,
        "forecast.json": forecast,
        "plan.json": plan,
    }
    for name, document in documents.items():
        (outdir / name).write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )


def _write_legacy_start(outdir: Path, started: float = 1000.0, *, invocation_id: str = "a" * 32) -> dict[str, Any]:
    """Explicit historical finite clock; fresh producers retain their v2 default."""
    start = {
        "version": "1.0.0", "invocation_id": invocation_id,
        "started_unix": started, "deadline_unix": started + 300.0,
    }
    (outdir / "run-start.json").write_text(json.dumps(start), encoding="utf-8")
    return start


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_cli_help_lists_four_commands() -> None:
    text = build_parser().format_help()
    for command in ("prepare", "generate", "validate", "finalize"):
        assert command in text


def test_fake_prepare_generate_validate_finalize(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = outdir / HANDOFF_DIRNAME
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock(1000))
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    validate_handoff(handoff, clock=_Clock(1002))
    path = finalize_handoff(outdir, handoff, clock=_Clock(1003))
    assert path == outdir / NARRATIVE_NAME
    assert (handoff / NARRATIVE_NAME).is_file()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["document_version"] == NARRATIVE_DOCUMENT_VERSION
    assert document["run_id"] == "test"
    assert document["provider"] == "fake"
    assert document["model"] == "fake-v1"
    assert CODE_OWNED_RESULT in document["blocks"]["risk"]
    assert CODE_OWNED_NOT_CLIENT_AGREEMENT in document["blocks"]["risk"]
    assert set(document["blocks"]) == {
        "resume",
        "budget",
        "gap",
        "risk",
        "recommendations",
    }


def test_prepare_clock_not_reset_on_second_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    _write_legacy_start(outdir)
    clock = _Clock(1000.0)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=clock)
    clock.now = 2500.0
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=clock)
    identity = json.loads((handoff / "identity.json").read_text(encoding="utf-8"))
    assert identity["started_unix"] == 1000.0
    assert identity["deadline_unix"] == 1300.0
    assert identity["duration_seconds"] == 300


def test_stale_run_id_on_second_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock())
    with pytest.raises(StaleNarrativeError, match="run_id"):
        prepare_handoff(outdir, handoff, run_id="other", provider="fake", run_started_unix=1000.0, clock=_Clock())


def test_stale_prompt_identity_on_second_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock())
    identity_path = handoff / "identity.json"
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    identity["prompt_sha256"] = "0" * 64
    identity_path.write_text(json.dumps(identity), encoding="utf-8")
    with pytest.raises(StaleNarrativeError, match="prompt_sha256"):
        prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock())


def test_host_missing_response(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="host", run_started_unix=1000.0, clock=_Clock())
    with pytest.raises(HostResponseMissing, match="response.json"):
        generate_handoff(handoff, provider="host", clock=_Clock(1001))


def test_deadline_rejection_via_injected_clock(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    _write_legacy_start(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock(1000))
    identity = json.loads((handoff / "identity.json").read_text(encoding="utf-8"))
    assert remaining_deadline(identity, now=1400.0) == 0.0
    with pytest.raises(NarrativeDeadlineExceeded):
        generate_handoff(handoff, provider="fake", clock=_Clock(1400))
    assert not (handoff / "response.json").exists()


def test_late_provider_is_not_accepted(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock(1000))
    with pytest.raises(NarrativeDeadlineExceeded):
        generate_handoff(
            handoff,
            provider=FakeNarrativeProvider(late=True),
            clock=_Clock(1001),
        )
    assert not (handoff / "response.json").exists()


def test_disabled_live_provider_names_unresolved_decision() -> None:
    provider = DisabledLiveProvider()
    with pytest.raises(NarrativeProviderDisabled, match="offline mode"):
        provider.generate({}, {})


def test_generate_disabled_provider_fails_closed(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock())
    with pytest.raises(NarrativeProviderDisabled, match="offline mode"):
        generate_handoff(handoff, provider="disabled", clock=_Clock(1001))


def test_finalize_writes_narrative_json_not_xlsx(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    xlsx = outdir / "report.xlsx"
    xlsx.write_bytes(b"sealed-xlsx")
    prepare_handoff(outdir, handoff, run_id="test", provider="fake", run_started_unix=1000.0, clock=_Clock())
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    finalize_handoff(outdir, handoff, clock=_Clock(1003))
    assert xlsx.read_bytes() == b"sealed-xlsx"
    assert (handoff / "narrative.json").is_file()
    assert list(outdir.glob("*.xlsx")) == [xlsx]
    assert not (outdir / "narrative.xlsx").exists()
