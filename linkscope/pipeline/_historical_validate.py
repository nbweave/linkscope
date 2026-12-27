# -*- coding: utf-8 -*-
"""Hash, schema and structural checks for historical collection inputs."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from linkscope.pipeline.io import load_json
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.tariffs.provenance import exact_tariff_targets

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RAW_SCHEMA_PATH = _REPO_ROOT / "design" / "schemas" / "raw.schema.json"
_CLASSIFIED_SCHEMA_PATH = _REPO_ROOT / "design" / "schemas" / "classified.schema.json"


class HistoricalImportError(Exception):
    """Base exception for historical offline import errors."""


class InputHashMismatchError(HistoricalImportError):
    """Input file bytes do not match expected cryptographic hash."""


class InputSchemaValidationError(HistoricalImportError):
    """Input file violates published JSON schema."""


class InputStructuralError(HistoricalImportError):
    """Input file exhibits internal identity, competitor, or domain defects."""


class ImportOutdirCollisionError(HistoricalImportError):
    """Output directory is non-empty or already claimed by another run."""


def sha256_file(path: Path | str) -> str:
    """Compute hex SHA-256 digest of file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class HistoricalImportData:
    """Validated historical collection bundle."""

    input_dir: Path
    raw_path: Path
    classified_path: Path
    raw_data: dict[str, Any]
    classified_data: dict[str, Any]
    raw_sha256: str
    classified_sha256: str
    domain: str
    competitors: list[str]
    settings_dict: dict[str, Any]


def _check_input_files_and_hashes(
    directory: Path,
    expected_raw_sha256: str | None,
    expected_classified_sha256: str | None,
) -> tuple[Path, Path, str, str]:
    if not directory.is_dir():
        raise HistoricalImportError(f"Input directory does not exist: {directory}")

    raw_path = directory / "raw.json"
    classified_path = directory / "classified.json"
    if not raw_path.is_file():
        raise HistoricalImportError(f"Missing required raw.json in {directory}")
    if not classified_path.is_file():
        raise HistoricalImportError(f"Missing required classified.json in {directory}")

    raw_hash = sha256_file(raw_path)
    classified_hash = sha256_file(classified_path)

    if expected_raw_sha256 is not None and raw_hash != expected_raw_sha256:
        raise InputHashMismatchError(
            f"raw.json hash mismatch: expected {expected_raw_sha256}, got {raw_hash}"
        )
    if expected_classified_sha256 is not None and classified_hash != expected_classified_sha256:
        raise InputHashMismatchError(
            f"classified.json hash mismatch: expected {expected_classified_sha256}, got {classified_hash}"
        )
    return raw_path, classified_path, raw_hash, classified_hash


