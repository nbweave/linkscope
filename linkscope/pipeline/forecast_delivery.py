"""SA-07 forecast provenance and durable client-delivery policy."""

from __future__ import annotations

import json
import math
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker

from linkscope.forecast.diagnostics import document_scenario_order_diagnostics
from linkscope.forecast.policy import (
    document_display_policy_is_intact,
    document_uses_pipeline_curve_defaults,
)
from linkscope.pipeline.status import DiagnosticCode

_READY_ACHIEVABLE_MODES = frozenset({"if", "template_if"})
_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_PATH = _ROOT / "design" / "schemas" / "forecast.schema.json"


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def forecast_document_is_valid(document: Any) -> bool:
    """Validate the complete published forecast contract, not a marker dialect."""
    return (
        isinstance(document, Mapping)
        and _finite_json_numbers(document)
        and not any(_validator().iter_errors(document))
        and _v3_quantities_intact(document)
    )


def _v3_quantities_intact(document: Mapping[str, Any]) -> bool:
    """Cross-field invariants that JSON Schema cannot express arithmetically.

    Older artifacts retain their historical nullable/root-optional dialect.
    The new producer records the complete intermediate warning basis, its base
    ratio, and each block's month-zero and final-achievable quantities.
    """
    return document_display_policy_is_intact(document)


def client_forecast_delivery_ready(document: Any, manifest: Any) -> bool:
    """Require inherited-IF provenance and no observed scenario inversion.

    ``if`` and ``template_if`` are source-equivalent exact tokens. Explicit
    ``max``, missing, malformed, padded or hash-incoherent provenance, an
    incomplete forecast document, and an observed
    ``FORECAST_SCENARIO_ORDER_BROKEN`` condition fail closed when scenario ordering fails
    remains open. Version 3 preserves engine diagnostics and reconstructs
    order from curve starts and arrays, including flat series. Its shifts must
    match the defaults actually used by the pipeline adapter; a pure-API custom
    shift document cannot inherit a manifest that does not record those settings.
    legacy documents retain their array-based reconstruction. ``forecast.run_id`` is not bound to
    ``created_by_run_id``. A valid full v3 forecast may carry a high-potential
    warning. Legacy potential-only artifacts remain readable but have no
    complete monthly forecast to approve for delivery.
    """
    if not isinstance(document, Mapping) or not isinstance(manifest, Mapping):
        return False
    if not _stored_manifest_identity_intact(manifest):
        return False
    mode = _manifest_achievable_mode(manifest)
    if mode not in _READY_ACHIEVABLE_MODES:
        return False
    if not forecast_document_is_valid(document):
        return False
    if document.get("forecast_mode") != "full":
        return False
    if not document_uses_pipeline_curve_defaults(document):
        return False
    try:
        observed = document_scenario_order_diagnostics(document)
    except (TypeError, ValueError, ArithmeticError, OverflowError):
        return False
    return not any(
        item.code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN for item in observed
    )


def load_forecast_delivery_readiness(workbook_path: Path | None) -> bool | None:
    """Load sibling forecast + manifest evidence for the disposition seam."""
    if workbook_path is None or not workbook_path.is_file():
        return None
    forecast_path = workbook_path.with_name("forecast.json")
    manifest_path = workbook_path.with_name("run-manifest.json")
    if not forecast_path.is_file() or not manifest_path.is_file():
        return False
    try:
        document = json.loads(forecast_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return client_forecast_delivery_ready(document, manifest)


def _stored_manifest_identity_intact(manifest: Mapping[str, Any]) -> bool:
    # Lazy import: manifest.py imports delivery, which imports this module.
    from linkscope.pipeline.manifest import verify_stored_manifest_identity

    return verify_stored_manifest_identity(manifest)


def _manifest_achievable_mode(manifest: Mapping[str, Any]) -> Any:
    input_block = manifest.get("input")
    if not isinstance(input_block, Mapping):
        return None
    settings = input_block.get("settings")
    if not isinstance(settings, Mapping):
        return None
    forecast = settings.get("forecast")
    if not isinstance(forecast, Mapping):
        return None
    return forecast.get("achievable_mode")


def _finite_json_numbers(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, int | str):
        return True
    if isinstance(value, Mapping):
        return all(_finite_json_numbers(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_finite_json_numbers(item) for item in value)
    return True
