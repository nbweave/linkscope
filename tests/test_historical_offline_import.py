# -*- coding: utf-8 -*-
"""Positive integration tests for historical offline import and recomputation."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

from linkscope.pipeline.historical_import import (
    prepare_historical_import,
    recompute_imported_collection,
    settings_from_historical_raw,
    sha256_file,
    validate_historical_inputs,
)
from linkscope.pipeline.io import load_json
from linkscope.pipeline.manifest import MANIFEST_NAME, verify_stored_manifest_identity
from linkscope.pipeline.report_binding import is_valid_bound_report
from linkscope.pipeline.runner import ResultStatus, run_pipeline
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

_TARGETS = {
    "starter": Decimal("500.00"), "standard": Decimal("550.00"), "growth": Decimal("600.00"), "scale": Decimal("638.50"),
}


@pytest.fixture
def synthetic_collection(tmp_path: Path) -> Path:
    """Generate a clean, schema-valid synthetic collection bundle."""
    source_dir = tmp_path / "source_collection"
    source_dir.mkdir()
    res = run_pipeline(
        domain="client.example",
        competitors=["rival-1.example", "rival-2.example", "rival-3.example"],
        geo="tier1",
        vertical="standard",
        country_code="US",
        source=FixtureSource(),
        stop_after="classify",
        outdir=source_dir,
    )
    assert res.status is not ResultStatus.FAILED
    assert (source_dir / "raw.json").is_file()
    assert (source_dir / "classified.json").is_file()
    # Clean out intermediate manifests/locks from source collection
    (source_dir / MANIFEST_NAME).unlink(missing_ok=True)
    return source_dir


def test_import_and_recompute_with_exact_targets(
    synthetic_collection: Path, tmp_path: Path
) -> None:
    """Import synthetic collection and recompute through bound report with exact targets."""
    target_outdir = tmp_path / "run_outdir"

    with block_sockets():
        data = validate_historical_inputs(synthetic_collection)
        assert data.domain == "client.example"
        assert len(data.competitors) == 3

        prepare_historical_import(
            data,
            target_outdir,
            tariff_targets=_TARGETS,
        )

        manifest = load_json(target_outdir / MANIFEST_NAME)
        assert verify_stored_manifest_identity(manifest)
        assert manifest["run_mode"] == "client"
        assert "imported_provenance" in manifest
        assert manifest["imported_provenance"]["raw_sha256"] == data.raw_sha256

        result = recompute_imported_collection(
            target_outdir,
            tariff_targets=_TARGETS,
        )

        assert result.status is not ResultStatus.FAILED
        assert "collect" not in result.ran
        assert "analyze" in result.ran
        assert "tariffs" in result.ran
        assert "report" in result.ran

        report_path = target_outdir / "report.xlsx"
        assert report_path.is_file()
        assert (target_outdir / "report-binding.json").is_file()
        assert is_valid_bound_report(report_path)

        tariffs = load_json(target_outdir / "tariffs.json")
        assert tariffs["target_mapping"]["mode"] == "operator_exact"
        assert tariffs["target_mapping"]["complete"] is True


def test_import_without_tariff_targets_runs_as_demo_proposal(
    synthetic_collection: Path, tmp_path: Path
) -> None:
    """Without operator tariff targets, tariffs recompute in competitor_proposal mode."""
    target_outdir = tmp_path / "proposal_outdir"

    with block_sockets():
        data = validate_historical_inputs(synthetic_collection)
        prepare_historical_import(
            data,
            target_outdir,
            tariff_targets=None,
        )

        result = recompute_imported_collection(
            target_outdir,
            tariff_targets=None,
        )

        assert result.status is not ResultStatus.FAILED
        assert "collect" not in result.ran
        assert "analyze" in result.ran

        tariffs = load_json(target_outdir / "tariffs.json")
        assert tariffs["target_mapping"]["mode"] == "competitor_proposal"
        assert tariffs["target_mapping"]["complete"] is False

        report_path = target_outdir / "report.xlsx"
        assert report_path.is_file()
        assert (target_outdir / "report-binding.json").is_file()
        assert is_valid_bound_report(report_path)


def test_rebuild_saved_explicit_classify_reclassifies_without_deleting(
    synthetic_collection: Path, tmp_path: Path
) -> None:
    """--force-from classify under rebuild-saved reruns classify on valid files."""
    target_outdir = tmp_path / "reclassify_outdir"
    source_classified = synthetic_collection / "classified.json"
    source_hash = sha256_file(source_classified)

    with block_sockets():
        data = validate_historical_inputs(synthetic_collection)
        prepare_historical_import(data, target_outdir, tariff_targets=_TARGETS)
        imported_hash = sha256_file(target_outdir / "classified.json")
        imported_provenance = load_json(target_outdir / MANIFEST_NAME)["imported_provenance"]

        default = recompute_imported_collection(
            target_outdir,
            tariff_targets=_TARGETS,
            stop_after="analyze",
        )
        assert default.status is not ResultStatus.FAILED
        assert "collect" not in default.ran
        assert "classify" not in default.ran
        assert "classify" in default.skipped
        assert sha256_file(target_outdir / "classified.json") == imported_hash
        assert (
            load_json(target_outdir / MANIFEST_NAME)["imported_provenance"]["classified_sha256"]
            == imported_provenance["classified_sha256"]
        )

        with mock.patch(
            "linkscope.pipeline.runner.resolve_source",
            side_effect=AssertionError("resolve_source called"),
        ), mock.patch(
            "linkscope.sources.ahrefs.AhrefsSource.__init__",
            side_effect=AssertionError("AhrefsSource constructed"),
        ):
            reclassified = recompute_imported_collection(
                target_outdir,
                tariff_targets=_TARGETS,
                force_from="classify",
                stop_after="analyze",
            )

        assert reclassified.status is not ResultStatus.FAILED
        assert "collect" not in reclassified.ran
        assert "classify" in reclassified.ran
        assert "analyze" in reclassified.ran
        rebuilt_hash = sha256_file(target_outdir / "classified.json")
        assert rebuilt_hash != imported_hash
        manifest = load_json(target_outdir / MANIFEST_NAME)
        assert manifest["imported_provenance"]["classified_sha256"] == imported_provenance["classified_sha256"]
        assert manifest["imported_provenance"]["classified_sha256"] != rebuilt_hash
        assert sha256_file(source_classified) == source_hash

        refused = run_pipeline(
            domain=data.domain,
            competitors=data.competitors,
            settings=settings_from_historical_raw(
                data.settings_dict, tariff_targets=_TARGETS
            ),
            source="ahrefs",
            rebuild_saved=True,
            force_from="collect",
            outdir=target_outdir,
        )
        assert refused.status is ResultStatus.FAILED
        assert "cannot start at collect" in (refused.error or "")
        assert "classify" in (refused.error or "")


def test_settings_from_historical_raw_preserves_excluded_link_types() -> None:
    cfg = settings_from_historical_raw(
        {
            "geography": {"price_geo": "tier1", "country_code": "US"},
            "vertical": "standard",
            "excluded_link_types": ["articles"],
            "anchor_wishes": ["brand"],
        }
    )
    assert list(cfg.excluded_link_types or ()) == ["articles"]
    assert list(cfg.anchor_wishes or ()) == ["brand"]
