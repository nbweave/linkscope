"""Versioned offline PBN observations bound to a complete input and exact rows.

This module does no I/O. A reviewed producer supplies retained measurements;
binding verifies identity, types, completeness and freshness, not the truth of
the producer's observations. Scores and taxonomy remain in classify_rules.
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit


CONTRACT = {"id": "pbn-evidence", "version": 1}
FEATURE_ORDER = (
    "traffic_domain", "positions", "ip_identity", "whois_identity",
    "analytics_identity", "cms_identity", "thin_templated_content",
    "no_social_no_brand_search", "cross_linking",
)
MAX_EVIDENCE_AGE = timedelta(days=7)
MAX_PACKET_BYTES = 8 * 1024 * 1024
MAX_OBSERVATIONS = 10_000
_SHA = re.compile(r"^[0-9a-f]{64}$")
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$")
_SUBJECT = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_STATES = frozenset({"observed", "missing", "null", "empty", "unavailable", "conflict", "partial"})
_METHODS = {
    "traffic_domain": "domain_traffic_metric", "positions": "page_organic_positions",
    "ip_identity": "address_scope_review", "whois_identity": "registrant_review",
    "analytics_identity": "tracking_account_review", "cms_identity": "cms_configuration_compare",
    "thin_templated_content": "content_compare",
    "no_social_no_brand_search": "social_and_brand_review", "cross_linking": "outlink_graph_review",
}
_SOURCE_KINDS = frozenset({"retained_vendor", "retained_dns", "retained_rdap", "retained_dom", "reviewed_offline"})
_IDENTITIES = {
    "ip_identity": ("dedicated", "shared_ip_cclass_cluster"),
    "whois_identity": ("registrant", "whois_registrant_cluster"),
    "analytics_identity": ("owner_account", "shared_analytics_adsense_id"),
    "cms_identity": ("specific_configuration", "same_cms_theme_plugins"),
}
_SCOPES = frozenset({"dedicated", "registrant", "owner_account", "specific_configuration",
                     "shared_service", "privacy_proxy", "generic", "unknown"})
_BASE_FIELDS = (
    "url_from", "root_name_source", "is_content", "link_type", "is_dofollow",
    "page_type_source", "page_category_source", "powered_by", "is_spam", "domain_rating_source",
)


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError("pbn_evidence:" + reason)


def _encoded(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, OverflowError):
        raise ValueError("pbn_evidence:non_json_input") from None


def _digest(value: Any) -> str:
    return hashlib.sha256(_encoded(value)).hexdigest()


PROFILE = {"id": "offline-pbn-v1", "feature_order": list(FEATURE_ORDER)}
PROFILE["sha256"] = _digest(PROFILE)


def _time(value: Any) -> datetime:
    _require(type(value) is str and bool(_DATETIME.fullmatch(value)), "invalid_time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("pbn_evidence:invalid_time") from None
    _require(parsed.tzinfo is not None and parsed.utcoffset() is not None, "naive_time")
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("pbn_evidence:invalid_time") from None


def _subjects(source: Any, subject_domain: str | None) -> dict[str, list[Mapping[str, Any]]]:
    if isinstance(source, Sequence) and not isinstance(source, (str, bytes, Mapping)):
        pairs = [(subject_domain, source)]
    elif isinstance(source, Mapping) and ("client" in source or "competitors" in source):
        profiles = [source.get("client"), *(source.get("competitors") or [])]
        pairs = [(p.get("domain"), p.get("donors", [])) for p in profiles if isinstance(p, Mapping)]
    elif isinstance(source, Mapping):
        pairs = [(source.get("domain") or source.get("subject_domain") or subject_domain, source.get("donors"))]
    else:
        raise ValueError("pbn_evidence:invalid_source")
    result = {}
    for subject, rows in pairs:
        _require(type(subject) is str and bool(_SUBJECT.fullmatch(subject)), "invalid_subject")
        _require(subject not in result, "duplicate_subject")
        _require(isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)), "invalid_rows")
        _require(all(isinstance(row, Mapping) for row in rows), "invalid_row")
        result[subject] = list(rows)
    _require(0 < len(result) <= 7, "subject_bound")
    return result


def _source_sha(source: Any, subject_domain: str | None) -> str:
    return _digest({"source": source, "subject_domain": subject_domain})


def _live(row: Mapping[str, Any]) -> bool:
    return row.get("is_lost") is not True and row.get("is_redirect_lost") is not True


def _number(value: Any, *, integer: bool = False) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value >= 0 and (not integer or value == int(value))
    except OverflowError:
        return False


def _observation(record: Any) -> None:
    _require(isinstance(record, Mapping), "invalid_observation")
    _require(set(record) == {"subject_domain", "row_index", "row_sha256", "feature", "state", "value", "provenance"},
             "observation_fields")
    _require(type(record["subject_domain"]) is str, "invalid_subject")
    _require(_number(record["row_index"], integer=True), "invalid_row_index")
    _require(type(record["row_sha256"]) is str and bool(_SHA.fullmatch(record["row_sha256"])), "invalid_row_digest")
    feature, state, value = record["feature"], record["state"], record["value"]
    _require(type(feature) is str and feature in FEATURE_ORDER, "unknown_feature")
    _require(type(state) is str and state in _STATES, "unknown_state")
    proof = record["provenance"]
    if proof is not None:
        _require(isinstance(proof, Mapping) and set(proof) == {
            "kind", "method", "artifact_sha256", "capture_id", "observed_at", "valid_until", "complete"}, "provenance_fields")
        _require(type(proof["kind"]) is str and proof["kind"] in _SOURCE_KINDS, "source_kind")
        _require(proof["method"] == _METHODS[feature], "source_method")
        _require(type(proof["artifact_sha256"]) is str and bool(_SHA.fullmatch(proof["artifact_sha256"])), "artifact_digest")
        _require(type(proof["capture_id"]) is str and bool(_LABEL.fullmatch(proof["capture_id"])), "capture_id")
        observed, expiry = _time(proof["observed_at"]), _time(proof["valid_until"])
        _require(observed < expiry and expiry - observed <= MAX_EVIDENCE_AGE, "expiry_bound")
        _require(type(proof["complete"]) is bool, "completeness")
    if state != "observed":
        _require(value is None, "unavailable_value")
        return
    _require(proof is not None, "missing_provenance")
    if feature in ("traffic_domain", "positions"):
        _require(_number(value, integer=feature == "positions"), "invalid_number")
    elif feature in _IDENTITIES:
        _require(isinstance(value, Mapping) and set(value) == {"sha256", "scope"}, "identity_fields")
        _require(type(value["sha256"]) is str and bool(_SHA.fullmatch(value["sha256"])), "identity_digest")
        _require(type(value["scope"]) is str and value["scope"] in _SCOPES, "identity_scope")
    else:
        _require(type(value) is bool, "invalid_boolean")


def build_pbn_evidence(source: Any, *, run_id: str, captured_at: str,
                       observations: Sequence[Mapping[str, Any]] = (),
                       subject_domain: str | None = None) -> dict[str, Any]:
    """Bind reviewed offline observations to their exact source row.

    Observation input keys are subject_domain, row_index, feature, state,
    value and provenance. The builder derives row_sha256; no PBN label or
    precomputed cluster flag is admitted. Saving/loading is the caller's job.
    """
    subjects = _subjects(source, subject_domain)
    _require(type(run_id) is str and bool(_LABEL.fullmatch(run_id)), "run_id")
    if isinstance(source, Mapping) and source.get("run_id") is not None:
        _require(source["run_id"] == run_id, "source_run_mismatch")
    _time(captured_at)
    _require(isinstance(observations, Sequence) and not isinstance(observations, (str, bytes))
             and len(observations) <= MAX_OBSERVATIONS, "observation_bound")
    records = []
    for incoming in observations:
        _require(isinstance(incoming, Mapping) and "row_sha256" not in incoming, "builder_observation_fields")
        subject, index = incoming.get("subject_domain"), incoming.get("row_index")
        _require(type(subject) is str and subject in subjects, "wrong_subject")
        _require(_number(index, integer=True) and index < len(subjects[subject]), "wrong_row")
        record = deepcopy(dict(incoming))
        record["row_sha256"] = _digest(subjects[subject][int(index)])
        _observation(record)
        records.append(record)
    packet = {"contract": dict(CONTRACT), "profile": deepcopy(PROFILE), "run_id": run_id,
              "source_sha256": _source_sha(source, subject_domain), "captured_at": captured_at,
              "history": "live", "cost": {"additional_calls": 0, "additional_units": 0}, "observations": records}
    _require(len(_encoded(packet)) <= MAX_PACKET_BYTES, "packet_bound")
    return packet


def retained_vendor_observations(source: Any, retained_rows: Sequence[Mapping[str, Any]], *,
                                 subject_domain: str, capture_id: str, observed_at: str,
                                 valid_until: str, complete: bool) -> list[dict[str, Any]]:
    """Import present domain traffic/page positions from an already saved response.

    All ten projected values must match exactly one source row. Ambiguity or
    disagreeing metadata refuses; no donor-only join, page-traffic alias, IP
    ownership inference, paid request, receipt rewrite or raw mutation occurs.
    """
    subjects = _subjects(source, subject_domain)
    _require(subject_domain in subjects, "wrong_subject")
    _require(isinstance(retained_rows, Sequence) and len(retained_rows) <= 100, "retained_row_bound")
    _require(type(complete) is bool, "completeness")
    artifact = _digest({"subject_domain": subject_domain, "rows": retained_rows})
    projected: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(subjects[subject_domain]):
        projected[_digest({k: row[k] for k in _BASE_FIELDS if k in row and row[k] is not None})].append(index)
    output, used_indices = [], set()
    for row in retained_rows:
        _require(isinstance(row, Mapping), "retained_row")
        _require(_live(row), "retained_row_not_live")
        if row.get("url_to"):
            try:
                host = (urlsplit(row["url_to"]).hostname or "").lower().rstrip(".")
            except (TypeError, ValueError):
                raise ValueError("pbn_evidence:retained_target") from None
            expected = subject_domain.lower().rstrip(".")
            _require(host == expected or host.endswith("." + expected), "retained_target")
        match = projected.get(_digest({k: row[k] for k in _BASE_FIELDS if k in row and row[k] is not None}), [])
        _require(len(match) == 1, "retained_row_ambiguous_or_unmatched")
        _require(match[0] not in used_indices, "retained_row_ambiguous_or_unmatched")
        used_indices.add(match[0])
        for feature in ("traffic_domain", "positions"):
            state = "missing" if feature not in row else "null" if row[feature] is None else "observed"
            proof = {"kind": "retained_vendor", "method": _METHODS[feature], "artifact_sha256": artifact,
                     "capture_id": capture_id, "observed_at": observed_at, "valid_until": valid_until, "complete": complete}
            output.append({"subject_domain": subject_domain, "row_index": match[0], "feature": feature,
                           "state": state, "value": row.get(feature), "provenance": proof})
    return output


def _summary_records(records: Sequence[Mapping[str, Any]], *, now: datetime,
                     captured: datetime) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], set[str], bool]:
    """Qualify observations in their original order before resolving disagreement."""
    accepted, eligible, reasons, explicit_conflict = [], [], set(), False
    for record in records:
        state, proof = record["state"], record["provenance"]
        if state == "conflict":
            explicit_conflict = True
        if state != "observed":
            reasons.add(state)
        elif not proof["complete"]:
            reasons.add("partial")
            if _time(proof["observed_at"]) <= captured and _time(proof["observed_at"]) <= now < _time(proof["valid_until"]):
                eligible.append(record)
        elif _time(proof["observed_at"]) > captured or _time(proof["observed_at"]) > now:
            reasons.add("future_observation")
        elif now >= _time(proof["valid_until"]):
            reasons.add("stale")
        else:
            eligible.append(record)
            if record["feature"] in _IDENTITIES and record["value"]["scope"] != _IDENTITIES[record["feature"]][0]:
                reasons.add("shared_or_unqualified_identity")
            else:
                accepted.append(record)
    return accepted, eligible, reasons, explicit_conflict


def _summary(records: Sequence[Mapping[str, Any]], *, now: datetime, captured: datetime) -> dict[str, Any]:
    accepted, eligible, reasons, explicit_conflict = _summary_records(records, now=now, captured=captured)
    variants = {}
    for record in eligible:
        identity = record["value"]
        if record["feature"] in _IDENTITIES:
            identity = [identity, record["provenance"]["kind"], record["provenance"]["capture_id"]]
        variant = ("number", identity) if record["feature"] in {"traffic_domain", "positions"} else _digest(identity)
        variants[variant] = record
    if explicit_conflict or len(variants) > 1:
        state, reason, value = "conflict", "disagreeing_observations", None
    elif accepted:
        state, reason, value = "observed", "attributable_observation", deepcopy(accepted[0]["value"])
    elif not records:
        state, reason, value = "missing", "not_collected", None
    else:
        state = next((s for s in ("partial", "null", "empty", "unavailable", "missing") if s in reasons), "unavailable")
        reason, value = ",".join(sorted(reasons)), None
    return {"state": state, "reason": reason, "value": value,
            "row_sha256": sorted({r["row_sha256"] for r in records}),
            "artifact_sha256": sorted({r["provenance"]["artifact_sha256"] for r in records if r["provenance"]}),
            "contributing_row_sha256": sorted({r["row_sha256"] for r in accepted}) if state == "observed" else [],
            "observations": deepcopy(list(records)), "ignored_reasons": sorted(reasons), "_records": accepted}


def _source_times(source: Any, subjects: Mapping[str, Any], captured: datetime) -> dict[str, datetime]:
    """An existing input timestamp cannot be refreshed by a new packet wrapper."""
    top = [_time(source[name]) for name in ("produced_at", "captured_at", "collected_at")
           if isinstance(source, Mapping) and source.get(name) is not None]
    profiles = {}
    if isinstance(source, Mapping) and ("client" in source or "competitors" in source):
        for profile in [source.get("client"), *(source.get("competitors") or [])]:
            if isinstance(profile, Mapping):
                profiles[profile.get("domain")] = profile
    result = {}
    for subject in subjects:
        profile = profiles.get(subject, {})
        timestamps = top + [_time(profile[name]) for name in ("produced_at", "captured_at", "collected_at")
                            if profile.get(name) is not None]
        result[subject] = min(timestamps) if timestamps else captured
    return result


@dataclass(frozen=True)
class PbnEvidenceBinding:
    """Bound result facade returning copies of the validated source-scoped result."""

    _features: Mapping[tuple[str, str], Mapping[str, Any]]
    _diagnostics: Mapping[tuple[str, str], Mapping[str, Any]]
    _row_keys: Mapping[tuple[str, str], tuple[str, ...]]

    def donor_features(self, subject_domain: str, donor_domain: str,
                       live_group: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        key = (subject_domain, donor_domain)
        _require(key in self._row_keys, "unknown_donor")
        _require(tuple(sorted(_digest(row) for row in live_group if _live(row))) == self._row_keys[key], "group_mismatch")
        return deepcopy(dict(self._features[key]))

    def donor_diagnostics(self, subject_domain: str, donor_domain: str) -> dict[str, Any]:
        key = (subject_domain, donor_domain)
        _require(key in self._diagnostics, "unknown_donor")
        return deepcopy(dict(self._diagnostics[key]))

    def audit(self) -> list[dict[str, Any]]:
        return [{"subject_domain": subject, "donor_domain": donor,
                 **self.donor_diagnostics(subject, donor)} for subject, donor in sorted(self._diagnostics)]


def _bound_summaries(grouped: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
                     by_feature: Mapping[tuple[str, str], Mapping[str, Sequence[Mapping[str, Any]]]],
                     source_times: Mapping[str, datetime], sidecar: Mapping[str, Any], *,
                     at: datetime, captured: datetime) -> tuple[dict, dict]:
    """Summarize each live donor before collecting qualified subject/capture peers."""
    summaries = {}
    clusters: dict[tuple[Any, ...], set[str]] = defaultdict(set)
    for key, rows in grouped.items():
        fields = {name: _summary(by_feature[key][name], now=at, captured=captured) for name in FEATURE_ORDER}
        source_time = source_times[key[0]]
        source_reason = ("future_source" if source_time > at else
                         "capture_precedes_source" if source_time > captured else
                         "stale_source" if at - source_time >= MAX_EVIDENCE_AGE else None)
        rating_rows = [r for r in rows if _number(r.get("domain_rating_source")) and r["domain_rating_source"] <= 100]
        ratings = {float(r["domain_rating_source"]) for r in rating_rows}
        rating_digests = sorted({_digest(r) for r in rating_rows})
        fields["domain_rating_source"] = {
            "state": "observed" if len(ratings) == 1 else "conflict" if ratings else "missing",
            "reason": "bound_raw_metadata" if len(ratings) == 1 else "disagreeing_raw_metadata" if ratings else "not_returned",
            "value": next(iter(ratings)) if len(ratings) == 1 else None,
            "row_sha256": rating_digests,
            "artifact_sha256": [sidecar["source_sha256"]], "ignored_reasons": [], "observations": [],
            "contributing_row_sha256": rating_digests if len(ratings) == 1 else [],
            "_records": [],
        }
        if source_reason:
            for item in fields.values():
                item.update(state="unavailable", reason=source_reason, value=None,
                            contributing_row_sha256=[], _records=[])
                item["ignored_reasons"] = sorted({*item["ignored_reasons"], source_reason})
        summaries[key] = fields
        for name in _IDENTITIES:
            item = fields[name]
            if item["state"] == "observed":
                proof = item["_records"][0]["provenance"]
                cluster_key = (key[0], name, item["value"]["sha256"], proof["kind"], proof["capture_id"])
                clusters[cluster_key].add(key[1])
    return summaries, clusters


def _donor_terms(fields: Mapping[str, Mapping[str, Any]], key: tuple[str, str],
                  clusters: Mapping[tuple[Any, ...], set[str]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Derive terms after all peers are known, preserving row-pair withholding."""
    current = {name: item["value"] for name, item in fields.items()
               if name not in _IDENTITIES and item["state"] == "observed"}
    terms = {}
    for name, (_, term) in _IDENTITIES.items():
        item = fields[name]
        term_info = {"state": item["state"], "reason": item["reason"]}
        if item["state"] == "observed":
            proof = item["_records"][0]["provenance"]
            members = clusters[(key[0], name, item["value"]["sha256"], proof["kind"], proof["capture_id"])]
            current[term] = len(members) >= 2
            term_info.update(signal=current[term], matched_donors=len(members),
                             reason="shared_qualified_identity" if current[term] else "no_peer_in_subject_capture")
        terms[term] = term_info
    needed = [fields[name] for name in ("domain_rating_source", "traffic_domain")]
    term_state = next((s for s in ("conflict", "partial", "unavailable", "null", "empty", "missing")
                       if any(item["state"] == s for item in needed)), "observed")
    paired = set(fields["domain_rating_source"]["contributing_row_sha256"]) & set(fields["traffic_domain"]["contributing_row_sha256"])
    paired_positions_withheld = (fields["positions"]["state"] in {"conflict", "partial"}
                                 and bool(paired.intersection(fields["positions"]["row_sha256"])))
    if term_state == "observed" and not paired:
        term_state = "unavailable"
        current.pop("domain_rating_source", None)
    elif term_state == "observed" and paired_positions_withheld:
        term_state = fields["positions"]["state"]
        current.pop("domain_rating_source", None)
    if "positions" in current and not paired.intersection(fields["positions"]["contributing_row_sha256"]):
        current.pop("positions", None)
    terms["high_DR_zero_traffic"] = {"state": term_state,
        "reason": "bound_dr_and_domain_traffic" if term_state == "observed" else
                  "paired_positions_withheld" if paired_positions_withheld else
                  "no_row_bound_dr_traffic_pair" if all(i["state"] == "observed" for i in needed) else "dr_or_domain_traffic_unavailable"}
    for name in ("thin_templated_content", "no_social_no_brand_search", "cross_linking"):
        item = fields[name]
        terms[name] = {"state": item["state"], "reason": item["reason"]}
        if item["state"] == "observed":
            terms[name]["signal"] = item["value"]
    return current, terms


