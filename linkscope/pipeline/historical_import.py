# -*- coding: utf-8 -*-
"""Bounded offline import and recomputation of historical collection artifacts.

Admits immutable historical raw and classified collection artifacts into a clean
pipeline output directory, validates hashes and schemas, generates a truthful
manifest with imported provenance, and executes downstream pipeline stages
under a verified network-denial socket guard.
"""

from __future__ import annotations

import shutil
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pipeline._historical_validate import (
    HistoricalImportData as HistoricalImportData,
    HistoricalImportError as HistoricalImportError,
    ImportOutdirCollisionError as ImportOutdirCollisionError,
    InputHashMismatchError as InputHashMismatchError,
    InputSchemaValidationError as InputSchemaValidationError,
    InputStructuralError as InputStructuralError,
    _check_input_files_and_hashes as _check_input_files_and_hashes,
    _donor_pairs_for_subject as _donor_pairs_for_subject,
    _donor_root_name as _donor_root_name,
    _extract_raw_donor_pairs as _extract_raw_donor_pairs,
    _load_and_validate_schemas as _load_and_validate_schemas,
    _raw_subjects_with_donors as _raw_subjects_with_donors,
    _validate_competitor_domains as _validate_competitor_domains,
    _validate_donor_alignment as _validate_donor_alignment,
    _validate_production_timestamps as _validate_production_timestamps,
    _validate_raw_client_and_settings as _validate_raw_client_and_settings,
    _validate_raw_competitors as _validate_raw_competitors,
    _validate_structural_invariants as _validate_structural_invariants,
    _validate_subject_alignment as _validate_subject_alignment,
    settings_from_historical_raw as settings_from_historical_raw,
    sha256_file as sha256_file,
    validate_historical_inputs as validate_historical_inputs,
)
from linkscope.pipeline.delivery_policy import DEFAULT_DELIVERY_LEVEL
from linkscope.pipeline.io import load_json, write_json_atomic
from linkscope.pipeline.manifest import (
    MANIFEST_NAME,
    build_run_manifest,
)
from linkscope.pipeline.outdir_lock import (
    WRITER_CLAIM_NAME,
    OutdirBusyError,
    claim_outdir_writer,
)
from linkscope.pipeline.runner import PipelineResult, ResultStatus, RunLog, run_pipeline

# Pickle and qualified identity stay on this public module. The class bodies
# live in the leaf; these are the same objects the facade re-exports.
HistoricalImportData.__module__ = __name__
HistoricalImportError.__module__ = __name__
ImportOutdirCollisionError.__module__ = __name__
InputHashMismatchError.__module__ = __name__
InputSchemaValidationError.__module__ = __name__
InputStructuralError.__module__ = __name__
validate_historical_inputs.__module__ = __name__
settings_from_historical_raw.__module__ = __name__
sha256_file.__module__ = __name__

_NETWORK_EVENTS = frozenset(
    {
        "socket.bind",
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyaddr",
        "socket.gethostbyname",
        "socket.getnameinfo",
        "socket.sendmsg",
        "socket.sendto",
    }
)

_GUARD_INSTALLED = False


def _deny_network(event: str, _args: tuple[object, ...]) -> None:
    if event in _NETWORK_EVENTS:
        raise NetworkGuardDenied(f"Offline test guard blocked {event}")


def install_socket_guard() -> None:
    """Install process-wide network guard before collection or source creation."""
    global _GUARD_INSTALLED
    if not _GUARD_INSTALLED:
        sys.addaudithook(_deny_network)
        _GUARD_INSTALLED = True


def _clean_target_outdir(out: Path, *, force: bool) -> None:
    existing_entries = [p for p in out.iterdir() if p.name != WRITER_CLAIM_NAME]
    for entry in existing_entries:
        if entry.is_symlink():
            raise ImportOutdirCollisionError(
                f"Target outdir {out} contains symlink: {entry}; refusing to touch"
            )

    if existing_entries:
        if not force:
            entry_names = [e.name for e in existing_entries[:10]]
            raise ImportOutdirCollisionError(
                f"Target outdir {out} is non-empty (contains {len(existing_entries)} entries: {entry_names}); "
                "use a fresh directory or specify force=True"
            )
        for entry in existing_entries:
            if entry.is_file():
                entry.unlink()
            elif entry.is_dir():
                shutil.rmtree(entry)


