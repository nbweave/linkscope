# -*- coding: utf-8 -*-
"""Negative boundary tests for LinkScope historical offline import.

Locks all negative boundaries and invariants required for safe historical reuse:
1. Socket and DNS guard: Network access (socket.socket, create_connection, getaddrinfo)
   is hard-blocked by active audit hooks and block_sockets guard.
2. Source construction tripwire: Neither resolve_source() nor AhrefsSource() is ever
   called during offline import or saved rebuild.
3. Input integrity / hash checks: If raw.json or classified.json bytes are altered or
   hashes mismatch expected values, import fails immediately.
4. Structural / evidence validation: Missing client domain, missing competitors list,
   or competitor count outside [3, 6] is rejected.
5. Refusal to overwrite: Importing to a non-empty outdir with existing files fails.
6. Tariff authority: Offline rebuild without explicit operator tariff targets does
   not silently invent targets or promote proposal mode to operator_exact.

Uses purely synthetic test fixtures (client.example, rival-*.example). Never uses
customer data or live networks.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

from linkscope.modules.tariffs import compute_tariffs
from linkscope.narrative.protocol import prepare_handoff
from linkscope.pipeline.historical_import import (
    ImportOutdirCollisionError,
    InputHashMismatchError,
    InputSchemaValidationError,
    InputStructuralError,
    _deny_network,
    prepare_historical_import,
    recompute_imported_collection,
    settings_from_historical_raw,
    sha256_file,
    validate_historical_inputs,
)
from linkscope.pipeline.io import is_valid_stage_json, load_json, write_json_atomic
from linkscope.pipeline.manifest import (
    MANIFEST_NAME,
    ManifestMismatchError,
    build_run_manifest,
    ensure_run_manifest,
    seal_report_binding_checkpoint,
)
from linkscope.pipeline.report_binding import REPORT_BINDING_NAME, capture_report_basis
from linkscope.pipeline.runner import (
    PipelineResult,
    _OutdirBusyError,
    _claim_outdir_writer,
    _output_valid,
    run_pipeline,
)
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline.tariff_delivery import (
    cached_tariffs_match_settings,
    operator_target_mapping_ready,
    provisional_tariffs_reuse_allowed,
)
from linkscope.sources.fixture import FixtureSource
from linkscope.tariffs.engine import _target_mapping
from linkscope.tariffs.settings import parse_settings as parse_tariff_settings
from tests.offline_ahrefs import SocketBlockedError, block_sockets

_REPO_ROOT = Path(__file__).resolve().parents[1]
_RAW_SCHEMA_PATH = _REPO_ROOT / "design" / "schemas" / "raw.schema.json"
_CLASSIFIED_SCHEMA_PATH = _REPO_ROOT / "design" / "schemas" / "classified.schema.json"

SYNTHETIC_CLIENT = "client.example"
SYNTHETIC_RIVALS = ["rival-1.example", "rival-2.example", "rival-3.example"]


@pytest.fixture(autouse=True)
def _enforce_offline_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure no live credentials exist and sockets stay blocked for all tests."""
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


@pytest.fixture
def synthetic_collection_dir(tmp_path: Path) -> Path:
    """Generate a clean, valid synthetic collection bundle in a temporary directory."""
    bundle_dir = tmp_path / "synthetic_bundle"
    res: PipelineResult = run_pipeline(
        domain=SYNTHETIC_CLIENT,
        competitors=SYNTHETIC_RIVALS,
        geo="tier1",
        vertical="standard",
        country_code="US",
        source=FixtureSource(),
        stop_after="classify",
        outdir=bundle_dir,
    )
    assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    assert (bundle_dir / "raw.json").is_file()
    assert (bundle_dir / "classified.json").is_file()
    return bundle_dir


# ==============================================================================
# 1. Socket and DNS guard
# ==============================================================================


class TestSocketAndDnsGuard:
    """Prove that network access is hard-blocked by an active audit hook and block_sockets."""

    def test_block_sockets_rejects_socket_construction(self) -> None:
        with block_sockets():
            with pytest.raises(SocketBlockedError, match="Network access is forbidden"):
                socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    def test_block_sockets_rejects_create_connection(self) -> None:
        with block_sockets():
            with pytest.raises(SocketBlockedError, match="Network access is forbidden"):
                socket.create_connection(("192.0.2.1", 80))

    def test_block_sockets_rejects_create_server(self) -> None:
        with block_sockets():
            with pytest.raises(SocketBlockedError, match="Network access is forbidden"):
                socket.create_server(("192.0.2.1", 80))

    @pytest.mark.parametrize(
        "network_event",
        [
            "socket.bind",
            "socket.connect",
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.getnameinfo",
            "socket.sendmsg",
            "socket.sendto",
        ],
    )
    def test_deny_network_hook_blocks_all_network_audit_events(
        self, network_event: str
    ) -> None:
        with pytest.raises(RuntimeError, match="Offline test guard blocked"):
            _deny_network(network_event, ())

    def test_deny_network_permits_non_network_audit_events(self) -> None:
        # Non-network events like open or compile must not be blocked
        _deny_network("open", ())
        _deny_network("compile", ())
        _deny_network("import", ())

    def test_active_audit_hook_in_subprocess_blocks_getaddrinfo_and_connect(self) -> None:
        """Prove that Python runtime audit hook actively intercepts DNS and connection attempts."""
        probe_code = """
import sys
import socket
from linkscope.pipeline.historical_import import _deny_network

sys.addaudithook(_deny_network)

# 1. Test getaddrinfo blockage
try:
    socket.getaddrinfo("client.example", 80)
    sys.exit(101)  # failed to block getaddrinfo
except RuntimeError as exc:
    if "Offline test guard blocked socket.getaddrinfo" not in str(exc):
        sys.exit(102)

# 2. Test connect blockage
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect(("192.0.2.1", 80))
    sys.exit(201)  # failed to block connect
except RuntimeError as exc:
    if "Offline test guard blocked socket.connect" not in str(exc):
        sys.exit(202)

print("ALL_AUDIT_EVENTS_BLOCKED_OK")
sys.exit(0)
"""
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT),
        )
        assert proc.returncode == 0, f"Subprocess failed with code {proc.returncode}: {proc.stderr}"
        assert "ALL_AUDIT_EVENTS_BLOCKED_OK" in proc.stdout


