"""Bound automatic context and peer decisions; source prose is untrusted data."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from linkscope.launch.inputs import LaunchError, domain
from linkscope.launch.spec import competitors, context_record, fingerprint, normalize, note


def resolve_context(request: dict[str, Any], response: Any) -> dict[str, Any]:
    fields = {"domain", "geo", "vertical", "country_code", "language_code", "region", "context"}
    if not isinstance(response, dict) or set(response) - fields or response.get("domain") != request["domain"]:
        raise LaunchError("Context must resolve this exact client, using documented factual fields.")
    merged = dict(request)
    for field in fields - {"domain", "context"}:
        if field in response:
            if field in request and response[field] != request[field]:
                raise LaunchError("Context cannot replace a supplied market or business identity.")
            merged[field] = response[field]
    evidence = context_record(response.get("context", request["context"]), version=2)
    required = ("geo", "vertical", "country_code") if request["source"] == "ahrefs" else ("geo", "vertical")
    for field in required:
        if field not in merged:
            raise LaunchError("Business context remains uncertain; ask one factual clarification before paid work.")
        if field not in request and (evidence[field]["status"] not in {"automatic", "evidence_derived"} or not evidence[field]["evidence"]):
            raise LaunchError("Derived context needs bounded factual evidence and an honest automatic status.")
        if field in request and request["context"][field]["status"] == "supplied":
            evidence[field] = request["context"][field]
    merged["context"] = evidence
    return normalize(merged)


def validate_pool(pool: Any, spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(pool, dict) or (
        pool.get("checkpoint_version") != "1.0.0"
        or pool.get("artifact_kind") != "competitor_approval_checkpoint"
        or pool.get("approval_required") is not True
        or pool.get("client_domain") != spec["domain"]
        or pool.get("country_code") != spec["country_code"]
        or pool.get("required_approved_count") != {"min": 3, "max": 6}
        or pool.get("candidate_response_complete") is not True
    ):
        raise LaunchError("Discovery checkpoint is foreign, incomplete or invalid; no collection admitted.")
    rows = pool.get("candidates")
    if not isinstance(rows, list) or len(rows) > 1000 or type(pool.get("candidate_count")) is not int or pool["candidate_count"] != len(rows):
        raise LaunchError("Discovery candidate rows are invalid.")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise LaunchError("Candidate rows must be bounded domain data.")
        host = domain(row.get("domain"))
        if host == spec["domain"] or host in result:
            raise LaunchError("Discovery contains duplicate or client identities.")
        if "selectable" in row and type(row["selectable"]) is not bool:
            raise LaunchError("Candidate suitability flag is invalid.")
        result[host] = row
    return result


def _evidence(value: Any, rival: str) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise LaunchError("Every chosen peer needs bounded business and market evidence.")
    result = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"kind", "reference", "observation"} or row["kind"] not in {"ahrefs_candidate", "public_evidence", "supplied_context"}:
            raise LaunchError("Peer evidence must identify its factual source.")
        reference = note(row["reference"])
        if row["kind"] == "ahrefs_candidate" and domain(reference) != rival:
            raise LaunchError("Candidate evidence refers to another peer.")
        if row["kind"] == "public_evidence":
            try:
                url = urlsplit(reference)
                if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment or url.port not in {None, 80, 443}:
                    raise ValueError
                domain(url.hostname)
            except (ValueError, LaunchError):
                raise LaunchError("Public evidence requires a bounded credential-free web reference.") from None
        result.append({"kind": row["kind"], "reference": reference, "observation": note(row["observation"])})
    return result


def select_peers(spec: dict[str, Any], pool: Any, response: Any) -> dict[str, Any]:
    allowed = validate_pool(pool, spec)
    if not isinstance(response, dict) or set(response) != {"client_domain", "country_code", "pool_sha256", "recommendations"} or response["client_domain"] != spec["domain"] or response["country_code"] != spec["country_code"] or response["pool_sha256"] != fingerprint(pool):
        raise LaunchError("Automatic peer response is not bound to this client, market and checkpoint.")
    rows = response["recommendations"]
    if not isinstance(rows, list) or len(rows) != 3:
        raise LaunchError("Automatic discovery chooses exactly three suitable peers; supplied cohorts remain unchanged.")
    normalized = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"domain", "business_model_fit", "market_fit", "rationale", "evidence"} or row["business_model_fit"] is not True or row["market_fit"] is not True:
            raise LaunchError("Every selected peer requires supported business-model and intended-market fit.")
        host = domain(row["domain"])
        if host not in allowed or allowed[host].get("selectable") is False:
            raise LaunchError("Automatic selection includes an unavailable or out-of-pool peer.")
        normalized.append({"domain": host, "business_model_fit": True, "market_fit": True,
                           "rationale": note(row["rationale"]), "evidence": _evidence(row["evidence"], host)})
    rivals = competitors([row["domain"] for row in normalized], spec["domain"])
    return {"version": 2, "launch_sha256": fingerprint(spec), "pool_sha256": fingerprint(pool),
            "selection_status": "evidence_derived", "operator_confirmed": False,
            "competitors": rivals, "recommendations": normalized}
