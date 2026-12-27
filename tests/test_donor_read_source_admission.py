# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 11.7 (B4, root F5): with donor reads on, a source that is
not provably live is refused before resolve_source and before any source, fetcher or socket. Provably live is a
string named in live_sources() or an instance of a real live adapter class (AhrefsSource; the tests' injected LIVE
source is an AhrefsSource over a fake transport). A claim (`is_live`) is never evidence. Written before the fix.

Offline: block_sockets(); the page Fetcher's constructor is spied and refuses, so even a wrongly admitted run makes no
donor fetch.

Assumptions beyond the rules (listed in the falsifier's report): the refusal is the run's ordinary rejection (status
FAILED with an error, nothing written) as for the 7.3 refusals in test_donor_read_admission.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.donor_read_fakes import (
    CLIENT,
    DONOR_READS_NAME,
    POLICY_ID,
    RIVALS,
    RecordingTransport,
    live_source,
    pipeline_settings,
)
from tests.offline_ahrefs import block_sockets


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class Spies:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from linkscope.pagereads import fetch

        self.resolved: list[Any] = []
        self.fetchers = 0
        real_resolve = runner_module.resolve_source

        def resolve(source: Any, **kwargs: Any) -> Any:
            self.resolved.append(source)
            return real_resolve(source, **kwargs)

        def no_fetcher(*_args: Any, **_kwargs: Any) -> None:
            self.fetchers += 1
            raise AssertionError("a page Fetcher was built for a source that is not provably live")

        monkeypatch.setattr(runner_module, "resolve_source", resolve)
        monkeypatch.setattr(fetch.Fetcher, "__init__", no_fetcher)


class NonLiveSource:
    """Root's F5 recipe: a proxy over FixtureSource that says is_live False."""

    def __init__(self, inner: Any, is_live: bool = False) -> None:
        self._inner, self.is_live = inner, is_live

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ClaimsLiveFixture(FixtureSource):
    """A fixture adapter subclass that merely claims to be live."""

    is_live = True


def _spoofed_fixture() -> FixtureSource:
    source = FixtureSource()
    source.is_live = True  # type: ignore[attr-defined]  # a field to spoof is not a capability
    return source


SOURCES = {
    "proxy_is_live_false": lambda: NonLiveSource(FixtureSource(), is_live=False),
    "proxy_claiming_is_live_true": lambda: NonLiveSource(FixtureSource(), is_live=True),
    "fixture_subclass_claiming_live": ClaimsLiveFixture,
    "fixture_with_is_live_set": _spoofed_fixture,
    "plain_object": object,
    "plain_object_claiming_live": lambda: type("Claim", (), {"is_live": True})(),
}


def _run(outdir: Path, source: Any) -> Any:
    return run_pipeline(CLIENT, list(RIVALS), pipeline_settings(POLICY_ID), outdir=outdir, source=source,
                        run_id="ldr-src", stop_after="classify")


@pytest.mark.parametrize("kind", sorted(SOURCES))
def test_a_source_that_is_not_provably_live_is_refused_before_resolve_source(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    spies = Spies(monkeypatch)
    try:
        result: Any = _run(tmp_path, SOURCES[kind]())
    except Exception as error:  # noqa: BLE001 - a crash is not a refusal; reported as such
        pytest.fail(f"the run raised {type(error).__name__} instead of refusing: {error}")
    assert spies.resolved == [], f"resolve_source reached with {kind}"
    assert spies.fetchers == 0, "a donor fetcher was built"
    assert result.status is ResultStatus.FAILED and result.error, (result.status, result.error)
    assert not (tmp_path / DONOR_READS_NAME).exists()
    assert not (tmp_path / "raw.json").exists()


def test_the_injected_live_adapter_is_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: an AhrefsSource over a fake transport is a live adapter (spam-only rows: nothing is fetched)."""
    spies = Spies(monkeypatch)
    result = _run(tmp_path, live_source(RecordingTransport(spam_only=True)))
    assert result.status is not ResultStatus.FAILED, result.error
    assert len(spies.resolved) == 1 and spies.fetchers == 0
