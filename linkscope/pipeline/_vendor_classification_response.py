"""Pure complete-set and supplied-citation validation for a host response."""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from linkscope.pipeline._vendor_classification_context import require
from linkscope.pipeline import _vendor_classification_policy as policy

ECHO_FIELDS = (
    "invocation_id", "raw_sha256", "context_sha256", "baseline_sha256",
    "packet_sha256", "prompt_sha256", "schema_sha256",
)
# Retry feedback codes: one per-donor PBN citation gap, or one coarse rejection.
FEEDBACK_CODES = ("pbn_network_citation_incomplete", "response_rejected_other")
MAX_FEEDBACK_ENTRIES = 64
# Per-donor evidence_refs row ids that are not that donor's own packet rows (row_feedback).
ROW_FEEDBACK_CODE = "evidence_row_invalid"
MAX_ROW_FEEDBACK_REFS = 8
QUOTE_FEEDBACK_CODE = "evidence_quote_mismatch"
SNIPPET_FIELDS = frozenset({"snippet_left", "snippet_right"})
_ROW_ID = re.compile(r"r:[0-9a-f]{64}\Z")


def _supplied(row: Mapping[str, Any], field: str) -> Any:
    if field in row["fields"]:
        value = row["fields"][field]
        require(value is not None)
        return value
    if field == "url_to":
        wrapper = row["context"]["url_to"]
        require(wrapper["status"] == "present")
        return wrapper["value"]
    require(field in {"snippet_left", "snippet_right"})
    wrapper = row["context"]["sides"][field.removeprefix("snippet_")]
    require(wrapper["status"] == "present")
    return wrapper["text"]