def _load_and_validate_schemas(
    raw_path: Path, classified_path: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        raw_data = load_json(raw_path)
    except Exception as exc:
        raise InputSchemaValidationError(f"raw.json is not valid JSON: {exc}") from exc

    try:
        classified_data = load_json(classified_path)
    except Exception as exc:
        raise InputSchemaValidationError(f"classified.json is not valid JSON: {exc}") from exc

    raw_schema = load_json(_RAW_SCHEMA_PATH)
    raw_validator = Draft202012Validator(raw_schema, format_checker=FormatChecker())
    raw_errors = list(raw_validator.iter_errors(raw_data))
    if raw_errors:
        messages = "; ".join(f"{e.json_path}: {e.message}" for e in raw_errors[:5])
        raise InputSchemaValidationError(f"raw.json schema validation failed: {messages}")

    classified_schema = load_json(_CLASSIFIED_SCHEMA_PATH)
    classified_validator = Draft202012Validator(classified_schema, format_checker=FormatChecker())
    classified_errors = list(classified_validator.iter_errors(classified_data))
    if classified_errors:
        messages = "; ".join(f"{e.json_path}: {e.message}" for e in classified_errors[:5])
        raise InputSchemaValidationError(f"classified.json schema validation failed: {messages}")

    return raw_data, classified_data


def _validate_raw_client_and_settings(
    raw_data: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    client = raw_data.get("client", {})
    domain = client.get("domain")
    if not isinstance(domain, str) or not domain.strip():
        raise InputStructuralError("raw.json client domain is missing or empty")

    raw_settings = raw_data.get("settings", {})
    if not isinstance(raw_settings, dict):
        raise InputStructuralError("raw.json settings is missing or not a dict")

    return domain, raw_settings


def _validate_competitor_domains(
    competitors_raw: list[Any], client_domain: str
) -> list[str]:
    competitor_domains = [c.get("domain") for c in competitors_raw if isinstance(c, dict)]
    if any(not d for d in competitor_domains):
        raise InputStructuralError("Competitor domain missing in competitors list")
    if len(set(competitor_domains)) != len(competitor_domains):
        raise InputStructuralError("Competitor domains contain duplicates")
    if client_domain in competitor_domains:
        raise InputStructuralError(f"Client domain {client_domain} is present in competitor list")
    return competitor_domains


def _validate_raw_competitors(
    raw_data: Mapping[str, Any], client_domain: str
) -> tuple[list[str], list[Any]]:
    competitors_raw = raw_data.get("competitors")
    if not isinstance(competitors_raw, list):
        raise InputStructuralError("raw.json competitors is not a list")

    competitor_count = raw_data.get("competitor_count")
    if competitor_count != len(competitors_raw):
        raise InputStructuralError(
            f"competitor_count ({competitor_count}) does not match len(competitors) ({len(competitors_raw)})"
        )
    if not (3 <= len(competitors_raw) <= 6):
        raise InputStructuralError(
            f"Competitor count {len(competitors_raw)} outside allowed range [3, 6]"
        )

    competitor_domains = _validate_competitor_domains(competitors_raw, client_domain)
    return competitor_domains, competitors_raw


def _raw_subjects_with_donors(
    domain: str, raw_data: Mapping[str, Any], competitors_raw: list[Any]
) -> set[str]:
    raw_subjects: set[str] = set()
    if raw_data.get("client", {}).get("donors"):
        raw_subjects.add(domain)
    for c in competitors_raw:
        if isinstance(c, dict) and c.get("donors") and c.get("domain"):
            raw_subjects.add(c["domain"])
    return raw_subjects


def _validate_subject_alignment(
    domain: str,
    competitor_domains: list[str],
    competitors_raw: list[Any],
    raw_data: Mapping[str, Any],
    clf_donors: list[Any],
) -> None:
    valid_subjects = {domain, *competitor_domains}
    clf_subjects = {
        d.get("subject_domain")
        for d in clf_donors
        if isinstance(d, dict) and d.get("subject_domain")
    }

    foreign_subjects = clf_subjects - valid_subjects
    if foreign_subjects:
        raise InputStructuralError(
            f"classified.json contains donors for unknown subjects: {sorted(foreign_subjects)}"
        )

    raw_subjects = _raw_subjects_with_donors(domain, raw_data, competitors_raw)
    missing_subjects = raw_subjects - clf_subjects
    if missing_subjects:
        raise InputStructuralError(
            f"classified.json is missing donors for subjects present in raw.json: {sorted(missing_subjects)}"
        )


def _donor_root_name(donor: Any) -> str | None:
    if not isinstance(donor, Mapping):
        return None
    root = donor.get("root_name_source") or donor.get("donor_domain") or donor.get("domain")
    return str(root) if root else None


def _donor_pairs_for_subject(subject: str, donors: Any) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    if not isinstance(donors, list):
        return pairs
    for d in donors:
        root = _donor_root_name(d)
        if root:
            pairs.add((subject, root))
    return pairs


def _extract_raw_donor_pairs(
    domain: str,
    raw_data: Mapping[str, Any],
    competitors_raw: list[Any],
) -> set[tuple[str, str]]:
    raw_pairs = _donor_pairs_for_subject(
        domain, raw_data.get("client", {}).get("donors", [])
    )
    for c in competitors_raw:
        if isinstance(c, dict) and c.get("domain"):
            raw_pairs |= _donor_pairs_for_subject(str(c["domain"]), c.get("donors", []))
    return raw_pairs


def _validate_donor_alignment(
    raw_pairs: set[tuple[str, str]],
    clf_donors: list[Any],
) -> None:
    clf_pairs = {
        (str(d.get("subject_domain")), str(d.get("donor_domain")))
        for d in clf_donors
        if isinstance(d, dict) and d.get("subject_domain") and d.get("donor_domain")
    }

    if raw_pairs and clf_pairs and raw_pairs != clf_pairs:
        diff_samples = list(raw_pairs ^ clf_pairs)[:5]
        raise InputStructuralError(
            f"classified.json donor domains do not match raw.json donor domains: {diff_samples}"
        )


def _validate_production_timestamps(
    raw_produced: Any,
    clf_produced: Any,
) -> None:
    if isinstance(raw_produced, str) and isinstance(clf_produced, str):
        try:
            raw_dt = datetime.fromisoformat(raw_produced.replace("Z", "+00:00"))
            clf_dt = datetime.fromisoformat(clf_produced.replace("Z", "+00:00"))
            # Allow up to 2 seconds of clock / formatting tolerance (e.g. truncated microseconds)
            if (raw_dt - clf_dt).total_seconds() > 2.0:
                raise InputStructuralError(
                    f"classified.json produced_at ({clf_produced}) precedes raw.json produced_at ({raw_produced})"
                )
        except ValueError:
            pass


def _validate_structural_invariants(
    raw_data: Mapping[str, Any],
    classified_data: Mapping[str, Any],
) -> tuple[str, list[str], dict[str, Any]]:
    domain, raw_settings = _validate_raw_client_and_settings(raw_data)
    competitor_domains, competitors_raw = _validate_raw_competitors(raw_data, domain)

    clf_donors = classified_data.get("donors")
    if not isinstance(clf_donors, list):
        raise InputStructuralError("classified.json donors is missing or not a list")

    _validate_subject_alignment(
        domain, competitor_domains, competitors_raw, raw_data, clf_donors
    )

    raw_pairs = _extract_raw_donor_pairs(domain, raw_data, competitors_raw)
    _validate_donor_alignment(raw_pairs, clf_donors)

    _validate_production_timestamps(
        raw_data.get("produced_at"), classified_data.get("produced_at")
    )

    return domain, competitor_domains, raw_settings


def validate_historical_inputs(
    input_dir: Path | str,
    *,
    expected_raw_sha256: str | None = None,
    expected_classified_sha256: str | None = None,
) -> HistoricalImportData:
    """Validate raw.json and classified.json against schemas, hashes and invariants."""
    directory = Path(input_dir).resolve()
    raw_path, classified_path, raw_hash, classified_hash = _check_input_files_and_hashes(
        directory, expected_raw_sha256, expected_classified_sha256
    )
    raw_data, classified_data = _load_and_validate_schemas(raw_path, classified_path)
    domain, competitor_domains, raw_settings = _validate_structural_invariants(
        raw_data, classified_data
    )

    return HistoricalImportData(
        input_dir=directory,
        raw_path=raw_path,
        classified_path=classified_path,
        raw_data=raw_data,
        classified_data=classified_data,
        raw_sha256=raw_hash,
        classified_sha256=classified_hash,
        domain=domain,
        competitors=competitor_domains,
        settings_dict=raw_settings,
    )


def settings_from_historical_raw(
    raw_settings: Mapping[str, Any],
    *,
    priority_pages: Sequence[str] | None = None,
    tariff_targets: Mapping[str, Any] | None = None,
    narrative_mode: str = "off",
    narrative_response: str | None = None,
    narrative_handoff: str | None = None,
    classification_mode: str = "off",
    classification_handoff: str | None = None,
) -> PipelineSettings:
    """Extract truthful PipelineSettings from raw.json settings without guesswork."""
    geo_obj = raw_settings.get("geography", {})
    price_geo = geo_obj.get("price_geo") or raw_settings.get("geo") or "tier1"
    country_code = geo_obj.get("country_code") or raw_settings.get("country_code")

    region = geo_obj.get("region") or raw_settings.get("region")
    language_code = geo_obj.get("language_code") or raw_settings.get("language_code")

    cfg_payload: dict[str, Any] = {
        "geo": price_geo,
        "vertical": raw_settings.get("vertical", "standard"),
        "currency": raw_settings.get("currency", "EUR" if price_geo == "tier2" else "USD"),
        "country_code": country_code,
        "region": region,
        "language_code": language_code,
        "horizon": raw_settings.get("horizon_months", 12),
        "monotonicity": raw_settings.get("monotonicity", True),
        "backlink_sample_limit": raw_settings.get("backlink_sample_limit", 100),
        "top_pages_limit": raw_settings.get("top_pages_limit", 25),
        "organic_keywords_limit": raw_settings.get("organic_keywords_limit", 25),
        "narrative_mode": narrative_mode,
        "narrative_response": narrative_response,
        "narrative_handoff": narrative_handoff,
        "classification_mode": classification_mode,
        "classification_handoff": classification_handoff,
    }

    if priority_pages is not None:
        cfg_payload["priority_pages"] = list(priority_pages)
    elif "priority_pages" in raw_settings and isinstance(raw_settings["priority_pages"], Sequence):
        cfg_payload["priority_pages"] = list(raw_settings["priority_pages"])

    if tariff_targets is not None:
        normalized_targets = exact_tariff_targets(tariff_targets)
        if normalized_targets is not None:
            cfg_payload["tariff_targets"] = normalized_targets

    excluded = raw_settings.get("excluded_link_types")
    if isinstance(excluded, Sequence) and not isinstance(excluded, (str, bytes)):
        cfg_payload["excluded_link_types"] = list(excluded)
    wishes = raw_settings.get("anchor_wishes")
    if isinstance(wishes, Sequence) and not isinstance(wishes, (str, bytes)):
        cfg_payload["anchor_wishes"] = list(wishes)

    cfg = parse_pipeline_settings(cfg_payload)
    if narrative_mode is not None:
        cfg.narrative_mode = narrative_mode
    if narrative_handoff is not None:
        cfg.narrative_handoff = str(narrative_handoff)
    if narrative_response is not None:
        cfg.narrative_response = str(narrative_response)
    return cfg