# ==============================================================================
# 2. Source construction tripwire
# ==============================================================================


class TestSourceConstructionTripwire:
    """Prove that resolve_source() or AhrefsSource() is NEVER called during offline import or saved rebuild."""

    def test_saved_rebuild_never_calls_resolve_source_or_ahrefs_source(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        rebuild_dir = tmp_path / "rebuild_out"

        raw_hash = sha256_file(synthetic_collection_dir / "raw.json")
        clf_hash = sha256_file(synthetic_collection_dir / "classified.json")
        data = validate_historical_inputs(
            synthetic_collection_dir,
            expected_raw_sha256=raw_hash,
            expected_classified_sha256=clf_hash,
        )

        prepare_historical_import(data, rebuild_dir)

        # Arm hard tripwires: any attempt to call resolve_source or construct AhrefsSource fails immediately
        with mock.patch(
            "linkscope.pipeline.runner.resolve_source",
            side_effect=AssertionError("TRIPWIRE: resolve_source was invoked during saved rebuild"),
        ), mock.patch(
            "linkscope.sources.ahrefs.AhrefsSource.__init__",
            side_effect=AssertionError("TRIPWIRE: AhrefsSource was instantiated during saved rebuild"),
        ):
            result = recompute_imported_collection(
                rebuild_dir,
                stop_after="analyze",
            )

        assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
        assert "collect" not in result.ran
        assert "collect" in result.skipped
        assert (rebuild_dir / "analysis.json").is_file()

    def test_direct_runner_rebuild_saved_skips_source_even_with_explicit_source_ahrefs(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        rebuild_dir = tmp_path / "rebuild_runner_out"
        data = validate_historical_inputs(synthetic_collection_dir)
        prepare_historical_import(data, rebuild_dir)
        cfg = settings_from_historical_raw(data.settings_dict)

        with mock.patch(
            "linkscope.pipeline.runner.resolve_source",
            side_effect=AssertionError("TRIPWIRE: resolve_source called"),
        ), mock.patch(
            "linkscope.sources.ahrefs.AhrefsSource.__init__",
            side_effect=AssertionError("TRIPWIRE: AhrefsSource constructed"),
        ):
            result = run_pipeline(
                domain=data.domain,
                competitors=data.competitors,
                settings=cfg,
                source="ahrefs",  # explicit ahrefs request
                rebuild_saved=True,  # rebuild_saved must bypass source resolution entirely
                force_from="analyze",
                stop_after="analyze",
                outdir=rebuild_dir,
            )

        assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
        assert "collect" not in result.ran

    def test_contrast_rebuild_saved_false_triggers_source_tripwire(
        self, tmp_path: Path
    ) -> None:
        """Prove the tripwire is sensitive: when rebuild_saved is False, source is resolved."""
        fresh_dir = tmp_path / "fresh_out"

        with mock.patch(
            "linkscope.pipeline.runner.resolve_source",
            side_effect=AssertionError("TRIPWIRE_TRIGGERED_AS_EXPECTED"),
        ):
            with pytest.raises(AssertionError, match="TRIPWIRE_TRIGGERED_AS_EXPECTED"):
                run_pipeline(
                    domain=SYNTHETIC_CLIENT,
                    competitors=SYNTHETIC_RIVALS,
                    geo="tier1",
                    vertical="standard",
                    country_code="US",
                    backlink_sample_limit=100,
                    top_pages_limit=25,
                    organic_keywords_limit=25,
                    source="ahrefs",
                    rebuild_saved=False,  # ordinary launch needs collect and must resolve source
                    stop_after="collect",
                    outdir=fresh_dir,
                )


# ==============================================================================
# 3. Input integrity / hash checks
# ==============================================================================


class TestInputIntegrityAndHashChecks:
    """Prove that if raw.json or classified.json bytes are altered or hashes mismatch, import fails."""

    def test_raw_json_hash_mismatch_rejected(
        self, synthetic_collection_dir: Path
    ) -> None:
        clf_hash = sha256_file(synthetic_collection_dir / "classified.json")

        tampered_hash = "0" * 64
        with pytest.raises(InputHashMismatchError, match="raw.json hash mismatch"):
            validate_historical_inputs(
                synthetic_collection_dir,
                expected_raw_sha256=tampered_hash,
                expected_classified_sha256=clf_hash,
            )

    def test_classified_json_hash_mismatch_rejected(
        self, synthetic_collection_dir: Path
    ) -> None:
        raw_hash = sha256_file(synthetic_collection_dir / "raw.json")

        tampered_hash = "f" * 64
        with pytest.raises(InputHashMismatchError, match="classified.json hash mismatch"):
            validate_historical_inputs(
                synthetic_collection_dir,
                expected_raw_sha256=raw_hash,
                expected_classified_sha256=tampered_hash,
            )

    def test_raw_json_single_byte_mutation_detected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        mutated_dir = tmp_path / "mutated_bundle"
        shutil.copytree(synthetic_collection_dir, mutated_dir)

        raw_file = mutated_dir / "raw.json"
        original_hash = sha256_file(raw_file)

        # Mutate raw.json by appending a single whitespace character
        with raw_file.open("a", encoding="utf-8") as f:
            f.write(" ")

        new_hash = sha256_file(raw_file)
        assert new_hash != original_hash

        with pytest.raises(InputHashMismatchError, match="raw.json hash mismatch"):
            validate_historical_inputs(
                mutated_dir,
                expected_raw_sha256=original_hash,
            )

    def test_classified_json_single_byte_mutation_detected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        mutated_dir = tmp_path / "mutated_clf_bundle"
        shutil.copytree(synthetic_collection_dir, mutated_dir)

        clf_file = mutated_dir / "classified.json"
        original_hash = sha256_file(clf_file)

        with clf_file.open("a", encoding="utf-8") as f:
            f.write("\n")

        new_hash = sha256_file(clf_file)
        assert new_hash != original_hash

        with pytest.raises(InputHashMismatchError, match="classified.json hash mismatch"):
            validate_historical_inputs(
                mutated_dir,
                expected_classified_sha256=original_hash,
            )

    def test_tampered_manifest_fingerprint_rejected_by_pipeline(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "manifest_tamper_out"
        shutil.copytree(synthetic_collection_dir, outdir)

        manifest_file = outdir / MANIFEST_NAME
        manifest = load_json(manifest_file)
        # Tamper with settings hash inside manifest
        manifest["hashes"]["settings_sha256"] = "0" * 64
        write_json_atomic(manifest_file, manifest)

        cfg = parse_pipeline_settings(None, geo="tier1", vertical="standard")
        expected_manifest = build_run_manifest(
            domain=SYNTHETIC_CLIENT,
            competitors=SYNTHETIC_RIVALS,
            source="ahrefs",
            settings=cfg,
            page_checks=None,
            reference_mode=False,
            run_id="test-run-tamper",
        )

        with pytest.raises(ManifestMismatchError, match="run manifest mismatch"):
            ensure_run_manifest(outdir, expected_manifest, force=False)


# ==============================================================================
# 4. Structural / evidence validation
# ==============================================================================


class TestStructuralAndEvidenceValidation:
    """Prove that if synthetic raw.json misses required fields or competitor constraints, it is rejected."""

    def test_raw_json_missing_client_domain_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "missing_domain"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        del raw["client"]["domain"]
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(
            (InputStructuralError, InputSchemaValidationError),
            match="(client domain|schema validation failed)",
        ):
            validate_historical_inputs(bad_dir)

        # Also prove that pipeline io validator marks it invalid
        assert not is_valid_stage_json(bad_dir / "raw.json", "collect")

    def test_raw_json_empty_client_domain_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "empty_domain"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        raw["client"]["domain"] = "   "
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(
            (InputStructuralError, InputSchemaValidationError),
            match="(client domain|schema validation failed)",
        ):
            validate_historical_inputs(bad_dir)

        assert not is_valid_stage_json(bad_dir / "raw.json", "collect")

    def test_raw_json_missing_competitors_list_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "missing_competitors"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        del raw["competitors"]
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(
            (InputStructuralError, InputSchemaValidationError),
            match="(competitors|schema validation failed)",
        ):
            validate_historical_inputs(bad_dir)

        assert not is_valid_stage_json(bad_dir / "raw.json", "collect")

    @pytest.mark.parametrize("rival_count", [0, 1, 2])
    def test_competitor_count_below_minimum_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path, rival_count: int
    ) -> None:
        bad_dir = tmp_path / f"rivals_under_{rival_count}"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        raw["competitors"] = raw["competitors"][:rival_count]
        raw["competitor_count"] = rival_count
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(
            (InputStructuralError, InputSchemaValidationError),
            match="(outside allowed range|minimum|schema validation failed)",
        ):
            validate_historical_inputs(bad_dir)

    def test_competitor_count_above_maximum_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "rivals_over_6"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        base_rival = raw["competitors"][0]
        # Expand competitors to 7 (exceeding maximum 6)
        raw["competitors"] = [
            {**base_rival, "domain": f"rival-{i}.example"}
            for i in range(1, 8)
        ]
        raw["competitor_count"] = 7
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(
            (InputStructuralError, InputSchemaValidationError),
            match="(outside allowed range|maximum|schema validation failed)",
        ):
            validate_historical_inputs(bad_dir)

    def test_competitor_count_field_mismatch_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "count_mismatch"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        # 3 competitors but competitor_count set to 4
        raw["competitor_count"] = 4
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(
            (InputStructuralError, InputSchemaValidationError),
            match="competitor_count.*does not match",
        ):
            validate_historical_inputs(bad_dir)

    def test_duplicate_competitor_domains_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "duplicate_rivals"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        raw["competitors"][1]["domain"] = raw["competitors"][0]["domain"]
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(InputStructuralError, match="Competitor domains contain duplicates"):
            validate_historical_inputs(bad_dir)

    def test_client_in_competitor_list_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "client_in_rivals"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        raw = load_json(bad_dir / "raw.json")
        raw["competitors"][0]["domain"] = raw["client"]["domain"]
        write_json_atomic(bad_dir / "raw.json", raw)

        with pytest.raises(InputStructuralError, match="Client domain.*present in competitor list"):
            validate_historical_inputs(bad_dir)

    def test_malformed_json_in_inputs_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "malformed_json"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        (bad_dir / "raw.json").write_text("{broken json", encoding="utf-8")

        with pytest.raises(InputSchemaValidationError, match="raw.json is not valid JSON"):
            validate_historical_inputs(bad_dir)

    def test_classified_foreign_subject_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "foreign_subject"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        clf = load_json(bad_dir / "classified.json")
        clf["donors"][0]["subject_domain"] = "intruder.example"
        write_json_atomic(bad_dir / "classified.json", clf)

        with pytest.raises(InputStructuralError, match="unknown subjects"):
            validate_historical_inputs(bad_dir)

    def test_classified_missing_raw_subject_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "missing_subject_donors"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        clf = load_json(bad_dir / "classified.json")
        rival_to_remove = SYNTHETIC_RIVALS[0]
        clf["donors"] = [d for d in clf["donors"] if d.get("subject_domain") != rival_to_remove]
        write_json_atomic(bad_dir / "classified.json", clf)

        with pytest.raises(InputStructuralError, match="missing donors for subjects present in raw.json"):
            validate_historical_inputs(bad_dir)

    def test_classified_donor_domain_mismatch_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "mismatched_donor_domain"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        clf = load_json(bad_dir / "classified.json")
        clf["donors"][0]["donor_domain"] = "completely-altered-donor.example"
        write_json_atomic(bad_dir / "classified.json", clf)

        with pytest.raises(InputStructuralError, match="donor domains do not match raw.json"):
            validate_historical_inputs(bad_dir)

    def test_classified_timestamp_inversion_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "timestamp_inversion"
        shutil.copytree(synthetic_collection_dir, bad_dir)

        clf = load_json(bad_dir / "classified.json")
        clf["produced_at"] = "2020-01-01T00:00:00Z"
        write_json_atomic(bad_dir / "classified.json", clf)

        with pytest.raises(InputStructuralError, match="precedes raw.json produced_at"):
            validate_historical_inputs(bad_dir)

    def test_raw_without_task_id_preserves_none_in_manifest(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        clean_dir = tmp_path / "no_task_id_bundle"
        shutil.copytree(synthetic_collection_dir, clean_dir)

        raw = load_json(clean_dir / "raw.json")
        raw.pop("task_id", None)
        write_json_atomic(clean_dir / "raw.json", raw)

        data = validate_historical_inputs(clean_dir)
        outdir = tmp_path / "no_task_id_out"
        prepare_historical_import(data, outdir)

        manifest = load_json(outdir / MANIFEST_NAME)
        assert manifest["imported_provenance"]["original_task_id"] is None

    def test_raw_without_country_code_preserves_none_in_settings(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        clean_dir = tmp_path / "no_country_bundle"
        shutil.copytree(synthetic_collection_dir, clean_dir)

        raw = load_json(clean_dir / "raw.json")
        raw.get("settings", {}).get("geography", {}).pop("country_code", None)
        raw.get("settings", {}).pop("country_code", None)
        write_json_atomic(clean_dir / "raw.json", raw)

        cfg = settings_from_historical_raw(raw["settings"])
        assert cfg.country_code is None


# ==============================================================================
# 5. Refusal to overwrite
# ==============================================================================


class TestRefusalToOverwrite:
    """Prove that importing to a non-empty outdir with existing files fails closed."""

    def test_prepare_import_refuses_non_empty_outdir(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        dirty_outdir = tmp_path / "dirty_outdir"
        dirty_outdir.mkdir(parents=True, exist_ok=True)
        (dirty_outdir / "analysis.json").write_text('{"unmanaged": true}', encoding="utf-8")

        data = validate_historical_inputs(synthetic_collection_dir)

        with pytest.raises(ImportOutdirCollisionError, match="is non-empty"):
            prepare_historical_import(data, dirty_outdir, force=False)

    def test_prepare_import_succeeds_when_force_authorized(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        dirty_outdir = tmp_path / "force_outdir"
        dirty_outdir.mkdir(parents=True, exist_ok=True)
        (dirty_outdir / "analysis.json").write_text('{"unmanaged": true}', encoding="utf-8")

        data = validate_historical_inputs(synthetic_collection_dir)

        # With force=True, existing files are safely cleaned up and new inputs written
        prepare_historical_import(data, dirty_outdir, force=True)
        assert (dirty_outdir / "raw.json").is_file()
        assert (dirty_outdir / MANIFEST_NAME).is_file()

    def test_rebuild_saved_refuses_force_overwrite(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "rebuild_force_reject"
        shutil.copytree(synthetic_collection_dir, outdir)

        result = run_pipeline(
            domain=SYNTHETIC_CLIENT,
            competitors=SYNTHETIC_RIVALS,
            geo="tier1",
            vertical="standard",
            country_code="US",
            rebuild_saved=True,
            force=True,  # --force is explicitly forbidden with rebuild_saved
            outdir=outdir,
        )
        assert result.status == ResultStatus.FAILED
        assert "rebuild-saved cannot recollect; omit --force and keep saved raw.json" in str(result.error)

    def test_missing_manifest_with_existing_outputs_rejected(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "no_manifest_out"
        shutil.copytree(synthetic_collection_dir, outdir)
        (outdir / MANIFEST_NAME).unlink()  # Remove manifest while outputs exist

        cfg = parse_pipeline_settings(None, geo="tier1", vertical="standard")
        manifest = build_run_manifest(
            domain=SYNTHETIC_CLIENT,
            competitors=SYNTHETIC_RIVALS,
            source="ahrefs",
            settings=cfg,
            page_checks=None,
            reference_mode=False,
            run_id="test-run-no-manifest",
        )

        with pytest.raises(ManifestMismatchError, match="run-manifest.json is missing for existing outputs"):
            ensure_run_manifest(outdir, manifest, force=False)

    def test_outdir_writer_claim_prevents_concurrent_overwrite(
        self, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "claimed_dir"
        outdir.mkdir(parents=True, exist_ok=True)

        claim1 = _claim_outdir_writer(outdir)
        with claim1:
            with pytest.raises(_OutdirBusyError, match="output directory is claimed by another run"):
                _claim_outdir_writer(outdir)

    def test_prepare_import_refuses_when_outdir_writer_claimed_even_with_force(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "claimed_target"
        outdir.mkdir(parents=True, exist_ok=True)
        data = validate_historical_inputs(synthetic_collection_dir)

        claim = _claim_outdir_writer(outdir)
        with claim:
            with pytest.raises(ImportOutdirCollisionError, match="claimed by another run"):
                prepare_historical_import(data, outdir, force=True)

    def test_prepare_import_refuses_symlink_outdir(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir(parents=True, exist_ok=True)
        symlink_outdir = tmp_path / "symlink_dir"
        symlink_outdir.symlink_to(real_dir)

        data = validate_historical_inputs(synthetic_collection_dir)
        with pytest.raises(ImportOutdirCollisionError, match="is a symlink"):
            prepare_historical_import(data, symlink_outdir, force=False)

    def test_prepare_import_refuses_symlink_entry_inside_outdir(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        dirty_outdir = tmp_path / "symlink_entry_outdir"
        dirty_outdir.mkdir(parents=True, exist_ok=True)
        external_file = tmp_path / "external.txt"
        external_file.write_text("external data", encoding="utf-8")
        (dirty_outdir / "rogue_link").symlink_to(external_file)

        data = validate_historical_inputs(synthetic_collection_dir)
        with pytest.raises(ImportOutdirCollisionError, match="contains symlink"):
            prepare_historical_import(data, dirty_outdir, force=False)

    def test_cli_refuses_import_when_outdir_claimed_even_with_force(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "cli_claimed_target"
        outdir.mkdir(parents=True, exist_ok=True)

        claim = _claim_outdir_writer(outdir)
        with claim:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
                    "--input-dir",
                    str(synthetic_collection_dir),
                    "--outdir",
                    str(outdir),
                    "--force",
                ],
                capture_output=True,
                text=True,
                cwd=str(_REPO_ROOT),
            )
            assert proc.returncode != 0
            assert "claimed by another run" in proc.stderr or "Import failed" in proc.stderr

    def test_cli_runs_cleanly_under_socket_guard(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "cli_clean_outdir"
        proc = subprocess.run(
            [
                sys.executable,
                str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
                "--input-dir",
                str(synthetic_collection_dir),
                "--outdir",
                str(outdir),
            ],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT),
        )
        assert proc.returncode == 0, f"CLI execution failed: {proc.stderr}"
        assert (outdir / "raw.json").is_file()
        assert (outdir / "classified.json").is_file()
        assert (outdir / MANIFEST_NAME).is_file()


# ==============================================================================
# 6. Tariff authority
# ==============================================================================


class TestTariffAuthority:
    """Prove that an offline rebuild without explicit operator tariff targets does not silently invent targets."""

    def test_tariff_settings_without_targets_produces_competitor_proposal(self) -> None:
        from linkscope.tariffs.profiles import DEFAULT_PROFILE

        settings = parse_tariff_settings(
            {"geo": "emerging", "vertical": "standard", "client_budget": None, "tariff_targets": None}
        )
        mapping = _target_mapping(settings, DEFAULT_PROFILE)

        assert mapping["mode"] == "competitor_proposal"
        assert mapping["complete"] is False
        assert mapping["target_input_sha256"] is None
        assert mapping["delivery_authority"] is False
        assert mapping["unresolved_decisions"] == []

    def test_tariff_document_with_proposal_mode_is_rejected_as_valid_stage_json(
        self, tmp_path: Path
    ) -> None:
        tariffs_file = tmp_path / "tariffs.json"
        tariffs_payload = {
            "schema_version": "1.1.0",
            "run_id": "test-run",
            "produced_at": "2026-09-10T12:00:00Z",
            "settings": {
                "geography": {"price_geo": "tier1"},
                "currency": "USD",
                "vertical": "standard",
                "horizon_months": 12,
                "monotonicity": True,
            },
            "price_list": {
                "currency": "USD",
                "price_geo": "tier1",
                "vertical": "standard",
                "unit_prices": {},
            },
            "volume": {"D": 10, "k": 1, "L": 10, "N": 3, "G": 1},
            "tariffs": {
                "minimum": {"target_amount": "100.00", "total": "100.00", "quantities": {"articles": 1, "tier2": 0, "submits": 0, "crowd": 0, "outreach": 0}},
                "basic": {"target_amount": "200.00", "total": "200.00", "quantities": {"articles": 2, "tier2": 0, "submits": 0, "crowd": 0, "outreach": 0}},
                "maximum": {"target_amount": "300.00", "total": "300.00", "quantities": {"articles": 3, "tier2": 0, "submits": 0, "crowd": 0, "outreach": 0}},
                "real": {"target_amount": "400.00", "total": "400.00", "quantities": {"articles": 4, "tier2": 0, "submits": 0, "crowd": 0, "outreach": 0}},
            },
            "target_mapping": {
                "mode": "competitor_proposal",  # Not operator_exact!
                "complete": False,
                "target_input_sha256": None,
                "delivery_authority": False,
                "unresolved_decisions": [],
            },
        }
        write_json_atomic(tariffs_file, tariffs_payload)

        # Stage validator MUST reject proposal mode
        assert not is_valid_stage_json(tariffs_file, "tariffs")

    def test_cached_tariffs_match_settings_rejects_none_operator_targets(
        self, tmp_path: Path
    ) -> None:
        tariffs_file = tmp_path / "tariffs.json"
        tariffs_file.write_text('{"dummy": true}', encoding="utf-8")

        cfg = parse_pipeline_settings(None, geo="tier1", vertical="standard")
        assert cfg.tariff_targets is None

        # When settings lack explicit tariff_targets, cached tariffs cannot be validated
        assert not cached_tariffs_match_settings(tariffs_file, cfg)

    def test_operator_target_mapping_ready_requires_exact_hash_and_order(
        self, tmp_path: Path
    ) -> None:
        # Generate authentic analysis document directly via FixtureSource
        analysis_dir = tmp_path / "analysis_stage_out"
        res = run_pipeline(
            domain=SYNTHETIC_CLIENT,
            competitors=SYNTHETIC_RIVALS,
            geo="tier1",
            vertical="standard",
            country_code="US",
            source=FixtureSource(),
            stop_after="analyze",
            outdir=analysis_dir,
        )
        assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
        analysis_doc = load_json(analysis_dir / "analysis.json")

        valid_targets = {
            "starter": Decimal("20000.00"), "standard": Decimal("40000.00"), "growth": Decimal("60000.00"), "scale": Decimal("80000.00"),
        }
        t_settings = parse_tariff_settings(
            {"geo": "tier1", "vertical": "standard", "tariff_targets": valid_targets}
        )
        computed_tariffs = compute_tariffs(analysis_doc, t_settings).document

        # 1. Matches with identical targets
        assert operator_target_mapping_ready(computed_tariffs, valid_targets)

        # 2. Rejects if expected_targets is None (no operator authority)
        assert not operator_target_mapping_ready(computed_tariffs, None)

        # 3. Rejects if expected_targets differ
        altered_targets = {**valid_targets, "real": Decimal("90000.00")}
        assert not operator_target_mapping_ready(computed_tariffs, altered_targets)

    def test_offline_rebuild_without_targets_does_not_promote_proposal_to_exact(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        """Prove that recomputing an imported collection without tariff targets preserves proposal mode."""
        rebuild_dir = tmp_path / "proposal_rebuild_out"

        raw_hash = sha256_file(synthetic_collection_dir / "raw.json")
        clf_hash = sha256_file(synthetic_collection_dir / "classified.json")
        data = validate_historical_inputs(
            synthetic_collection_dir,
            expected_raw_sha256=raw_hash,
            expected_classified_sha256=clf_hash,
        )

        prepare_historical_import(data, rebuild_dir, tariff_targets=None)

        result = recompute_imported_collection(
            rebuild_dir,
            tariff_targets=None,
            stop_after="tariffs",
        )

        assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
        assert (rebuild_dir / "tariffs.json").is_file()

        tariffs_doc = load_json(rebuild_dir / "tariffs.json")
        mapping = tariffs_doc.get("target_mapping", {})

        # Invariant: mode remains competitor_proposal, complete is False, and no fake hash is stamped
        assert mapping.get("mode") == "competitor_proposal"
        assert mapping.get("complete") is False
        assert mapping.get("target_input_sha256") is None
        assert mapping.get("delivery_authority") is False


# ==============================================================================
# 7. Narrative pass-through
# ==============================================================================


class TestNarrativePassthrough:
    """Prove narrative arguments pass through settings and manifest truthfully."""

    def test_narrative_options_in_settings(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        data = validate_historical_inputs(synthetic_collection_dir)
        cfg = settings_from_historical_raw(
            data.settings_dict,
            narrative_mode="host",
            narrative_handoff=tmp_path / "custom_handoff",
            narrative_response=tmp_path / "custom_response.json",
        )
        assert cfg.narrative_mode == "host"
        assert cfg.narrative_handoff == str(tmp_path / "custom_handoff")
        assert cfg.narrative_response == str(tmp_path / "custom_response.json")

    def test_cli_accepts_narrative_options(
        self, synthetic_collection_dir: Path, tmp_path: Path
    ) -> None:
        outdir = tmp_path / "cli_narrative_out"
        handoff_dir = tmp_path / "my_handoff"
        proc = subprocess.run(
            [
                sys.executable,
                str(_REPO_ROOT / "tools" / "import_historical_collection.py"),
                "--input-dir",
                str(synthetic_collection_dir),
                "--outdir",
                str(outdir),
                "--narrative",
                "host",
                "--narrative-handoff",
                str(handoff_dir),
            ],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT),
        )
        assert proc.returncode == 0, f"CLI narrative failed: {proc.stderr}"
        assert (outdir / "raw.json").is_file()
        assert (outdir / "classified.json").is_file()
        assert (outdir / MANIFEST_NAME).is_file()


# ==============================================================================
# 8. Provisional tariff reuse for narrative continuation (Lane A)
# ==============================================================================


def _create_valid_provisional_continuation_bundle(
    outdir: Path,
) -> tuple[Path, PipelineSettings]:
    """Build an authentic provisional pipeline bundle with valid narrative handoff."""
    res = run_pipeline(
        domain=SYNTHETIC_CLIENT,
        competitors=SYNTHETIC_RIVALS,
        geo="tier1",
        vertical="standard",
        source=FixtureSource(),
        stop_after="plan",
        outdir=outdir,
    )
    assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}

    handoff_dir = outdir / ".narrative-handoff"
    prepare_handoff(outdir, handoff_dir, run_id=res.run_id, provider="host")

    basis = capture_report_basis(outdir)
    seal_report_binding_checkpoint(outdir, dict(basis.upstream_sha256))
    rb_marker = {
        "binding_version": "1.0.0",
        "report": {"name": "report.xlsx", "sha256": "0" * 64},
        "upstream_sha256": dict(basis.upstream_sha256),
        "manifest": {
            "fingerprint": basis.manifest_fingerprint,
            "created_by_run_id": basis.manifest_created_by_run_id,
        },
    }
    write_json_atomic(outdir / REPORT_BINDING_NAME, rb_marker)

    cfg = parse_pipeline_settings(None, geo="tier1", vertical="standard")
    cfg.narrative_mode = "host"
    return outdir / "tariffs.json", cfg


class TestProvisionalTariffReuseBoundaries:
    """Prove that unchanged provisional tariffs are reused ONLY under exact narrative continuation gates."""

    def test_positive_provisional_tariffs_reused_under_exact_matching_handoff_and_run_start(
        self, tmp_path: Path
    ) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        doc = load_json(tariffs_path)

        # 1. Predicates confirm valid reuse
        assert provisional_tariffs_reuse_allowed(tariffs_path, cfg, doc)
        assert cached_tariffs_match_settings(tariffs_path, cfg)
        assert _output_valid(tariffs_path, "tariffs", cfg)

        # 2. Invariants preserved: mode is competitor_proposal, complete is False, delivery_authority is False
        mapping = doc.get("target_mapping", {})
        assert mapping.get("mode") == "competitor_proposal"
        assert mapping.get("complete") is False
        assert mapping.get("delivery_authority") is False
        assert mapping.get("unresolved_decisions") == []

        # 3. Continuation run skips recomputing tariffs
        res = run_pipeline(
            domain=SYNTHETIC_CLIENT,
            competitors=SYNTHETIC_RIVALS,
            geo="tier1",
            vertical="standard",
            source=FixtureSource(),
            narrative_mode="host",
            stop_after="tariffs",
            outdir=tmp_path,
        )
        assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
        assert "tariffs" in res.skipped
        assert "tariffs" not in res.ran

    @pytest.mark.parametrize(
        "stage_file",
        [
            "tariffs.json",
            "analysis.json",
            "forecast.json",
            "plan.json",
            "raw.json",
            "classified.json",
        ],
    )
    def test_negative_stage_file_mutation(
        self, tmp_path: Path, stage_file: str
    ) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        target = tmp_path / stage_file
        doc = load_json(target)
        if stage_file == "tariffs.json":
            doc["tariffs"]["starter"]["target_amount"] = "999999.00"
        elif stage_file == "analysis.json":
            doc["client"]["domain"] = "mutated.example"
        elif stage_file == "forecast.json":
            doc["run_id"] = "mutated-run-id"
        elif stage_file == "plan.json":
            doc["run_id"] = "mutated-run-id"
        elif stage_file == "raw.json":
            doc["client"]["domain"] = "mutated.example"
        elif stage_file == "classified.json":
            doc["run_id"] = "mutated-run-id"
        write_json_atomic(target, doc)

        assert not cached_tariffs_match_settings(tariffs_path, cfg)
        assert not _output_valid(tariffs_path, "tariffs", cfg)

    def test_negative_settings_change_geo_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, _ = _create_valid_provisional_continuation_bundle(tmp_path)
        cfg_mutated = parse_pipeline_settings(None, geo="emerging", vertical="standard")
        cfg_mutated.narrative_mode = "host"
        assert not cached_tariffs_match_settings(tariffs_path, cfg_mutated)

    def test_negative_settings_change_currency_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        cfg.currency = "EUR"
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_settings_change_client_budget_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        cfg.client_budget = Decimal("5000.00")
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_invocation_id_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        identity_path = tmp_path / ".narrative-handoff" / "identity.json"
        identity = load_json(identity_path)
        identity["invocation_id"] = "a" * 32
        write_json_atomic(identity_path, identity)

        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_started_unix_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        identity_path = tmp_path / ".narrative-handoff" / "identity.json"
        identity = load_json(identity_path)
        identity["started_unix"] = float(identity["started_unix"]) + 10.0
        write_json_atomic(identity_path, identity)

        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_foreign_run_id_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        identity_path = tmp_path / ".narrative-handoff" / "identity.json"
        identity = load_json(identity_path)
        identity["run_id"] = "foreign-run-id-999"
        write_json_atomic(identity_path, identity)

        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_tariffs_doc_run_id_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        doc = load_json(tariffs_path)
        doc["run_id"] = "foreign-run-id-888"
        write_json_atomic(tariffs_path, doc)

        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_expired_deadline(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        start_path = tmp_path / "run-start.json"
        start = load_json(start_path)
        past_time = time.time() - 100.0
        start["started_unix"] = past_time - 7200.0
        start["deadline_unix"] = past_time
        write_json_atomic(start_path, start)

        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_fresh_canonical_host_elapsed_budget_is_advisory(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        usage_path = tmp_path / ".narrative-handoff" / "usage.json"
        usage = load_json(usage_path)
        usage["elapsed_seconds"] = 65.0
        write_json_atomic(usage_path, usage)

        # Fresh canonical HOST timing is advisory; finite/provider controls are
        # exercised separately by test_provisional_host_advisory_timing.
        assert cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_client_delivery_refused(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        cfg.delivery_level = "client"
        assert not cached_tariffs_match_settings(tariffs_path, cfg)
        assert not _output_valid(tariffs_path, "tariffs", cfg)

    def test_negative_operator_exact_without_targets_rejected(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        doc = load_json(tariffs_path)
        doc["target_mapping"]["mode"] = "operator_exact"
        doc["target_mapping"]["complete"] = True
        doc["target_mapping"]["target_input_sha256"] = "f" * 64
        write_json_atomic(tariffs_path, doc)

        # In narrative continuation, rejected because mode is not competitor_proposal
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

        # In normal mode (narrative off), rejected because tariff_targets is None
        cfg_off = parse_pipeline_settings(None, geo="tier1", vertical="standard")
        cfg_off.narrative_mode = "off"
        assert not cached_tariffs_match_settings(tariffs_path, cfg_off)

    def test_negative_narrative_mode_off_rejects_proposal_reuse(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        cfg.narrative_mode = "off"
        assert not cached_tariffs_match_settings(tariffs_path, cfg)
        assert not _output_valid(tariffs_path, "tariffs", cfg)

    def test_negative_handoff_evidence_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        evidence_file = tmp_path / ".narrative-handoff" / "evidence.json"
        evidence_file.write_text('{"tampered": true}', encoding="utf-8")
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_handoff_prompt_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        prompt_file = tmp_path / ".narrative-handoff" / "prompt.xml"
        prompt_file.write_text("<tampered/>", encoding="utf-8")
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_handoff_schema_mismatch(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        schema_file = tmp_path / ".narrative-handoff" / "response.schema.json"
        schema_file.write_text("{}", encoding="utf-8")
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_missing_identity(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        (tmp_path / ".narrative-handoff" / "identity.json").unlink()
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_missing_run_start(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        (tmp_path / "run-start.json").unlink()
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_missing_stage_file(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        (tmp_path / "plan.json").unlink()
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_proposal_falsely_claimed_complete(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        doc = load_json(tariffs_path)
        doc["target_mapping"]["complete"] = True
        write_json_atomic(tariffs_path, doc)
        assert not cached_tariffs_match_settings(tariffs_path, cfg)

    def test_negative_proposal_falsely_claimed_delivery_authority(self, tmp_path: Path) -> None:
        tariffs_path, cfg = _create_valid_provisional_continuation_bundle(tmp_path)
        doc = load_json(tariffs_path)
        doc["target_mapping"]["delivery_authority"] = True
        write_json_atomic(tariffs_path, doc)
        assert not cached_tariffs_match_settings(tariffs_path, cfg)
