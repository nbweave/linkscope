# -*- coding: utf-8 -*-
"""Atomic write and validation of stage outputs."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.constants import SOLD_LINK_TYPES
from linkscope.pipeline.tariff_delivery import tariff_document_is_valid
from linkscope.tariffs.constants import SCHEMA_VERSION as TARIFFS_SCHEMA_VERSION
from linkscope.tariffs.profiles import tier_metadata

_OPERATOR_EXACT_READABLE_VERSIONS = frozenset({"1.1.0", TARIFFS_SCHEMA_VERSION})


def write_json_atomic(path: Path, document: Mapping[str, Any]) -> None:
    """Write via *.tmp and rename: on error the target file is not created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def is_failed_envelope(payload: Any) -> bool:
    """A mapping with status FAILED is never a successful stage document."""
    return isinstance(payload, dict) and payload.get("status") == "FAILED"


JSON_STAGE_IDENTITY: Mapping[str, tuple[str, ...]] = {
    "collect": ("client",),
    "classify": ("donors",),
    "analyze": ("client",),
    "tariffs": ("tariffs",),
    "forecast": ("forecast_mode",),
    "plan": ("first_month",),
}

_TARIFF_QUANTITY_KEYS = SOLD_LINK_TYPES
_AVERAGE_META = frozenset(
    {"scope", "formula", "values", "cells", "missing_average_for"}
)


def _nonempty_mapping(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value)


def _occupied(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, Mapping):
        return bool(value)
    if isinstance(value, (str, bytes)):
        return bool(str(value).strip())
    return True


def _collect_client(payload: Mapping[str, Any]) -> bool:
    client = payload.get("client")
    if not isinstance(client, Mapping):
        return False
    domain = client.get("domain")
    return isinstance(domain, str) and bool(domain.strip())


def _analyze_metrics(payload: Mapping[str, Any]) -> bool:
    metrics = payload.get("metrics")
    if not isinstance(metrics, Mapping) or not metrics:
        return False
    return any(isinstance(block, Mapping) and bool(block) for block in metrics.values())


def _analyze_averages(payload: Mapping[str, Any]) -> bool:
    averages = payload.get("averages")
    if not isinstance(averages, Mapping) or not averages:
        return False
    values = averages.get("values")
    if isinstance(values, Mapping) and any(_occupied(item) for item in values.values()):
        return True
    return any(
        key not in _AVERAGE_META and _occupied(item)
        for key, item in averages.items()
    )


def _tariff_block_target(block: Any) -> Decimal | None:
    """Validate one complete block and retain its parsed, nonnegative target."""
    if not isinstance(block, Mapping):
        return None
    quantities = block.get("quantities")
    if not isinstance(quantities, Mapping) or set(quantities) != _TARIFF_QUANTITY_KEYS:
        return None
    if not all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
        for value in quantities.values()
    ):
        return None
    amounts: list[Decimal] = []
    for key in ("target_amount", "total"):
        raw = block.get(key)
        if isinstance(raw, bool):
            return None
        try:
            number = Decimal(str(raw).strip())
        except (InvalidOperation, ValueError):
            return None
        if not number.is_finite() or number < 0:
            return None
        amounts.append(number)
    return amounts[0]


def _tariffs_envelope_complete(payload: Mapping[str, Any]) -> bool:
    """Require the run, settings, price and volume groups used by resume."""
    return (
        isinstance(payload.get("run_id"), str)
        and bool(payload["run_id"].strip())
        and isinstance(payload.get("produced_at"), str)
        and bool(payload["produced_at"].strip())
        and isinstance(payload.get("settings"), Mapping)
        and {
            "geography",
            "currency",
            "vertical",
            "horizon_months",
            "monotonicity",
        }.issubset(payload["settings"])
        and isinstance(payload.get("price_list"), Mapping)
        and {"currency", "price_geo", "vertical", "unit_prices"}.issubset(
            payload["price_list"]
        )
        and isinstance(payload.get("volume"), Mapping)
        and {"D", "k", "L", "N", "G"}.issubset(payload["volume"])
    )


def _operator_exact_mapping_complete(payload: Mapping[str, Any]) -> bool:
    """Recognize complete operator_exact target mapping."""
    mapping = payload.get("target_mapping")
    if not isinstance(mapping, Mapping):
        return False
    return (
        payload.get("schema_version") in _OPERATOR_EXACT_READABLE_VERSIONS
        and set(mapping)
        == {
            "mode",
            "complete",
            "target_input_sha256",
            "delivery_authority",
            "unresolved_decisions",
        }
        and mapping.get("mode") == "operator_exact"
        and mapping.get("complete") is True
        and isinstance(mapping.get("target_input_sha256"), str)
        and isinstance(mapping.get("delivery_authority"), bool)
        and mapping.get("unresolved_decisions") == []
    )


