# -*- coding: utf-8 -*-
"""Offline characterization of source identity and resume provenance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from linkscope.pipeline.manifest import build_run_manifest, source_descriptor
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.sources.fixture import FixtureSource


CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")


def _settings() -> dict[str, Any]:
    return {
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


def _manifest(source: str) -> dict[str, Any]:
    return build_run_manifest(
        domain=CLIENT,
        competitors=RIVALS3,
        source=source,
        settings=parse_pipeline_settings(_settings()),
        page_checks=None,
        reference_mode=False,
        run_id="characterization",
    )


def test_source_aliases_have_canonical_descriptor_and_fingerprint() -> None:
    """Supported spelling variants stay equivalent without source construction."""
    for aliases in (("", "fixture", "offline"), ("manual", "manual_example"), ("ahrefs", "live")):
        descriptors = [source_descriptor(f"  {alias.upper()}  ") for alias in aliases]
        manifests = [_manifest(f"  {alias.upper()}  ") for alias in aliases]
        assert all(item == descriptors[0] for item in descriptors)
        assert all(item["hashes"]["source_sha256"] == manifests[0]["hashes"]["source_sha256"] for item in manifests)
        assert all(item["fingerprint"] == manifests[0]["fingerprint"] for item in manifests)


class _BombSource(FixtureSource):
    def __init__(self, *, bomb: bool) -> None:
        super().__init__()
        self.bomb = bomb
        self.calls = 0

    def domain_rating(self, target: str, *, on: Any = None) -> Any:  # type: ignore[override]
        self.calls += 1
        if self.bomb:
            raise AssertionError("source was called before manifest validation")
        return super().domain_rating(target, on=on)


def test_page_checks_change_rejects_normal_resume_before_source_and_preserves_artifacts(
    tmp_path: Path,
) -> None:
    first_source = _BombSource(bomb=False)
    baseline_checks = [{"url": "https://client.example/", "status": 200}]
    first = run_pipeline(
        CLIENT,
        RIVALS3,
        _settings(),
        outdir=tmp_path,
        source=first_source,
        page_checks=baseline_checks,
        stop_after="collect",
    )
    assert first.status.value != "failed"
    raw_before = (tmp_path / "raw.json").read_bytes()
    manifest_before = (tmp_path / "run-manifest.json").read_bytes()

    bomb = _BombSource(bomb=True)
    second = run_pipeline(
        CLIENT,
        RIVALS3,
        _settings(),
        outdir=tmp_path,
        source=bomb,
        page_checks=[{"url": "https://client.example/", "status": 503}],
        stop_after="collect",
    )

    assert second.status.name == "FAILED"
    assert "run manifest mismatch" in (second.error or "")
    assert second.ran == ()
    assert bomb.calls == 0
    assert (tmp_path / "raw.json").read_bytes() == raw_before
    assert (tmp_path / "run-manifest.json").read_bytes() == manifest_before
