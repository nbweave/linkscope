# -*- coding: utf-8 -*-
"""donor-reads.json (contract donor-reads v1), its admitted evidence and the final match.

Contract LIVE-DONOR-READS-20261004 sections 5.5, 6.3 and 8. Pure functions over
a joined DonorReadResult, the published raw.json and the classify documents;
the only effects are ``write_document`` and ``log_accounting``. No page bytes
are kept: bytes values never reach the document.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from linkscope.modules.classify_rules import PAGE_EVIDENCE_CATEGORIES as ADMITTED_CATEGORIES
from linkscope.pipeline.donor_read_hook import canonical_rows

DOCUMENT_NAME = "donor-reads.json"
CONTRACT = "donor-reads"
VERSION = 1
# crowd needs a comment location; the other categories need no named basis.
REQUIRED_BASIS = {"crowd": "location:comment"}
_ROW_ID = re.compile(r"r[0-9]{3,}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ACCOUNTING_FIELDS = ("requests", "bytes", "parsers", "in_flight", "rows", "selected", "attempted")
_MISSING = object()
_MISSING_NODES = object()
VENDOR_CONTEXT_MAX_AGE = timedelta(days=7)  # engineering freshness bound, not a vendor recrawl guarantee


def _recent_vendor_time(value: Any, observed_at: str | None) -> bool:
    """A supplied source time is neither future nor at least seven days old at evaluation."""
    if type(value) is not str or (observed_at is not None and type(observed_at) is not str):
        return False
    try:
        captured = datetime.fromisoformat(value.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc) if observed_at is None else datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        return captured.utcoffset() is not None and now.utcoffset() is not None \
            and timedelta(0) <= now - captured < VENDOR_CONTEXT_MAX_AGE
    except (TypeError, ValueError, OverflowError):
        return False


def _field(obj: Any, name: str, default: Any = _MISSING) -> Any:
    if isinstance(obj, Mapping):
        return obj[name] if default is _MISSING else obj.get(name, default)
    return getattr(obj, name) if default is _MISSING else getattr(obj, name, default)


def _plain(value: Any) -> Any:
    """Plain JSON; bytes (page content) are dropped, never kept."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = {item.name: getattr(value, item.name) for item in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {
            str(key): _plain(item) for key, item in value.items()
            if not isinstance(item, (bytes, bytearray, memoryview))
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    return str(value)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _subjects_of(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    client = raw.get("client") if isinstance(raw.get("client"), Mapping) else {}
    competitors = raw.get("competitors") if isinstance(raw.get("competitors"), list) else []
    return [client, *(item for item in competitors if isinstance(item, Mapping))]


def discarded_reason(result: Any) -> str | None:
    """The reason of a session that discarded itself, or None for a complete result."""
    if result is None:
        return "session_discarded"
    status = str(_field(result, "status", "") or "")
    if not status.startswith("discarded:"):
        return None
    return status.split(":", 1)[1] or "session_discarded"


def final_match(tap: Any, memory_raw: Any, disk_bytes: bytes) -> str | None:
    """Contract 6.3: None when the published raw.json is exactly what the session was offered."""
    if tap.discarded is not None:
        return tap.discarded
    try:
        disk = json.loads(disk_bytes.decode("utf-8"))
        memory = json.loads(json.dumps(memory_raw, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return "raw_unreadable"
    if not isinstance(disk, Mapping) or disk != memory:
        return "raw_mismatch"
    subjects = _subjects_of(disk)
    if tap.duplicate or tap.domains != [item.get("domain") for item in subjects]:
        return "subject_set_mismatch"
    if sorted(tap.arrivals) != list(range(len(subjects))):
        return "missing_arrival"
    for j, subject in enumerate(subjects):
        domain, rows = tap.arrivals[j]
        if domain != subject.get("domain") or rows != canonical_rows(subject.get("donors") or []):
            return "snapshot_mismatch"
    return None


def _node_item(row: Any, node: Any) -> dict[str, Any] | None:
    category = _field(node, "reading", None)
    basis = [str(item) for item in (_field(node, "basis", None) or [])]
    if _field(node, "verdict", None) != "admitted:whole" or _field(node, "scope", None) != "whole" \
            or category not in ADMITTED_CATEGORIES:
        return None
    required = REQUIRED_BASIS.get(category)
    if required is not None and required not in basis:
        return None
    capture = _field(row, "capture_sha256")
    return {
        "category": category, "scope": "whole",
        "evidence": [
            *basis, "page_read:whole_dom", "page_tree:dom", "page_source:live_read", "page_link:dom",
            f"page_row:{_field(row, 'id')}", f"page_node:{_field(node, 'node_id')}",
            f"page_capture:{capture}",
        ],
    }


def _row_items(row: Any) -> list[dict[str, Any]]:
    """Contract 8.1: only a whole-DOM read row; a row whose nodes disagree admits nothing."""
    if _field(row, "outcome", None) != "read_whole" or _field(row, "dom_complete", False) is not True:
        return []
    from linkscope.pagereads.vendor_page_context import VENDOR_BASIS

    if any(VENDOR_BASIS in (_field(node, "basis", None) or []) and _field(node, "conflicts", None)
           for node in _field(row, "nodes", None) or []):
        return []  # retain every disagreeing node in the record, promote none from this row
    items = [item for item in (_node_item(row, node) for node in _field(row, "nodes", None) or []) if item]
    if len({item["category"] for item in items}) > 1:
        return []
    return items


def _raw_donor(raw: Mapping[str, Any], row: Any) -> Mapping[str, Any] | None:
    """The selected original row, never a first root-name match from another page or platform tenant."""
    subjects = _subjects_of(raw)
    j, index = _field(row, "j", None), _field(row, "donor_index", None)
    if type(j) is not int or not 0 <= j < len(subjects) or type(index) is not int or index < 0:
        return None
    subject = subjects[j]
    donors = subject.get("donors") or []
    if subject.get("domain") != _field(row, "subject", None) or index >= len(donors):
        return None
    donor = donors[index]
    if not isinstance(donor, Mapping) or str(donor.get("root_name_source") or "") != _field(row, "donor_domain", None):
        return None
    return donor


def _classify_key(raw: Mapping[str, Any], row: Any) -> tuple[str, str] | None:
    """The key classify builds for this row's donor, or None when the baseline builds none."""
    from linkscope.modules import classify as classify_module

    subject = str(_field(row, "subject", ""))
    donor = _raw_donor(raw, row)
    if donor is None or not classify_module._is_live(donor):
        return None
    resolved = classify_module.resolve_donor_domain(donor)
    return (subject, resolved) if resolved else None


class _Unsound(Exception):
    """The result itself is not the one the session was offered; nothing in it is promoted."""


def _parsed_snapshots(result: Any) -> list[tuple[Any, list[Any]]]:
    """The result's snapshots as (domain, donor rows), after its policy and sample hash are checked (contract 12.5)."""
    from linkscope.pipeline.donor_read_plan import POLICY, policy_sha256, sample_sha256

    if _field(result, "policy_id", None) != POLICY["policy_id"] or _field(result, "policy_sha256", None) != policy_sha256():
        raise _Unsound("policy")
    parsed = []
    for snapshot in _field(result, "snapshots", None) or []:
        domain, texts = snapshot
        parsed.append((domain, [json.loads(text) for text in texts]))
    if _field(result, "sample_sha256", None) != sample_sha256(parsed):
        raise _Unsound("sample")
    return parsed


def _require_native_nodes(rows: list[Any]) -> None:
    """Contract 15.3: nodes present but not a list, or not exactly [] on a not_attempted:*/unavailable:* row, is a
    malformed result (the producer emits nothing else), never one lost extension."""
    for row in rows:
        nodes = _field(row, "nodes", _MISSING_NODES)
        if nodes is _MISSING_NODES:
            continue
        outcome = _field(row, "outcome", None)
        empty_only = isinstance(outcome, str) and outcome.startswith(("not_attempted:", "unavailable:"))
        if not isinstance(nodes, list) or (empty_only and nodes):
            raise _Unsound("nodes")


class _Sample:
    """The selection a result claims, recomputed from its own offered snapshots and POLICY (contracts 11.6, 12.5).
    Construction raises when the result is unsound or malformed."""

    def __init__(self, result: Any, *, vendor_receipts: Sequence[Mapping[str, Any]] = (),
                 run_id: str | None = None, observed_at: str | None = None,
                 source_produced_at: str | None = None) -> None:
        from linkscope.pipeline.donor_read_plan import POLICY, eligible_order, quotas

        self.snapshots = _parsed_snapshots(result)
        self._vendor_receipts, self._run_id = vendor_receipts, run_id
        self._observed_at = observed_at if observed_at is not None else datetime.now(timezone.utc).isoformat()
        self._source_produced_at = source_produced_at
        self._eligible = [eligible_order(domain, j, donors, POLICY)[0] for j, (domain, donors) in enumerate(self.snapshots)]
        rows = list(_field(result, "rows", None) or [])
        quota = quotas([len(candidates) for candidates in self._eligible], POLICY)
        seen = Counter((_field(row, "j", None), _field(row, "rank", None)) for row in rows)
        self.duplicated = {key for key, count in seen.items() if count > 1}
        self._ids = Counter(_field(row, "id", None) for row in rows)  # unhashable ids: malformed, fails closed
        _require_native_nodes(rows)
        self._support = self._dispatched(rows)
        self._caps = self._cap_rows(rows)
        self.limit = self._fixed_point(quota)

    def _dispatched(self, rows: list[Any]) -> list[tuple[int, int, int, str]]:
        """(row position, j, rank, host) of every genuinely dispatched row: a valid, non-duplicate, attempted row
        (a read or an unavailable:* outcome after dispatch). Whether its rank is reachable is decided per limit."""
        found = []
        for position, row in enumerate(rows):
            chosen = self._candidate(row)
            if chosen is not None and (chosen.j, chosen.rank) not in self.duplicated \
                    and self._attempted(row, chosen):
                found.append((position, chosen.j, chosen.rank, chosen.host))
        return found

    def _attempted(self, row: Any, chosen: Any) -> bool:
        outcome = _field(row, "outcome", None)
        if _field(row, "attempted", None) is not True or not isinstance(outcome, str):
            return False
        if not self._native_id(row):
            return False
        if outcome.startswith("read_"):
            return isinstance(_field(row, "nodes", None), list) and self._wellformed(row, chosen)
        return outcome.startswith("unavailable:") and _field(row, "nodes", None) == [] \
            and isinstance(_field(row, "nodes", None), list)

    def _native_id(self, row: Any) -> bool:
        """Contract 15.1: the producer's id form (rNNN, a str) and not reused by any other row of the result."""
        row_id = _field(row, "id", None)
        return isinstance(row_id, str) and bool(_ROW_ID.fullmatch(row_id)) and self._ids[row_id] == 1

    def _native_cap(self, row: Any) -> bool:
        """A not_attempted row in the producer's native shape: a native id, attempted exactly False, nodes exactly []."""
        nodes = _field(row, "nodes", None)
        return self._native_id(row) and _field(row, "attempted", None) is False and isinstance(nodes, list) \
            and not nodes

    def _cap_rows(self, rows: list[Any]) -> list[dict[int, tuple[int, Any]]]:
        """Per subject: rank -> (row position, candidate) of its single-claim not_attempted:host_cap rows."""
        caps: list[dict[int, tuple[int, Any]]] = [{} for _ in self.snapshots]
        for position, row in enumerate(rows):
            chosen = self._candidate(row)
            if chosen is not None and (chosen.j, chosen.rank) not in self.duplicated \
                    and _field(row, "outcome", None) == "not_attempted:host_cap" and self._native_cap(row):
                caps[chosen.j][chosen.rank] = (position, chosen)
        return caps

    def _fixed_point(self, quota: list[int]) -> list[int]:
        """Contract 14.1: the reachable limits, the least fixed point rooted in the quotas. Each pass extends a
        subject's limit by its host_cap rows that are supported under the previous limits; limits only grow, so the
        iteration ends, and mutual support cannot bootstrap anything."""
        limits = list(quota)
        for _ in range(sum(len(candidates) for candidates in self._eligible) + 1):
            grown = [self._extended(j, quota[j], limits) for j in range(len(self.snapshots))]
            if grown == limits:
                break
            limits = grown
        return limits

    def _extended(self, j: int, quota: int, limits: list[int]) -> int:
        """Subject j's limit given the others': walk ranks below the limit; a host_cap row whose host had per_host
        genuinely dispatched rows earlier in row order, at ranks below their own subject's limit, extends it by one.
        A duplicate, a gap or any other popped row adds nothing (only a host cap leaves quota unspent)."""
        from linkscope.pipeline.donor_read_plan import POLICY

        limit, rank = quota, 0
        while rank < min(limit, len(self._eligible[j])):
            capped = self._caps[j].get(rank)
            if capped is not None:
                position, chosen = capped
                spent = sum(1 for at, sj, sr, host in self._support
                            if at < position and host == chosen.host and sr < limits[sj])
                limit += spent >= POLICY["per_host"]
            rank += 1
        return limit

    def _candidate(self, row: Any) -> Any:
        """The planner candidate the row claims (j, rank, subject, donor_index, donor_domain), or None."""
        j, rank = _field(row, "j", None), _field(row, "rank", None)
        if not (isinstance(j, int) and not isinstance(j, bool) and 0 <= j < len(self.snapshots)
                and isinstance(rank, int) and not isinstance(rank, bool) and 0 <= rank < len(self._eligible[j])):
            return None
        chosen = self._eligible[j][rank]
        if _field(row, "subject", None) != self.snapshots[j][0] or _field(row, "donor_index", None) != chosen.index \
                or _field(row, "donor_domain", None) != chosen.donor_domain:
            return None
        return chosen

    def bound(self, row: Any) -> bool:
        """The row is a selected candidate of subject j at its rank, with this capture on every node, only subject
        links, distinct non-negative preorders and the context its capture was hashed with."""
        chosen = self._candidate(row)
        if chosen is None or (chosen.j, chosen.rank) in self.duplicated or chosen.rank >= self.limit[chosen.j]:
            return False
        return self._wellformed(row, chosen)

    def _wellformed(self, row: Any, chosen: Any) -> bool:
        """Every per-row check except the selection limit and duplicate claims."""
        capture, row_id = _field(row, "capture_sha256", None), _field(row, "id", None)
        if not (isinstance(row_id, str) and _ROW_ID.fullmatch(row_id) and isinstance(capture, str) and _SHA256.fullmatch(capture)):
            return False
        domain = self.snapshots[chosen.j][0]
        nodes = _field(row, "nodes", None)
        return (isinstance(nodes, list) and all(_node_bound(node, capture, domain) for node in nodes)
                and len({_field(node, "preorder", None) for node in nodes}) == len(nodes)
                and _context_bound(row, chosen, capture, domain, raw_rows=self.snapshots[chosen.j][1],
                                   vendor_receipts=self._vendor_receipts, run_id=self._run_id,
                                   observed_at=self._observed_at, source_produced_at=self._source_produced_at))


def _context_bound(row: Any, chosen: Any, capture: str, subject: str, *,
                   raw_rows: Sequence[Mapping[str, Any]] = (),
                   vendor_receipts: Sequence[Mapping[str, Any]] = (), run_id: str | None = None,
                   observed_at: str | None = None, source_produced_at: str | None = None) -> bool:
    """Contract 12.3: the row's context hash is recomputed from its candidate, final key, subject, charset, targets."""
    from linkscope.pagereads.reading_context import context_sha256, reading_context
    from linkscope.pagereads.vendor_page_context import VENDOR_BASIS, validate_vendor_page_context

    vendor = _field(row, "vendor_page_context", None)
    if vendor is not None:
        if source_produced_at is not None and not _recent_vendor_time(source_produced_at, observed_at):
            return False
        expected = vendor_context_for_row(chosen.row, subject=subject, donor_index=chosen.index,
                                          raw_rows=raw_rows, vendor_receipts=vendor_receipts, run_id=run_id,
                                          observed_at=observed_at)
        if expected is None or vendor != expected:
            return False
        try:
            validate_vendor_page_context(vendor, url_from=chosen.url_from, subject=subject,
                                         targets=[expected["url_to"]])
        except ValueError:
            return False
        if any(VENDOR_BASIS in (_field(node, "basis", None) or [])
               and (_field(node, "link", None) != "target" or _field(node, "link_key", None) != vendor["url_to"])
               for node in _field(row, "nodes", None) or []):
            return False
    elif any(VENDOR_BASIS in (_field(node, "basis", None) or []) for node in _field(row, "nodes", None) or []):
        return False  # a legacy reading cannot claim vendor corroboration
    url_to = chosen.row.get("url_to")
    if vendor is not None:
        url_to = vendor["url_to"]
    context = reading_context(chosen.url_from, _field(row, "final_key", None), subject, _field(row, "charset", None),
                              [url_to] if isinstance(url_to, str) else [], vendor_page_context=vendor)
    return _field(row, "context_sha256", None) == context_sha256(capture, context)


def _vendor_receipt_rows_match(receipt: Mapping[str, Any], retained: list[Any],
                                raw_rows: Sequence[Mapping[str, Any]], donor_index: int, *, subject: str,
                                context_contract: Any, classification_fields: Sequence[str],
                                validate_row: Any) -> bool:
    """Match the ordered raw projection and refuse ambiguous assignments of equal rows."""
    source = {key: receipt[key] for key in ("endpoint", "collected_at", "request_fingerprint")}
    projected = []
    for kept in retained:
        context_contract._row(kept, receipt, classification_fields, validate_row)
        if not isinstance(kept, Mapping) or not isinstance(kept.get("fields"), Mapping) \
                or not isinstance(kept.get("context"), Mapping):
            return False
        fields, context = kept["fields"], kept["context"]
        if (set(fields) != set(classification_fields) or context.get("subject") != subject
                or context.get("source") != source or context.get("url_from") != fields.get("url_from")
                or context.get("root_name_source") != fields.get("root_name_source")
                or context.get("kind") != "vendor_link_context_diagnostic"
                or context.get("evidence_class") != "vendor_record_context"):
            return False
        item = {key: value for key, value in fields.items() if value is not None}
        if "powered_by" in item:
            item["powered_by"] = [value for value in item["powered_by"] if value]
        projected.append(item)
    for raw_row in raw_rows:
        validate_row(raw_row, subject)
    if context_contract.digest(projected) != context_contract.digest(list(raw_rows)):
        return False
    same_rows = [kept["context"].get("url_to") for item, kept in zip(projected, retained)
                 if context_contract.digest(item) == context_contract.digest(projected[donor_index])]
    if any(target != same_rows[0] for target in same_rows[1:]):
        return False  # equal raw projections with different vendor targets have no provable row assignment
    return True


def vendor_page_context_from_receipt(receipt: Mapping[str, Any], *, raw_rows: Sequence[Mapping[str, Any]],
                                     subject: str, donor_index: int, run_id: str,
                                     observed_at: str | None = None) -> dict[str, Any] | None:
    """Bind a retained vendor-context-v1 target without extending raw.json.

    The entire ordered projected receipt must equal this subject's raw rows. A
    filtered, reordered, duplicate-ambiguous or different-run packet cannot lend
    one target to another row. This consumes an already collected receipt only;
    it has no source instance, transport, credentials or paid-call capability.
    """
    from linkscope.pagereads.vendor_page_context import _bind_vendor_page_context, row_sha256
    from linkscope.pipeline import _vendor_classification_context as context_contract
    from linkscope.sources.base import CLASSIFICATION_FIELDS
    from linkscope.sources.classification_profiles import resolve_classification_profile
    from linkscope.sources.vendor_link_context import _validate_row

    try:
        profile = resolve_classification_profile("vendor-context-v1")
        if (not isinstance(receipt, Mapping) or not isinstance(receipt.get("contract"), Mapping)
                or set(receipt["contract"]) != {"id", "version"}
                or receipt["contract"].get("id") != "vendor-classification-response"
                or type(receipt["contract"].get("version")) is not int or receipt["contract"]["version"] != 1
                or type(run_id) is not str or not run_id or receipt.get("run_id") != run_id
                or receipt.get("subject") != subject or receipt.get("profile_id") != profile.id
                or receipt.get("profile_sha256") != profile.sha256
                or receipt.get("outcome") not in {"rows", "limit_reached"}
                or receipt.get("endpoint") != "/v3/site-explorer/all-backlinks"
                or type(donor_index) is not int or not 0 <= donor_index < len(raw_rows)):
            return None
        retained = receipt.get("rows")
        if (not isinstance(retained, list) or not 0 < len(retained) <= 100
                or type(receipt.get("received_rows")) is not int or receipt["received_rows"] != len(retained)):
            return None
        fingerprint = receipt.get("request_fingerprint")
        collected = receipt.get("collected_at")
        if type(fingerprint) is not str or not _SHA256.fullmatch(fingerprint) or type(collected) is not str:
            return None
        if not _recent_vendor_time(collected, observed_at):
            return None
        context_contract._receipt(receipt, subject=subject, run_id=run_id,
                                  profile_id=profile.id, profile_sha256=profile.sha256)
        if not _vendor_receipt_rows_match(receipt, retained, raw_rows, donor_index, subject=subject,
                                          context_contract=context_contract,
                                          classification_fields=CLASSIFICATION_FIELDS,
                                          validate_row=_validate_row):
            return None
        context = retained[donor_index]["context"]
        target = context.get("url_to")
        if (not isinstance(target, Mapping) or target.get("field") != "url_to" or target.get("status") != "present"
                or context.get("record_identity") != {"scope": "vendor_record", "url_from": raw_rows[donor_index]["url_from"],
                                                       "url_to": target.get("value")}):
            return None
        return _bind_vendor_page_context(raw_rows[donor_index], subject=subject, donor_index=donor_index,
                                          target=target.get("value"), source={
                                              "kind": "vendor-context-v1", "receipt_sha256": row_sha256(receipt),
                                              "receipt_row": donor_index, "request_fingerprint": fingerprint,
                                              "run_id": run_id, "collected_at": collected,
                                              "profile_sha256": profile.sha256})
    except (KeyError, TypeError, ValueError, UnicodeError):
        return None


def vendor_context_for_row(row: Mapping[str, Any], *, subject: str, donor_index: int,
                           raw_rows: Sequence[Mapping[str, Any]] = (),
                           vendor_receipts: Sequence[Mapping[str, Any]] = (),
                           run_id: str | None = None, observed_at: str | None = None) -> dict[str, Any] | None:
    """The row's explicit target, otherwise one unambiguous retained receipt; never a first-match guess."""
    from linkscope.pagereads.vendor_page_context import build_vendor_page_context

    direct = build_vendor_page_context(row, subject=subject, donor_index=donor_index)
    if direct is not None or not vendor_receipts or run_id is None:
        return direct
    matches = {}
    for receipt in vendor_receipts:
        found = vendor_page_context_from_receipt(receipt, raw_rows=raw_rows, subject=subject,
                                                 donor_index=donor_index, run_id=run_id, observed_at=observed_at)
        if found is not None:
            matches[found["source"]["receipt_sha256"]] = found
    return next(iter(matches.values())) if len(matches) == 1 else None


def _node_bound(node: Any, capture: str, subject: str) -> bool:
    from linkscope.pagereads.dom_reading import is_subject_link

    preorder = _field(node, "preorder", None)
    return (isinstance(preorder, int) and not isinstance(preorder, bool) and preorder >= 0
            and _field(node, "node_id", None) == f"dom1:{capture}:{preorder}"
            and is_subject_link(_field(node, "link_key", None), subject))


def _matches_raw(sample: _Sample, raw: Mapping[str, Any]) -> bool:
    """The offered snapshot rows are the accepted raw.json donors, per subject and in order (client, competitors)."""
    subjects = _subjects_of(raw)
    return len(subjects) == len(sample.snapshots) and all(
        item.get("domain") == domain
        and json.loads(json.dumps(list(item.get("donors") or []), ensure_ascii=False)) == donors
        for item, (domain, donors) in zip(subjects, sample.snapshots))


def refused_rows(result: Any, *, vendor_receipts: Sequence[Mapping[str, Any]] = (),
                 run_id: str | None = None, observed_at: str | None = None) -> list[str]:
    """The ids of read_whole rows that fail the 11.6 binding checks (they admit no category)."""
    try:
        rows = list(_field(result, "rows", None) or [])
    except Exception:  # noqa: BLE001 - malformed result data: no row to name
        return []
    try:
        sample = _Sample(result, vendor_receipts=vendor_receipts, run_id=run_id, observed_at=observed_at)
        return [str(_field(row, "id", "")) for row in rows
                if _field(row, "outcome", None) == "read_whole" and not sample.bound(row)]
    except Exception:  # noqa: BLE001 - an unsound or malformed result refuses every read row
        return [str(_field(row, "id", "")) for row in rows if _field(row, "outcome", None) == "read_whole"]


def admitted_page_evidence(
    result: Any, raw: Mapping[str, Any], *, vendor_receipts: Sequence[Mapping[str, Any]] = (),
    observed_at: str | None = None,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], int]:
    """(the classify page_evidence mapping, keys dropped because the baseline builds no such donor). A row admits
    only when it is bound to the result's own sample and capture (contracts 11.6, 12.3, 12.5); nothing is taken on
    trust, and a malformed or unsound result promotes nothing."""
    try:
        sample = _Sample(result, vendor_receipts=vendor_receipts, run_id=raw.get("run_id"),
                         observed_at=observed_at, source_produced_at=raw.get("produced_at"))
        if not _matches_raw(sample, raw):
            return {}, 0
        return _admitted(result, raw, sample)
    except Exception:  # noqa: BLE001 - contract 12.5: malformed data never raises out of admission
        return {}, 0


def _admitted(
    result: Any, raw: Mapping[str, Any], sample: _Sample,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], int]:
    mapping: dict[tuple[str, str], list[dict[str, Any]]] = {}
    dropped: set[tuple[str, str]] = set()
    for row in list(_field(result, "rows", None) or []):
        items = _row_items(row) if sample.bound(row) else []
        if not items:
            continue
        key = _classify_key(raw, row)
        if key is None:
            dropped.add((str(_field(row, "subject", "")), str(_field(row, "donor_domain", ""))))
            continue
        mapping.setdefault(key, []).extend(items)
    for key in [key for key, items in mapping.items() if len({i["category"] for i in items}) > 1]:
        del mapping[key]  # conflicting readings for one donor: diagnostics only
    return mapping, len(dropped)


def effects(baseline: Mapping[str, Any] | None, classified: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Baseline vs new primary category, per changed donor."""
    if not baseline or not classified:
        return []
    before = {(d.get("subject_domain"), d.get("donor_domain")): d for d in baseline.get("donors") or []}
    changed = []
    for donor in classified.get("donors") or []:
        key = (donor.get("subject_domain"), donor.get("donor_domain"))
        old = before.get(key)
        if old is not None and old.get("primary_category") != donor.get("primary_category"):
            changed.append({
                "subject_domain": key[0], "donor_domain": key[1],
                "baseline_primary": old.get("primary_category"),
                "new_primary": donor.get("primary_category"),
                "needs_human_review": donor.get("needs_human_review"),
            })
    return changed


def _first(result: Any, *names: str) -> Any:
    for name in names:
        value = _field(result, name, None)
        if value is not None:
            return value
    return None


def _totals(source: Any) -> dict[str, Any]:
    if source is None:
        return {}
    accounting = getattr(source, "accounting", None)  # a live session: what it actually sent
    totals = accounting() if callable(accounting) else _field(source, "totals", None)
    if callable(totals):
        totals = totals()
    if not isinstance(totals, Mapping):
        totals = {name: _field(source, name, None) for name in _ACCOUNTING_FIELDS}
    return {str(k): v for k, v in totals.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def build_document(
    result: Any, *, run_id: str, started_unix: float, raw_bytes: bytes,
    baseline: Mapping[str, Any] | None, classified: Mapping[str, Any] | None,
    discarded: str | None = None,
) -> dict[str, Any]:
    """The donor-reads v1 document; ``discarded`` gives the status, raw sha and no rows or effects."""
    from linkscope.pipeline.donor_read_plan import POLICY, policy_sha256

    complete = discarded is None
    status = str(_first(result, "status") or "complete") if complete else f"discarded:{discarded}"
    return {
        "contract": CONTRACT,
        "version": VERSION,
        "policy_id": POLICY["policy_id"],
        "policy_sha256": policy_sha256(),
        "run_id": run_id,
        "started_unix": started_unix,
        "raw_sha256": _sha256(raw_bytes),
        "sample_sha256": None if result is None else _plain(_first(result, "sample_sha256")),
        "status": status,
        "window": {
            "S": None if result is None else _plain(_first(result, "window_start_s", "S")),
            "stop_at": None if result is None else _plain(_first(result, "stop_at_s", "stop_at")),
            "R": None if result is None else _plain(_first(result, "reserve_s", "R")),
        },
        "totals": _plain(_totals(result)),
        "rows": _plain(list(_field(result, "rows", None) or [])) if complete else [],
        "subjects": _plain(_field(result, "subjects", None) or {}) if complete else {},
        "effects": effects(baseline, classified) if complete else [],
    }


def write_document(outdir: Path, document: Mapping[str, Any]) -> Path:
    from linkscope.pipeline.io import write_json_atomic

    path = outdir / DOCUMENT_NAME
    write_json_atomic(path, document)
    return path


def log_accounting(log: Any, source: Any, *, status: str, guard_denial: str | None = None) -> None:
    """One RunLog entry with counts only: requests, bytes, in flight, and a guard denial's type; never a URL."""
    log.record_donor_reads(status, _totals(source), guard_denial=guard_denial)


def subject_domains(domain: str, competitors: Sequence[str]) -> list[str]:
    from linkscope.sources.base import normalize_host

    return [normalize_host(domain), *(normalize_host(item) for item in competitors)]


def reserve_seconds(*, narrative: bool) -> float:
    """Contract 5.2: R = 200 s for a host/narrative-enabled run, else 30 s (the policy's values). The policy
    module is imported here, not at module level: importing the pipeline must not load the page fetcher (its
    http.client/ssl stack), which offline socket guards that replace socket.socket cannot survive."""
    from linkscope.pipeline.donor_read_plan import POLICY

    return float(POLICY["reserve_host_s"] if narrative else POLICY["reserve_plain_s"])


def baseline_classification(raw: Mapping[str, Any], *, taxonomy: str, run_id: str) -> dict[str, Any]:
    """The in-memory baseline classify document (no page evidence), for the effects only."""
    from linkscope.modules.classify import classify
    from linkscope.pipeline.steps import _raw_target_market

    return classify(raw, taxonomy=taxonomy, run_id=run_id, project_target_market=_raw_target_market(raw))