def _tariffs_complete(payload: Mapping[str, Any]) -> bool:
    if not tariff_document_is_valid(payload):
        return False
    tariffs = payload.get("tariffs")
    if not isinstance(tariffs, Mapping) or not tariffs:
        return False
    if not _tariffs_envelope_complete(payload):
        return False
    meta = tier_metadata(payload)
    target_amounts: list[Decimal] = []
    for key in meta.tier_order:
        amount = _tariff_block_target(tariffs.get(key))
        if amount is None:
            return False
        target_amounts.append(amount)
    if not all(amount > 0 for amount in target_amounts):
        return False
    if target_amounts != sorted(target_amounts):
        return False
    return _operator_exact_mapping_complete(payload)


def _forecast_complete(payload: Mapping[str, Any]) -> bool:
    mode = payload.get("forecast_mode")
    if not (isinstance(mode, str) and mode.strip()):
        return False
    return _nonempty_mapping(payload.get("baseline")) or _nonempty_mapping(
        payload.get("by_tariff")
    )


def _plan_complete(payload: Mapping[str, Any]) -> bool:
    first = payload.get("first_month")
    if not isinstance(first, Mapping) or len(first) < 2:
        return False
    for block in first.values():
        if not isinstance(block, Mapping) or not isinstance(block.get("rows"), list):
            return False
    return True


def matches_stage_identity(payload: Mapping[str, Any], stage: str) -> bool:
    """True when payload is this stage, not a sibling or incomplete dialect."""
    if stage == "collect":
        return (
            _collect_client(payload)
            and isinstance(payload.get("competitors"), list)
            and "averages" not in payload
            and "metrics" not in payload
        )
    if stage == "analyze":
        return (
            "client" in payload
            and (_analyze_averages(payload) or _analyze_metrics(payload))
            and "ahrefs_date" not in payload
            and "domains" not in payload
        )
    if stage == "classify":
        # Fixture raw.json has donors: [] plus domains; that is still collect.
        # Empty donors remains a valid force_from / empty-classification skip.
        return (
            isinstance(payload.get("donors"), list)
            and "domains" not in payload
            and "averages" not in payload
        )
    if stage == "tariffs":
        return _tariffs_complete(payload)
    if stage == "forecast":
        return _forecast_complete(payload)
    if stage == "plan":
        return _plan_complete(payload)
    required = JSON_STAGE_IDENTITY.get(stage, ())
    return all(key in payload for key in required)


def is_valid_json_file(
    path: Path, *, required_keys: Sequence[str] = ()
) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    try:
        payload = load_json(path)
    except (OSError, json.JSONDecodeError):
        return False
    if is_failed_envelope(payload):
        return False
    if not isinstance(payload, dict):
        return False
    return all(key in payload for key in required_keys)


def is_valid_stage_json(path: Path, stage: str) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    try:
        payload = load_json(path)
    except (OSError, json.JSONDecodeError):
        return False
    if is_failed_envelope(payload):
        return False
    if not isinstance(payload, dict):
        return False
    return matches_stage_identity(payload, stage)


def is_valid_xlsx_file(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < 32:
        return False
    try:
        import zipfile

        import openpyxl
    except ImportError:
        return False
    if not zipfile.is_zipfile(path):
        return False
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=False)
        book.close()
    except Exception:
        return False
    return True


def is_valid_xlsx_with_sheets(path: Path, required_sheets: Sequence[str]) -> bool:
    """Validate an xlsx against its complete ordered worksheet contract."""
    if not is_valid_xlsx_file(path):
        return False
    try:
        import openpyxl

        book = openpyxl.load_workbook(path, read_only=True, data_only=False)
        sheetnames = tuple(book.sheetnames)
        book.close()
    except Exception:
        return False
    return tuple(required_sheets) == sheetnames


def is_valid_report_xlsx(path: Path) -> bool:
    """Fail-closed resume gate for a cached report.xlsx.

    The ordered sheet contract alone cannot tell a usable cached report from one
    that kept its ordered sheets but lost its DR chart, its Ahrefs attribution, or
    picked up a formula, so the same postcondition the builder enforces is
    replayed here. Imports stay inside the function: linkscope.reporting pulls in the
    whole rendering stack, and this module is imported by the pipeline itself.
    """
    try:
        from linkscope.reporting.contracts import SHEET_NAMES
        from linkscope.reporting.workbook import validate_saved_report_workbook
    except ImportError:
        return False
    if not is_valid_xlsx_with_sheets(path, SHEET_NAMES):
        return False
    try:
        # Broad on purpose, and only here: a hostile or truncated file makes
        # openpyxl raise almost anything (OSError, BadZipFile, KeyError, ...).
        # The imports above stay outside this guard so a real code breakage is
        # not silently downgraded to "cached report is invalid".
        validate_saved_report_workbook(path)
    except Exception:
        return False
    return True


def cleanup_tmp_files(outdir: Path) -> None:
    if not outdir.is_dir():
        return
    for item in outdir.glob("*.tmp"):
        item.unlink(missing_ok=True)
    for item in outdir.glob("*.xlsx.tmp"):
        item.unlink(missing_ok=True)