def _populate_imported_outdir(
    out: Path,
    data: HistoricalImportData,
    *,
    priority_pages: Sequence[str] | None = None,
    tariff_targets: Mapping[str, Any] | None,
    delivery_level: str,
    narrative_mode: str,
    narrative_response: str | Path | None,
    narrative_handoff: str | Path | None,
    classification_mode: str,
    classification_handoff: str | Path | None,
    retained_context: str | Path | None,
) -> None:
    copied_files: list[Path] = []
    try:
        # Copy raw.json and classified.json
        dest_raw = out / "raw.json"
        dest_classified = out / "classified.json"
        shutil.copy2(data.raw_path, dest_raw)
        copied_files.append(dest_raw)
        shutil.copy2(data.classified_path, dest_classified)
        copied_files.append(dest_classified)

        # Derive settings
        cfg = settings_from_historical_raw(
            data.settings_dict,
            priority_pages=priority_pages,
            tariff_targets=tariff_targets,
            narrative_mode=narrative_mode,
            narrative_response=str(narrative_response) if narrative_response else None,
            narrative_handoff=str(narrative_handoff) if narrative_handoff else None,
            classification_mode=classification_mode,
            classification_handoff=str(classification_handoff) if classification_handoff else None,
        )
        if classification_mode == "host":
            _set_historical_profile(cfg, data, retained_context)

        # Build canonical manifest
        run_id = f"import-{uuid4().hex[:12]}"
        manifest = build_run_manifest(
            domain=data.domain,
            competitors=data.competitors,
            source="ahrefs",
            settings=cfg,
            page_checks=None,
            reference_mode=False,
            run_id=run_id,
            delivery_level=delivery_level,
        )

        # Attach truthful external import provenance: unknown task_id stays None
        manifest["imported_provenance"] = {
            "original_task_id": data.raw_data.get("task_id"),
            "original_collected_at": data.raw_data.get("produced_at"),
            "source_directory": str(data.input_dir),
            "raw_sha256": data.raw_sha256,
            "classified_sha256": data.classified_sha256,
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "importer": "linkscope.pipeline.historical_import",
        }

        manifest_path = out / MANIFEST_NAME
        if classification_mode == "host":
            _prepare_host_replay(out, data, cfg, manifest, retained_context=retained_context)
        write_json_atomic(manifest_path, manifest)
        copied_files.append(manifest_path)
    except BaseException:
        for f in copied_files:
            if f.is_file():
                f.unlink(missing_ok=True)
        raise


def _prepare_host_replay(out, data, cfg, manifest, *, retained_context):
    from linkscope.pipeline import vendor_classification as vendor
    from linkscope.pipeline import _vendor_classification_replay as replay
    from linkscope.pipeline._run_start import write_run_start

    raw_bytes = vendor._read(out / "raw.json")
    raw = vendor._decode(raw_bytes)
    vendor._schema_valid(raw, "raw.schema.json")
    vendor._decode(vendor._read(data.classified_path))
    if vendor._sha(raw_bytes) != data.raw_sha256 or sha256_file(data.classified_path) != data.classified_sha256:
        raise InputHashMismatchError("Historical source changed during import")
    # Labels and prose from the old run are never the HOST baseline.
    baseline = vendor.classify(raw, taxonomy=cfg.taxonomy, run_id=raw["run_id"],
                               project_target_market=cfg.country_code)
    vendor._schema_valid(baseline, "classified.schema.json")
    write_json_atomic(out / "classified.json", baseline)
    write_run_start(out, time.time())
    replay.admit(out, manifest, retained_context=retained_context)


