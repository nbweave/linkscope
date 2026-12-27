"""Versioned secret-free intake; saved version 1 identities retain their meaning."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

from linkscope.constants import (
    MAX_COMPETITORS,
    MIN_COMPETITORS,
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
)
from linkscope.launch.inputs import (
    LaunchError, domain, integer, local_path, money, new_directory,
    read_json, tariff_targets, text, write_new_json,
)

DEPTH_CAPS = {
    "backlink_sample_limit": MVP_CLASSIFICATION_SAMPLE_LIMIT,
    "top_pages_limit": MVP_TOP_PAGES_LIMIT,
    "organic_keywords_limit": MVP_ORGANIC_KEYWORDS_LIMIT,
}
CHOICES = {
    "geo": ("tier1", "tier2", "emerging"),
    "vertical": ("standard", "competitive", "high_competition"),
    "source": ("fixture", "manual", "ahrefs"),
    "output": ("deterministic", "host", "fake"),
}
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
FIELDS = {
    "version", "domain", "competitors", "currency", "client_budget", "horizon",
    "tariff_targets", "country_code", "language_code", "region", "context",
    "exact_nonspam_row_budget", "saved_from", "provider_money_ceiling", "donor_reads", "classification",
    *CHOICES, *DEPTH_CAPS,
}
# Server-owned (never from a form): a service replay of one failed run's retained collection.
RETAINED_REPLAY = "retained_replay"
RETAINED_REPLAY_CONTRACT = {"id": "service-retained-replay", "version": 1}
PEER_RETRY = "peer_retry"
PEER_RETRY_CONTRACT = {"id": "service-peer-retry", "version": 1}
AUTOMATIC_FIELDS = FIELDS | {RETAINED_REPLAY, PEER_RETRY}
_REPLAY_KEYS = frozenset({"contract", "origin_job_id", "origin_run", "eligibility_digest", "origin_finished_at",
                          "collection_captured_at"})
_REPLAY_JOB = re.compile(r"[0-9a-f]{32}")
_REPLAY_RUN = re.compile(r"run-[1-9][0-9]{0,5}")
_REPLAY_DIGEST = re.compile(r"[0-9a-f]{64}")
_REPLAY_CAPTURED = re.compile(r"[0-9A-Za-z:.+\-]{1,64}")


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()


def note(value: Any) -> str:
    value = text(value)
    if re.search(r"(?i)(?:api[-_ ]?key|password|secret|token)\s*[:=]|bearer\s", value):
        raise LaunchError("Evidence must not contain credentials or authorization headers.")
    return value


def competitors(value: Any, client: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_COMPETITORS:
        raise LaunchError("Competitors must be an array of 3-6 domains, or an empty discovery list.")
    result = [domain(item) for item in value]
    if result and len(result) < MIN_COMPETITORS:
        raise LaunchError("Supply 3-6 competitors, or explicitly request discovery with an empty list.")
    if len(result) != len(set(result)) or client in result:
        raise LaunchError("Competitors must be unique and exclude the client domain.")
    return result


def context_record(value: Any, *, version: int = 1) -> dict[str, Any]:
    fields = ("geo", "vertical", "country_code") if version == 2 else ("geo", "vertical")
    if not isinstance(value, dict) or set(value) - set(fields):
        raise LaunchError("Context evidence is limited to geography and vertical.")
    result = {}
    for field in fields:
        row = value.get(field, {"status": "supplied", "reason": "Supplied at intake.", "evidence": []})
        if not isinstance(row, dict) or set(row) != {"status", "reason", "evidence"}:
            raise LaunchError("Context needs status, reason and an evidence array.")
        statuses = ("supplied", "automatic", "evidence_derived", "clarification_required") if version == 2 else ("supplied", "proposed", "operator_confirmed")
        if row["status"] not in statuses:
            raise LaunchError("Unknown context evidence status.")
        evidence = row["evidence"]
        if not isinstance(evidence, list) or len(evidence) > 8:
            raise LaunchError("Supply at most eight short evidence notes per context field.")
        result[field] = {
            "status": row["status"], "reason": note(row["reason"]),
            "evidence": [note(item) for item in evidence],
        }
    return result


def _normalize_envelope(value: Any) -> None:
    if not isinstance(value, dict) or set(value) - FIELDS:
        raise LaunchError("Unknown launch fields; credentials and arbitrary CLI arguments are forbidden.")
    version = value.get("version", 1)
    if type(version) is not int or version != 1:
        raise LaunchError("Unsupported launch input version.")
    missing = [name for name in ("domain", *CHOICES) if name not in value]
    if missing:
        raise LaunchError("Missing essentials: " + ", ".join(missing) + ".")


def _normalize_choices(value: dict[str, Any], result: dict[str, Any]) -> None:
    for name, choices in CHOICES.items():
        item = text(value[name], limit=32).lower()
        if name == "vertical" and _SLUG_RE.fullmatch(item):
            result[name] = item
            continue
        if item not in choices:
            raise LaunchError("Choose one unambiguous value for " + name + ": " + ", ".join(choices) + ".")
        result[name] = item


def _normalize_competitors(value: dict[str, Any], result: dict[str, Any], *, base: Path | None) -> None:
    result["competitors"] = competitors(value.get("competitors", []), result["domain"])
    if "saved_from" in value:
        result["saved_from"] = str(local_path(value["saved_from"], base=base))
        if not result["competitors"]:
            raise LaunchError("Saved rebuild needs the original explicit competitor identity.")
    if result["source"] != "ahrefs" and not result["competitors"]:
        raise LaunchError("Offline launches need 3-6 explicit rivals. Blank-list provider discovery is a separately authorized Ahrefs action.")


def _normalize_currency(value: dict[str, Any], result: dict[str, Any]) -> None:
    # Only absence delegates to the core mapping. Invalid explicit values are errors.
    from linkscope.pipeline.settings import default_currency

    currency = value["currency"] if "currency" in value else default_currency(result["geo"])
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency.strip().upper()):
        raise LaunchError("Currency must be a 3-letter ISO-4217 code (e.g. USD, EUR, GBP).")
    result["currency"] = currency.strip().upper()


def _normalize_budgets(value: dict[str, Any], result: dict[str, Any]) -> None:
    for name in ("client_budget", "provider_money_ceiling"):
        if name in value:
            result[name] = money(value[name])
    if "horizon" in value:
        result["horizon"] = integer(value["horizon"], 1, 120)
    if "tariff_targets" in value:
        result["tariff_targets"] = tariff_targets(value["tariff_targets"])
    if (
        result["output"] in ("host", "fake")
        and "client_budget" in result
        and "tariff_targets" not in result
    ):
        raise LaunchError("Narrative requires explicit starter/standard/growth/scale monetary targets before starting.")
    result["exact_nonspam_row_budget"] = integer(value.get("exact_nonspam_row_budget", 0), 0, 1_000_000_000)


def _normalize_locales_and_depths(value: dict[str, Any], result: dict[str, Any]) -> None:
    for name, pattern in (("country_code", r"[A-Z]{2}"), ("language_code", r"[a-z]{2,3}(?:-[A-Za-z]{2,8})?")):
        if name in value:
            item = text(value[name], limit=32)
            item = item.upper() if name == "country_code" else item
            if not re.fullmatch(pattern, item):
                raise LaunchError("Invalid country or language code.")
            result[name] = item
    if "region" in value:
        result["region"] = note(value["region"])
    for name, cap in DEPTH_CAPS.items():
        if name in value:
            result[name] = integer(value[name], 1, cap)
    if result["source"] == "ahrefs":
        if any(name not in result for name in ("country_code", *DEPTH_CAPS)):
            raise LaunchError("Ahrefs identity needs country_code and all three explicit collection depths.")


def _normalize_donor_reads(value: dict[str, Any], result: dict[str, Any]) -> None:
    """Live collection reads donor pages by default; only an explicit opt-out is recorded."""
    if "donor_reads" not in value:
        return
    choice = value["donor_reads"]
    if type(choice) is not bool:
        raise LaunchError("donor_reads must be true or false.")
    if choice and (result["source"] != "ahrefs" or "saved_from" in result):
        raise LaunchError("Donor reads need a fresh live Ahrefs collection; fixture, manual and saved runs have none.")
    if not choice:
        result["donor_reads"] = False


def retained_replay(value: Any) -> dict[str, Any]:
    """Exact shape of the server-owned replay block (re-validated by the service before admission)."""
    if not isinstance(value, dict) or set(value) != _REPLAY_KEYS:
        raise LaunchError("Retained replay block has an unknown shape.")
    contract = value["contract"]
    if (not isinstance(contract, dict) or set(contract) != {"id", "version"} or contract["id"] != RETAINED_REPLAY_CONTRACT["id"]
            or type(contract["version"]) is not int or contract["version"] != RETAINED_REPLAY_CONTRACT["version"]):
        raise LaunchError("Unsupported retained replay contract.")
    origin, run, digest = value["origin_job_id"], value["origin_run"], value["eligibility_digest"]
    if not (isinstance(origin, str) and _REPLAY_JOB.fullmatch(origin)):
        raise LaunchError("Retained replay origin job id is invalid.")
    # <data_dir>/runs/<origin_job_id>/run-N, absolute and already normal (no alias components).
    if (not isinstance(run, str) or len(run) > 4096 or "\x00" in run or not os.path.isabs(run)
            or os.path.normpath(run) != run or not _REPLAY_RUN.fullmatch(Path(run).name)
            or Path(run).parent.name != origin or Path(run).parent.parent.name != "runs"):
        raise LaunchError("Retained replay origin run is not a service run directory of that job.")
    if not (isinstance(digest, str) and _REPLAY_DIGEST.fullmatch(digest)):
        raise LaunchError("Retained replay eligibility digest is invalid.")
    finished = value["origin_finished_at"]
    if type(finished) not in (int, float) or not math.isfinite(finished) or finished <= 0:
        raise LaunchError("Retained replay origin end time is invalid.")
    captured = value["collection_captured_at"]
    if not (isinstance(captured, str) and _REPLAY_CAPTURED.fullmatch(captured)):
        raise LaunchError("Retained replay collection time is invalid.")
    return {"contract": dict(RETAINED_REPLAY_CONTRACT), "origin_job_id": origin, "origin_run": run,
            "eligibility_digest": digest, "origin_finished_at": finished, "collection_captured_at": captured}


def _normalize_retained_replay(value: dict[str, Any], result: dict[str, Any]) -> None:
    """A replay re-admits the original collection: explicit identity, no live source, no reads, no rebuild."""
    if RETAINED_REPLAY not in value:
        return
    block = retained_replay(value[RETAINED_REPLAY])
    if "saved_from" in value or value.get("donor_reads") is True:
        raise LaunchError("A retained replay never rebuilds a saved bundle or reads donor pages.")
    if (result.get("source"), result.get("output"), result.get("classification")) != ("ahrefs", "host", "host"):
        raise LaunchError("A retained replay continues only an Ahrefs host-classification run.")
    if not result["competitors"]:
        raise LaunchError("A retained replay needs the original explicit competitors.")
    if any(field not in value for field in ("geo", "vertical", "country_code", "currency")):
        raise LaunchError("A retained replay needs the original explicit context and currency.")
    result[RETAINED_REPLAY] = block


def peer_retry(value: dict, normalized: dict) -> dict:
    block = value[PEER_RETRY]
    required = {"contract", "origin_job_id", "origin_run", "eligibility_digest", "origin_finished_at", "origin_expires_at"}
    if (not isinstance(block, dict) or set(block) != required or block.get("contract") != PEER_RETRY_CONTRACT
            or type(block["contract"].get("version")) is not int):
        raise LaunchError("Unsupported peer retry contract.")
    # Share the existing strict service-run path and digest validation.
    checked = retained_replay(dict({key: value for key, value in block.items() if key != "origin_expires_at"},
                                  contract=RETAINED_REPLAY_CONTRACT, collection_captured_at="retained"))
    expiry = block["origin_expires_at"]
    if type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= checked["origin_finished_at"]:
        raise LaunchError("Peer retry retention deadline is invalid.")
    checked["origin_expires_at"] = expiry
    if (RETAINED_REPLAY in value or "saved_from" in value or normalized["competitors"]
            or normalized["source"] != "ahrefs"
            or any(key not in normalized for key in ("geo", "vertical", "country_code", "currency"))):
        raise LaunchError("Peer retry requires the original explicit context and no competitors.")
    return {key: (dict(PEER_RETRY_CONTRACT) if key == "contract" else checked[key]) for key in required}


def live_source(spec: dict[str, Any]) -> bool:
    """A fresh paid Ahrefs collection: never a saved rebuild and never a retained replay."""
    return spec["source"] == "ahrefs" and "saved_from" not in spec and RETAINED_REPLAY not in spec


def donor_reads_requested(spec: dict[str, Any]) -> bool:
    """A live, non-saved spec reads donor pages unless it opted out (contract 7.1)."""
    return spec.get("source") == "ahrefs" and "saved_from" not in spec and spec.get("donor_reads", True) is not False


def normalize(value: Any, *, base: Path | None = None) -> dict[str, Any]:
    if isinstance(value, dict) and value.get("version") == 2:
        return normalize_automatic(value, base=base)
    _normalize_envelope(value)
    result: dict[str, Any] = {"version": 1, "domain": domain(value["domain"])}
    _normalize_choices(value, result)
    if "classification" in value:
        mode = text(value["classification"], limit=32).lower()
        if mode not in {"off", "host"}:
            raise LaunchError("Classification must be off or host.")
        result["classification"] = mode
    _normalize_competitors(value, result, base=base)
    _normalize_currency(value, result)
    result["context"] = context_record(value.get("context", {}))
    _normalize_budgets(value, result)
    _normalize_locales_and_depths(value, result)
    _normalize_donor_reads(value, result)
    return result


def _normalize_automatic_choices(value: dict[str, Any], result: dict[str, Any]) -> None:
    for field, choices in CHOICES.items():
        fallback = {"source": "ahrefs", "output": "host"}.get(field)
        if field not in value and fallback is None:
            continue
        item = text(value.get(field, fallback), limit=32).lower()
        if field == "vertical" and _SLUG_RE.fullmatch(item):
            result[field] = item
            continue
        if item not in choices:
            raise LaunchError("Choose one unambiguous documented context or launch mode.")
        result[field] = item
    mode = text(value.get("classification", "host"), limit=32).lower()
    if mode not in {"off", "host"}:
        raise LaunchError("Classification must be off or host.")
    result["classification"] = mode


def _normalize_automatic_budgets(value: dict[str, Any], result: dict[str, Any]) -> None:
    # Preserve explicit zero and all saved semantics; this is one aggregate reserve.
    for name in ("client_budget", "provider_money_ceiling"):
        if name in value:
            result[name] = money(value[name])
    if "horizon" in value:
        result["horizon"] = integer(value["horizon"], 1, 120)
    if "tariff_targets" in value:
        result["tariff_targets"] = tariff_targets(value["tariff_targets"])
    if result["output"] == "fake" and "client_budget" in result and "tariff_targets" not in result:
        raise LaunchError("Budget-only fake output has no bound host continuation; use deterministic or host output.")
    result["exact_nonspam_row_budget"] = integer(value.get("exact_nonspam_row_budget", 0 if "saved_from" in value else 10_000), 0, 1_000_000_000)


def normalize_automatic(value: Any, *, base: Path | None = None) -> dict[str, Any]:
    """Materialize fresh policy before hashing, without guessing business context."""
    if not isinstance(value, dict) or set(value) - AUTOMATIC_FIELDS or type(value.get("version", 2)) is not int or value.get("version", 2) != 2:
        raise LaunchError("Use only documented nonsecret version 2 launch fields.")
    if "domain" not in value:
        raise LaunchError("Client identity is ambiguous. Supply its factual root domain before any paid work.")
    result: dict[str, Any] = {"version": 2, "domain": domain(value["domain"])}
    _normalize_automatic_choices(value, result)
    _normalize_competitors(value, result, base=base)
    records = dict(value.get("context", {})) if isinstance(value.get("context", {}), dict) else value.get("context")
    if isinstance(records, dict):
        for field in ("geo", "vertical", "country_code"):
            records.setdefault(field, {"status": "supplied" if field in value else "clarification_required",
                                       "reason": "Supplied at intake." if field in value else "Host factual resolution required before paid work.", "evidence": []})
    result["context"] = context_record(records, version=2)
    _normalize_automatic_budgets(value, result)
    # Reuse locale validation; defer only the required country until host evidence.
    locale_value = dict(value)
    for field, cap in DEPTH_CAPS.items():
        locale_value.setdefault(field, cap)
    temporary = dict(result, source="manual")
    _normalize_locales_and_depths(locale_value, temporary)
    result.update({field: temporary[field] for field in ("country_code", "language_code", "region", *DEPTH_CAPS) if field in temporary})
    if "geo" in result:
        _normalize_currency(value, result)
    elif "currency" in value:
        temporary["geo"] = "tier1"
        _normalize_currency(value, temporary)
        result["currency"] = temporary["currency"]
    _normalize_donor_reads(value, result)
    _normalize_retained_replay(value, result)
    if PEER_RETRY in value:
        result[PEER_RETRY] = peer_retry(value, result)
    return result


def save(value: Any, outdir: Path, *, base: Path | None = None) -> Path:
    spec = normalize(value, base=base)
    run = new_directory(outdir)
    write_new_json(run / "launch-input.json", spec)
    if "tariff_targets" in spec:
        write_new_json(run / "tariff-targets.json", spec["tariff_targets"])
    return run


def load(run: Path) -> dict[str, Any]:
    run = local_path(run)
    spec = normalize(read_json(run / "launch-input.json"), base=run)
    if spec["version"] == 2 and (run / "resolved-input.json").exists():
        record = read_json(run / "resolved-input.json")
        if not isinstance(record, dict) or set(record) != {"request_sha256", "input"} or record["request_sha256"] != fingerprint(spec):
            raise LaunchError("Original automatic request changed; no continuation admitted.")
        resolved = normalize(record["input"], base=run)
        mutable = {"geo", "vertical", "country_code", "language_code", "region", "currency", "context"}
        if any(resolved.get(field) != item for field, item in spec.items() if field not in mutable) or any(resolved.get(field) != spec[field] for field in mutable - {"context"} if field in spec):
            raise LaunchError("Automatic context changed an explicitly supplied identity or scope.")
        required = ("geo", "vertical", "country_code", "currency") if resolved["source"] == "ahrefs" else ("geo", "vertical", "currency")
        if any(field not in resolved for field in required):
            raise LaunchError("Automatic business context is incomplete.")
        spec = resolved
    if "tariff_targets" in spec and read_json(run / "tariff-targets.json") != spec["tariff_targets"]:
        raise LaunchError("Tariff input drift detected; preserve the original input record.")
    return spec
