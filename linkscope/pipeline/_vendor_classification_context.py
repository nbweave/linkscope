"""Pure validation and grouping of retained collection-time vendor records."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import hashlib
import json
from typing import Any, Callable, Mapping


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Vendor classification input is invalid.")


def digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def subjects(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = [raw.get("client"), *(raw.get("competitors") or [])]
    require(1 <= len(items) <= 7 and all(isinstance(item, Mapping) for item in items))
    names = [item.get("domain") for item in items]
    require(all(type(name) is str and bool(name) for name in names))
    require(len(set(names)) == len(names))
    return items


def _side(value: Any, name: str) -> str | None:
    require(type(value) is dict and set(value) == {"field", "status", "text", "chars", "truncated"})
    require(value["field"] == "snippet_" + name)
    require(value["status"] in {"present", "missing", "null", "empty"})
    require(type(value["chars"]) is int and type(value["truncated"]) is bool)
    text = value["text"]
    if value["status"] == "present":
        require(type(text) is str and bool(text.strip()) and text == text.lstrip())
        require(value["truncated"] or text == text.strip())
        require(0 < len(text) <= 500 and value["chars"] == len(text))
        require(not value["truncated"] or len(text) == 500)
        return text
    require(text is None and value["chars"] == 0 and value["truncated"] is False)
    return None


def _target(value: Any) -> str | None:
    require(type(value) is dict and set(value) == {"field", "status", "value"})
    require(value["field"] == "url_to" and value["status"] in {"present", "missing", "null", "empty"})
    target = value["value"]
    if value["status"] == "present":
        require(type(target) is str and bool(target.strip()) and target == target.strip())
        require(len(target) <= 2048)
        return target
    require(target is None)
    return None


def _row(row: Any, receipt: Mapping[str, Any], fields: tuple[str, ...],
         validate_row: Callable[..., Any]) -> Mapping[str, Any]:
    require(type(row) is dict and set(row) == {"fields", "context"})
    require(type(row["fields"]) is dict and set(row["fields"]) == set(fields))
    context = row["context"]
    require(type(context) is dict and set(context) == {
        "kind", "evidence_class", "not_verified", "subject", "url_from", "url_to",
        "record_identity", "root_name_source", "source", "sides",
    })
    require(context["kind"] == "vendor_link_context_diagnostic")
    require(context["evidence_class"] == "vendor_record_context")
    require(context["not_verified"] == ["current_href", "dom_placement"])
    require(context["subject"] == receipt["subject"])
    require(context["url_from"] == row["fields"]["url_from"])
    require(context["root_name_source"] == row["fields"]["root_name_source"])
    require(context["source"] == {key: receipt[key] for key in
                                  ("endpoint", "collected_at", "request_fingerprint")})
    target = _target(context["url_to"])
    require(context["record_identity"] == {
        "scope": "vendor_record", "url_from": context["url_from"], "url_to": target,
    })
    require(type(context["sides"]) is dict and set(context["sides"]) == {"left", "right"})
    supplied = dict(row["fields"], url_to=target)
    for name in ("left", "right"):
        supplied["snippet_" + name] = _side(context["sides"][name], name)
    validate_row(supplied, receipt["subject"])
    return row


def _receipt(value: Any, *, subject: str, run_id: str, profile_id: str,
             profile_sha256: str) -> Mapping[str, Any]:
    require(type(value) is dict and set(value) == {
        "contract", "profile_id", "profile_sha256", "subject", "run_id", "endpoint",
        "request_fingerprint", "collected_at", "outcome", "received_rows", "rows",
    })
    require(value["contract"] == {"id": "vendor-classification-response", "version": 1})
    require(type(value["contract"].get("version")) is int)
    require(value["profile_id"] == profile_id and value["profile_sha256"] == profile_sha256)
    require(value["subject"] == subject and value["run_id"] == run_id)
    require(type(value["endpoint"]) is str and value["endpoint"].endswith("/all-backlinks"))
    fingerprint = value["request_fingerprint"]
    require(type(fingerprint) is str and len(fingerprint) == 64
            and all(char in "0123456789abcdef" for char in fingerprint))
    require(type(value["collected_at"]) is str and bool(value["collected_at"]))
    require(type(value["rows"]) is list and type(value["received_rows"]) is int)
    require(0 <= value["received_rows"] <= 100 and len(value["rows"]) == value["received_rows"])
    require(value["outcome"] in {"rows", "limit_reached", "zero_rows"})
    require((value["outcome"] == "zero_rows") == (not value["rows"]))
    return value


def validated_receipts(raw: Mapping[str, Any], receipts: Any, *, run_id: str,
                       profile_id: str, profile_sha256: str, fields: tuple[str, ...],
                       validate_row: Callable[..., Any], project: Callable[..., Any],
                       resolve: Callable[..., str]) -> list[Mapping[str, Any]]:
    profiles = subjects(raw)
    require(type(receipts) is list and len(receipts) == len(profiles))
    by_subject = {item.get("subject"): item for item in receipts if type(item) is dict}
    require(len(by_subject) == len(receipts) and set(by_subject) == {item["domain"] for item in profiles})
    ordered = []
    for profile in profiles:
        receipt = _receipt(by_subject[profile["domain"]], subject=profile["domain"],
                           run_id=run_id, profile_id=profile_id, profile_sha256=profile_sha256)
        projected = defaultdict(list)
        ordered_rows = []
        for item in receipt["rows"]:
            row = _row(item, receipt, fields, validate_row)
            mapped = project(row["fields"], profile["domain"])
            require(mapped is not None and bool(resolve(mapped)))
            projected[resolve(mapped)].append(mapped)
            ordered_rows.append(mapped)
        actual = []
        for row in profile.get("donors") or []:
            validate_row(row, profile["domain"])
            mapped = project(row, profile["domain"])
            if row.get("is_lost") is True or row.get("is_redirect_lost") is True:
                require(mapped is None)
                continue
            require(mapped is not None and bool(resolve(mapped)))
            actual.append(mapped)
        keys = [resolve(row) for row in actual]
        require(set(projected) == set(keys))
        if len(set(keys)) == len(keys):
            # The published legacy shape retains one representative per donor;
            # its receipt may contain additional physical source rows.
            require(all(digest(row) in {digest(item) for item in projected[key]}
                        for key, row in zip(keys, actual)))
        else:
            # A retained multirow raw sample binds source order and multiplicity.
            require(digest(actual) == digest(ordered_rows))
        ordered.append(receipt)
    return ordered


def context_record(raw_bytes: bytes, raw: Mapping[str, Any], receipts: Any, *, run_id: str,
                   manifest_fingerprint: str, profile_id: str, profile_sha256: str,
                   fields: tuple[str, ...], validate_row: Callable[..., Any],
                   project: Callable[..., Any], resolve: Callable[..., str]) -> dict[str, Any]:
    require(raw.get("run_id") == run_id)
    checked = validated_receipts(raw, receipts, run_id=run_id, profile_id=profile_id,
                                 profile_sha256=profile_sha256, fields=fields,
                                 validate_row=validate_row, project=project, resolve=resolve)
    return {
        "contract": {"id": "vendor-context", "version": 1},
        "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(), "collection_run_id": run_id,
        "manifest_fingerprint": manifest_fingerprint, "profile_id": profile_id,
        "profile_sha256": profile_sha256, "subjects": [item["domain"] for item in subjects(raw)],
        "receipts": deepcopy(checked),
    }


def packet(raw: Mapping[str, Any], context: Mapping[str, Any], *, taxonomy: str,
           resolve: Callable[..., str]) -> dict[str, Any]:
    from linkscope.pipeline import _vendor_classification_policy as policy

    return _packet_with_policy(raw, context, taxonomy=taxonomy, resolve=resolve,
                               evidence_policy=policy.descriptor(), context_types=policy._CONTEXT_TYPES)


def _retained_packet(raw, context, *, taxonomy, resolve, evidence_policy):
    """Authenticate one known original policy without rebinding its descriptor or families."""
    from linkscope.pipeline import _vendor_classification_policy as policy

    context_types, _ = policy._retained_policy_parameters(evidence_policy)
    return _packet_with_policy(raw, context, taxonomy=taxonomy, resolve=resolve,
                               evidence_policy=evidence_policy, context_types=context_types)


def _packet_with_policy(raw, context, *, taxonomy, resolve, evidence_policy, context_types):
    from linkscope.pipeline import _vendor_classification_policy as policy

    donors: dict[tuple[str, str], dict[str, Any]] = {}
    subject_rows = []
    for receipt in context["receipts"]:
        subject = receipt["subject"]
        subject_rows.append({"subject_domain": subject, "received_rows": receipt["received_rows"]})
        for index, row in enumerate(receipt["rows"]):
            domain = resolve(row["fields"])
            key = (subject, domain)
            donor = donors.setdefault(key, {
                "donor_id": "d:" + digest(key), "subject_domain": subject,
                "donor_domain": domain, "source_row_ids": [], "rows": [],
            })
            source_identity = receipt.get("source_identity", receipt.get("request_fingerprint"))
            row_id = "r:" + digest((subject, source_identity, index))
            donor["source_row_ids"].append(row_id)
            donor["rows"].append(dict(row_id=row_id, fields=deepcopy(row["fields"]),
                                     context=deepcopy(row["context"]), collected_at=receipt["collected_at"]))
    settings = raw.get("settings") or {}
    country = settings.get("country_code") or (settings.get("geography") or {}).get("country_code")
    require(type(country) is str and bool(country))
    return {
        "contract": {"id": "vendor-classification", "version": 2}, "country": country,
        "taxonomy": taxonomy, "profile_id": context["profile_id"],
        "evidence_policy": deepcopy(evidence_policy),
        "received_rows": sum(row["received_rows"] for row in subject_rows),
        "unique_donors": len(donors),
        "availability": {
            "original_ten": "normalized missing/null values cannot be distinguished",
            "context": ("unavailable: original vendor context was not retained"
                        if context.get("context_availability") == "unavailable"
                        else "missing, null and empty states are retained"), "anchor": "not selected",
        },
        "subjects": subject_rows, "donors": list(donors.values()),
        "network_families": policy._network_families(list(donors.values()), context_types=context_types,
                                                       policy_sha256=evidence_policy["sha256"]),
    }