def _set_historical_profile(cfg, data, retained_context):
    from linkscope.pipeline import vendor_classification as vendor
    from linkscope.pipeline import _vendor_classification_replay as replay

    raw_bytes = vendor._read(data.raw_path)
    if retained_context is None:
        retained = replay.raw_projection(vendor._decode(raw_bytes), vendor._sha(raw_bytes))
        kind = "raw_projection"
    else:
        retained = vendor._json(vendor._path(retained_context))
        kind = "retained_vendor"
    replay._validate_source(raw_bytes, retained, kind)
    cfg._historical_classification_profile_id = retained["profile_id"]


def _seal_host_replay(out, claim):
    from linkscope.pipeline.vendor_classification import _seal_prefix_under_claim

    _seal_prefix_under_claim(out, claim=claim)


def prepare_historical_import(
    data: HistoricalImportData,
    outdir: Path | str,
    *,
    force: bool = False,
    priority_pages: Sequence[str] | None = None,
    tariff_targets: Mapping[str, Any] | None = None,
    delivery_level: str = DEFAULT_DELIVERY_LEVEL,
    narrative_mode: str = "off",
    narrative_response: str | Path | None = None,
    narrative_handoff: str | Path | None = None,
    classification_mode: str = "off",
    classification_handoff: str | Path | None = None,
    retained_context: str | Path | None = None,
) -> Path:
    """Copy inputs to target outdir and stamp truthful manifest with imported provenance."""
    install_socket_guard()
    if classification_mode not in {"off", "host"}:
        raise HistoricalImportError("classification_mode must be off or host")
    if classification_mode == "host" and force:
        raise HistoricalImportError("HOST replay requires a fresh output directory; force is forbidden")
    if classification_mode != "host" and retained_context is not None:
        raise HistoricalImportError("Retained context requires explicit HOST replay")
    out_path = Path(outdir)
    if out_path.is_symlink():
        raise ImportOutdirCollisionError(
            f"Target outdir {out_path} is a symlink; symlinked output directories are forbidden"
        )

    out = out_path.resolve()
    if not out.exists():
        out.mkdir(parents=True, mode=0o700, exist_ok=True)

    # Acquire sole writer claim across preparation; force must never bypass an active writer
    try:
        claim = claim_outdir_writer(out)
    except OutdirBusyError as exc:
        raise ImportOutdirCollisionError(
            f"Target outdir {out} is claimed by another run: {exc}"
        ) from exc

    with claim:
        _clean_target_outdir(out, force=force)
        _populate_imported_outdir(
            out,
            data,
            priority_pages=priority_pages,
            tariff_targets=tariff_targets,
            delivery_level=delivery_level,
            narrative_mode=narrative_mode,
            narrative_response=narrative_response,
            narrative_handoff=narrative_handoff,
            classification_mode=classification_mode,
            classification_handoff=classification_handoff,
            retained_context=retained_context,
        )
        if classification_mode == "host":
            _seal_host_replay(out, claim)

    return out