def _typed_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(_typed_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _quote_contains(quote: str, supplied: str, field: str) -> bool:
    """Compare snippet typography one character for one character; never rewrite source data."""
    if field in SNIPPET_FIELDS:
        return quote.replace("\u202f", " ") in supplied.replace("\u202f", " ")
    return quote in supplied


def _reference(ref: Any, rows: Mapping[str, Any]) -> bool:
    require(type(ref) is dict and set(ref) in (
        {"row_id", "field", "value"}, {"row_id", "field", "quote"},
    ))
    require(type(ref["row_id"]) is str and ref["row_id"] in rows)
    require(type(ref["field"]) is str)
    supplied = _supplied(rows[ref["row_id"]], ref["field"])
    if "quote" in ref:
        quote = ref["quote"]
        require(type(quote) is str and 0 < len(quote) <= 200)
        require(type(supplied) is str and _quote_contains(quote, supplied, ref["field"]))
    else:
        require(_typed_equal(ref["value"], supplied))
    return ref["field"] not in {"is_spam", "domain_rating_source"} and supplied not in (None, "", [])


def _substantive_reference(ref: Mapping[str, Any], rows: Mapping[str, Any]) -> bool:
    """Vendor flags, a CMS name or a bare donor root cannot name a placement."""
    field = ref["field"]
    if field in {"page_type_source", "page_category_source", "snippet_left", "snippet_right"}:
        return bool(_supplied(rows[ref["row_id"]], field))
    if field == "url_from":
        path = urlsplit(_supplied(rows[ref["row_id"]], field)).path
        return bool(path and path != "/")
    return False


def _support_candidates(item: Mapping[str, Any], donor: Mapping[str, Any], packet: Mapping[str, Any]):
    """Yield (family_id, row_id, path, missing field names) per qualified signal, in check order."""
    families = {family["family_id"]: family for family in packet.get("network_families", [])}
    for network_ref in item["network_refs"]:
        family = families[network_ref["family_id"]]
        for row in policy._qualified_rows(donor, family):
            for path, field, quote in policy._signals(row):
                if policy._signal_basis(field) != family["signal_basis"] or quote.casefold() != family["signal_signature"]:
                    continue
                required = [("url_from", path), (field, quote)]
                if family["signal_basis"] != "retained_vendor_offer":
                    required.extend(policy._page_context(row))
                missing = [name for name, value in required
                           if not _cited_signal(item["evidence_refs"], row["row_id"], name, value)]
                yield family["family_id"], row["row_id"], path, missing


def _local_network_support(item: Mapping[str, Any], donor: Mapping[str, Any],
                           packet: Mapping[str, Any]) -> bool:
    # Lazy: stops at the first fully cited candidate, as the check always has.
    return any(not missing for *_, missing in _support_candidates(item, donor, packet))


def _cited_signal(refs, row_id, field, quote):
    # _reference has already checked exact typed values and actual substrings.
    return any(ref["row_id"] == row_id and ref["field"] == field
               and type(value := ref.get("quote", ref.get("value"))) is str
               and quote.casefold() in value.casefold() for ref in refs)


def _v2_policy(item: Mapping[str, Any], donor: Mapping[str, Any], packet: Mapping[str, Any],
               old: Mapping[str, Any], rows: Mapping[str, Any]) -> None:
    refs = item["network_refs"]
    require(type(refs) is list and len(refs) <= 3)
    seen = set()
    for ref in refs:
        policy.validate_network_ref(ref, donor, packet)
        require(ref["family_id"] not in seen)
        seen.add(ref["family_id"])
    category = item["category"]
    if category == "pbn" and "pbn" not in old["all_categories"]:
        require(bool(refs) and _local_network_support(item, donor, packet))
        # The allowed inference is deliberately unverified and uncalibrated.
        require(item["confidence"] == "low")
    if category == "web3":
        require(policy.web3_supported(donor, packet["taxonomy"]))
    if category in {"articles", "crowd", "submits", "regional_directory"}:
        require(any(_substantive_reference(ref, rows) for ref in item["evidence_refs"]))
    if category == "articles" and any(row["fields"].get("is_content") is False for row in rows.values()):
        require(item["confidence"] != "high")


def validate(response: Any, packet: Mapping[str, Any], identity: Mapping[str, Any],
             baseline: Mapping[str, Any], categories: tuple[str, ...]) -> list[Mapping[str, Any]]:
    require(type(response) is dict and set(response) == {"contract", "results", *ECHO_FIELDS})
    require(type(response["contract"]) is dict and set(response["contract"]) == {"id", "version"})
    require(response["contract"]["id"] == "vendor-classification")
    require(type(response["contract"].get("version")) is int)
    version = response["contract"]["version"]
    require(version in {1, 2})
    require(packet["contract"] == response["contract"]
            and type(packet["contract"].get("version")) is int)
    if version == 2:
        policy.validate_packet_policy(packet)
    require(all(response[key] == identity[key] for key in ECHO_FIELDS))
    require(type(response["results"]) is list and len(response["results"]) == len(packet["donors"]))
    donors = {item["donor_id"]: item for item in packet["donors"]}
    baseline_rows = {(row["subject_domain"], row["donor_domain"]): row for row in baseline["donors"]}
    seen = set()
    for item in response["results"]:
        fields = {"donor_id", "category", "confidence", "reason", "evidence_refs"}
        if version == 2:
            fields.add("network_refs")
        require(type(item) is dict and set(item) == fields)
        donor_id = item["donor_id"]
        require(type(donor_id) is str and donor_id in donors and donor_id not in seen)
        seen.add(donor_id)
        require(type(item["category"]) is str and item["category"] in categories)
        require(item["confidence"] in {"high", "medium", "low"})
        require(type(item["reason"]) is str and bool(item["reason"].strip()) and len(item["reason"]) <= 1000)
        require(type(item["evidence_refs"]) is list and len(item["evidence_refs"]) <= 8)
        donor = donors[donor_id]
        old = baseline_rows[(donor["subject_domain"], donor["donor_domain"])]
        # Explicit v1 compatibility never inherits the new network contract.
        if version == 1:
            require(item["category"] != "pbn" or "pbn" in old["all_categories"])
        rows = {row["row_id"]: row for row in donor["rows"]}
        supports = [_reference(ref, rows) for ref in item["evidence_refs"]]
        require(item["category"] == "other" or any(supports))
        if version == 2:
            _v2_policy(item, donor, packet, old, rows)
    require(seen == set(donors))
    return response["results"]


def _citation_gap(item: Mapping[str, Any], donor: Mapping[str, Any],
                  packet: Mapping[str, Any]) -> dict[str, Any] | None:
    """The best qualified row's missing citations for an otherwise well-referenced new-PBN item."""
    try:
        refs, networks = item["evidence_refs"], item["network_refs"]
        require(type(refs) is list and len(refs) <= 8 and type(networks) is list and 0 < len(networks) <= 3)
        rows = {row["row_id"]: row for row in donor["rows"]}
        for ref in refs:
            _reference(ref, rows)
        seen = set()
        for ref in networks:
            policy.validate_network_ref(ref, donor, packet)
            require(ref["family_id"] not in seen)
            seen.add(ref["family_id"])
        candidates = list(_support_candidates(item, donor, packet))
    except Exception:
        return None
    if not candidates or any(not missing for *_, missing in candidates):
        return None
    family_id, row_id, path, missing = min(candidates, key=lambda candidate: len(set(candidate[3])))
    return {"code": FEEDBACK_CODES[0], "donor_id": donor["donor_id"], "family_id": family_id,
            "row_id": row_id, "missing_fields": list(dict.fromkeys(missing)), "required_path_chars": len(path)}


def citation_feedback(response: Any, packet: Mapping[str, Any], identity: Mapping[str, Any],
                      baseline: Mapping[str, Any], categories: tuple[str, ...]) -> list[dict[str, Any]]:
    """Finite retry reasons for a rejected response; empty when validate accepts it.

Entries hold only codes, packet identifiers, field names and integers, never
source text, URLs, quotes or the required string, so they cannot complete a
citation by proxy. Gaps come from the same candidates the check evaluates.
"""
    try:
        validate(response, packet, identity, baseline, categories)
        return []
    except Exception:
        pass
    entries = []
    try:
        contract = response["contract"]
        require(type(contract) is dict and contract == packet["contract"]
                and contract.get("id") == "vendor-classification"
                and type(contract.get("version")) is int and contract["version"] == 2)
        policy.validate_packet_policy(packet)
        require(type(response["results"]) is list)
        donors = {item["donor_id"]: item for item in packet["donors"]}
        old_rows = {(row["subject_domain"], row["donor_domain"]): row for row in baseline["donors"]}
        seen = set()
        for item in response["results"]:
            donor_id = item.get("donor_id") if type(item) is dict else None
            if type(donor_id) is not str or donor_id not in donors or donor_id in seen:
                continue
            seen.add(donor_id)
            donor = donors[donor_id]
            old = old_rows[(donor["subject_domain"], donor["donor_domain"])]
            if item.get("category") != "pbn" or "pbn" in old["all_categories"]:
                continue
            gap = _citation_gap(item, donor, packet)
            if gap is not None:
                entries.append(gap)
    except Exception:
        entries = []
    return entries[:MAX_FEEDBACK_ENTRIES] or [{"code": FEEDBACK_CODES[1]}]


def _bad_row_refs(refs: list[Any], donor_id: str, own: Mapping[str, Any],
                  owners: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Unknown and foreign row ids among the first refs; a malformed ref is not a row diagnostic."""
    unknown, foreign = [], []
    for index, ref in enumerate(refs[:MAX_ROW_FEEDBACK_REFS]):
        row_id = ref.get("row_id") if type(ref) is dict else None
        if type(row_id) is not str or row_id in own:
            continue
        owner = owners.get(row_id)
        if owner is not None and owner != donor_id:
            foreign.append({"ref_index": index, "row_id": row_id, "owner_donor_id": owner})
        else:
            unknown.append({"ref_index": index, "row_id": row_id if _ROW_ID.fullmatch(row_id) else None})
    return unknown, foreign


def row_feedback(response: Any, packet: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Source-free per-donor row-ID diagnostics; never raises; [] if none.

Each entry names a donor whose evidence_refs cite a row id that is not one of
that donor's own packet rows: an id absent from the packet, or a row of another
donor. It lists the donor's own row ids in packet order and nothing else from
the packet: no text, quotes, URLs or field values. It never names a nearest or
suggested id and never substitutes one; acceptance stays with validate.
"""
    try:
        donors = {donor["donor_id"]: donor for donor in packet["donors"]}
        owners: dict[str, str] = {}
        for donor in packet["donors"]:
            for row in donor["rows"]:
                owners.setdefault(row["row_id"], donor["donor_id"])
        results = response.get("results") if type(response) is dict else None
        entries, seen = [], set()
        for item in results if type(results) is list else []:
            donor_id = item.get("donor_id") if type(item) is dict else None
            if type(donor_id) is not str or donor_id not in donors or donor_id in seen:
                continue
            seen.add(donor_id)
            refs = item.get("evidence_refs")
            own = {row["row_id"]: row for row in donors[donor_id]["rows"]}
            unknown, foreign = _bad_row_refs(refs, donor_id, own, owners) if type(refs) is list else ([], [])
            if unknown or foreign:
                entries.append({"code": ROW_FEEDBACK_CODE, "donor_id": donor_id, "unknown_refs": unknown,
                                "foreign_refs": foreign, "valid_row_ids": list(own)})
    except Exception:
        return []
    return entries


def _bad_quotes(refs: Any, rows: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Describe only well-formed, donor-local snippet quotes with an actual mismatch."""
    entries = []
    for index, ref in enumerate(refs[:MAX_ROW_FEEDBACK_REFS] if type(refs) is list else []):
        try:
            require(type(ref) is dict and set(ref) == {"row_id", "field", "quote"})
            require(type(ref["row_id"]) is str and ref["row_id"] in rows)
            require(type(ref["field"]) is str and ref["field"] in SNIPPET_FIELDS)
            quote = ref["quote"]
            require(type(quote) is str and 0 < len(quote) <= 200)
            supplied = _supplied(rows[ref["row_id"]], ref["field"])
            require(type(supplied) is str and bool(supplied))
            if not _quote_contains(quote, supplied, ref["field"]):
                entries.append({"row_id": ref["row_id"], "ref_index": index, "field": ref["field"]})
        except Exception:
            continue
    return entries


def quote_feedback(response: Any, packet: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Finite snippet mismatch locations only: no source, quote, nearest text or proposed repair."""
    try:
        donors = {donor["donor_id"]: donor for donor in packet["donors"]}
        results = response.get("results") if type(response) is dict else None
        entries, seen = [], set()
        for item in results if type(results) is list else []:
            donor_id = item.get("donor_id") if type(item) is dict else None
            if type(donor_id) is not str or donor_id not in donors or donor_id in seen:
                continue
            seen.add(donor_id)
            rows = {row["row_id"]: row for row in donors[donor_id]["rows"]}
            entries.extend({"code": QUOTE_FEEDBACK_CODE, "donor_id": donor_id, **location}
                           for location in _bad_quotes(item.get("evidence_refs"), rows))
            if len(entries) >= MAX_FEEDBACK_ENTRIES:
                break
        return entries[:MAX_FEEDBACK_ENTRIES]
    except Exception:
        return []