def bind_pbn_evidence(source: Any, sidecar: Mapping[str, Any], *, run_id: str, now: str,
                      resolve_donor: Callable[[Mapping[str, Any]], str],
                      subject_domain: str | None = None) -> PbnEvidenceBinding:
    """Validate a packet, then aggregate only live rows within each subject.

    The resolver is the caller's established donor identity policy. Malformed,
    wrong-source/run/row packets fail closed. Expired, partial, conflicting or
    nondiscriminating observations remain inspectable but cannot add a signal.
    """
    _require(isinstance(sidecar, Mapping) and set(sidecar) == {
        "contract", "profile", "run_id", "source_sha256", "captured_at", "history", "cost", "observations"}, "packet_fields")
    contract = sidecar["contract"]
    _require(isinstance(contract, Mapping) and set(contract) == set(CONTRACT)
             and contract["id"] == CONTRACT["id"]
             and _number(contract["version"], integer=True) and contract["version"] == CONTRACT["version"]
             and _encoded(sidecar["profile"]) == _encoded(PROFILE), "contract_identity")
    _require(type(run_id) is str and bool(_LABEL.fullmatch(run_id)) and sidecar["run_id"] == run_id, "run_mismatch")
    cost = sidecar["cost"]
    _require(sidecar["history"] == "live" and isinstance(cost, Mapping)
             and set(cost) == {"additional_calls", "additional_units"}
             and all(_number(cost[name], integer=True) and cost[name] == 0 for name in cost), "collection_contract")
    _require(sidecar["source_sha256"] == _source_sha(source, subject_domain), "source_mismatch")
    if isinstance(source, Mapping) and source.get("run_id") is not None:
        _require(source["run_id"] == run_id, "source_run_mismatch")
    at, captured = _time(now), _time(sidecar["captured_at"])
    _require(captured <= at, "future_capture")
    _require(len(_encoded(sidecar)) <= MAX_PACKET_BYTES, "packet_bound")
    records = sidecar["observations"]
    _require(type(records) is list and len(records) <= MAX_OBSERVATIONS, "observation_bound")
    subjects = _subjects(source, subject_domain)
    source_times = _source_times(source, subjects, captured)
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    row_group = {}
    for subject, rows in subjects.items():
        donor_names = set()
        for index, row in enumerate(rows):
            donor = resolve_donor(row)
            _require(type(donor) is str and bool(donor), "invalid_donor")
            donor_names.add(donor)
            row_group[(subject, index)] = (subject, donor)
            if _live(row):
                grouped[(subject, donor)].append(row)
        _require(len(donor_names) <= 100, "donor_bound")
    by_feature: dict[tuple[str, str], dict[str, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    ignored: dict[tuple[str, str], int] = defaultdict(int)
    for record in records:
        _observation(record)
        subject, index = record["subject_domain"], record["row_index"]
        _require(subject in subjects and index < len(subjects[subject]), "wrong_row")
        row = subjects[subject][int(index)]
        _require(record["row_sha256"] == _digest(row), "row_mismatch")
        key = row_group[(subject, int(index))]
        if not _live(row):
            ignored[key] += 1
            continue
        by_feature[key][record["feature"]].append(record)
    summaries, clusters = _bound_summaries(grouped, by_feature, source_times, sidecar, at=at, captured=captured)
    features, diagnostics, row_keys = {}, {}, {}
    for key, rows in grouped.items():
        fields = summaries[key]
        current, terms = _donor_terms(fields, key, clusters)
        features[key] = current
        diagnostics[key] = {"contract": dict(CONTRACT), "source_sha256": sidecar["source_sha256"],
            "source_observed_at": source_times[key[0]].isoformat(),
            "features": {name: {k: v for k, v in item.items() if k != "_records"} for name, item in fields.items()},
            "terms": terms, "ignored_nonlive_observations": ignored[key], "negative_scope": "observed_term_only"}
        row_keys[key] = tuple(sorted(_digest(row) for row in rows))
    return PbnEvidenceBinding(features, diagnostics, row_keys)