def recompute_imported_collection(
    outdir: Path | str,
    *,
    priority_pages: Sequence[str] | None = None,
    tariff_targets: Mapping[str, Any] | None = None,
    force_from: str | None = None,
    stop_after: str | None = None,
    narrative_mode: str = "off",
    narrative_response: str | Path | None = None,
    narrative_handoff: str | Path | None = None,
    classification_mode: str | None = None,
    classification_handoff: str | Path | None = None,
) -> PipelineResult:
    """Execute offline recomputation under socket barrier without source contact."""
    install_socket_guard()
    out = Path(outdir).resolve()

    manifest_path = out / MANIFEST_NAME
    if not manifest_path.is_file():
        raise HistoricalImportError(f"Missing manifest in {out}")

    manifest = load_json(manifest_path)
    stored_mode = manifest.get("input", {}).get("settings", {}).get("classification", {}).get("mode", "off")
    effective_mode = stored_mode if classification_mode is None else classification_mode
    if effective_mode != stored_mode:
        raise HistoricalImportError("Classification mode must match the admitted historical import")
    input_block = manifest.get("input", {})
    domain = input_block.get("domain")
    competitors = input_block.get("competitors")

    if priority_pages is None:
        manifest_prio = (
            input_block.get("settings", {})
            .get("collect", {})
            .get("priority_pages")
        )
        if isinstance(manifest_prio, Sequence):
            priority_pages = list(manifest_prio)

    if tariff_targets is None:
        manifest_targets = (
            input_block.get("settings", {})
            .get("tariff", {})
            .get("tariff_targets")
        )
        if isinstance(manifest_targets, Mapping):
            tariff_targets = manifest_targets

    raw_path = out / "raw.json"
    if not raw_path.is_file():
        raise HistoricalImportError(f"Missing raw.json in {out}")
    raw_data = load_json(raw_path)
    settings_dict = raw_data.get("settings", {})

    cfg = settings_from_historical_raw(
        settings_dict,
        priority_pages=priority_pages,
        tariff_targets=tariff_targets,
        narrative_mode=narrative_mode,
        narrative_response=str(narrative_response) if narrative_response else None,
        narrative_handoff=str(narrative_handoff) if narrative_handoff else None,
        classification_mode=effective_mode,
        classification_handoff=str(classification_handoff) if classification_handoff else None,
    )

    if effective_mode == "host":
        return _recompute_host_replay(out, cfg, manifest, force_from=force_from, stop_after=stop_after)

    result = run_pipeline(
        domain=domain,
        competitors=competitors,
        settings=cfg,
        outdir=out,
        source="ahrefs",
        rebuild_saved=True,
        force_from=force_from,
        stop_after=stop_after,
        priority_pages=priority_pages,
        narrative_mode=narrative_mode,
        narrative_response=str(narrative_response) if narrative_response else None,
        narrative_handoff=str(narrative_handoff) if narrative_handoff else None,
    )

    if "collect" in result.ran:
        raise RuntimeError("CRITICAL INVARIANT VIOLATION: collect stage was executed during offline import recompute!")

    return result


def _recompute_host_replay(out, cfg, manifest, *, force_from, stop_after):
    from linkscope.pipeline import vendor_classification as vendor
    from linkscope.pipeline import _vendor_classification_replay as replay
    from linkscope.pipeline.stages import normalize_stage

    force_from = normalize_stage(force_from)
    if not manifest.get("imported_provenance", {}).get("classification_replay_sha256"):
        raise HistoricalImportError("Historical HOST import lacks explicit replay admission")
    if force_from in {"collect", "classify"}:
        raise HistoricalImportError("HOST replay cannot recollect or replace its frozen classification prefix")
    if force_from not in {None, "report"}:
        raise HistoricalImportError("HOST replay supports only default continuation or report forcing")
    handoff = Path(cfg.classification_handoff or out / vendor.HANDOFF_NAME)
    clock_bytes = vendor._json(out / "classification-prefix.json")["original_clock"].encode("utf-8")
    admission, _ = replay.validate(out, manifest, clock_bytes=clock_bytes)
    cfg._historical_classification_profile_id = admission["profile_id"]
    if not (handoff / "response.json").exists():
        vendor.prepare_handoff(out, handoff)
        run_id = manifest["created_by_run_id"]
        return PipelineResult(status=ResultStatus.REQUIRES_REVIEW, run_id=run_id,
                              diagnostics=(), failure=None, ran=(), skipped=("collect", "classify"),
                              paths={"collect": out / "raw.json", "classify": out / "classified.json"},
                              report_path=None, error=None, log=RunLog(run_id),
                              generation_passed=False, operator_message="AWAITING_CLASSIFICATION_RESPONSE",
                              documents={"classification_handoff": str(handoff),
                                         "host_queue": str(out / ".classification-jobs")})
    report_suffix = force_from == "report" and (out / "vendor-classification.json").exists()
    return run_pipeline(domain=manifest["input"]["domain"], competitors=manifest["input"]["competitors"],
                        settings=cfg, outdir=out, source="ahrefs", stop_after=stop_after,
                        classification_mode="host", classification_handoff=str(handoff),
                        continue_classification=not report_suffix, rebuild_saved=report_suffix,
                        force_from="report" if report_suffix else None)
