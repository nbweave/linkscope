# -*- coding: utf-8 -*-
"""Whole-document DOM reading of one fetched donor page (contract LIVE-DONOR-READS-20261004 v2, section 5.3).

Ported without importing tools from the C1-DOM tools at f3ec21b (full_dom_sidecar._after_parse/_nodes/_links/
_node_verdict, known_source_sidecar._node_readings, known_source_read._occurrence_id; contract C1-DOM v2 with
amendments 1-12), for a live read: the bytes are in memory (never kept), the targets are the row's own, and there is
no vendor-loss gate (a live read has no lost row). One extract_dom_provenance call per page, at most MAX_PARSERS at
once in this process, bounded by min(10 s, left()) and 1 GiB. A node is dom1:<capture sha256>:<preorder>.

Row outcomes: read_whole, read_partial, read_no_subject_link (this document, this time only), non_admissible:<code>,
unavailable:<kind> (over_parse_bound, empty_document, parser_limit:<kind>, parser_too_deep, parser_error,
provenance_inconsistent) and abstained:parse_budget. Statements about absence concern this document only.
"""

from __future__ import annotations

import hashlib
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from linkscope.pagereads import evidence
from linkscope.pagereads.reading_context import context_sha256, reading_context
from linkscope.pagereads.vendor_page_context import VENDOR_BASIS, validate_vendor_page_context

# Equal to linkscope.modules.classify_rules.PAGE_EVIDENCE_CATEGORIES (pinned by a test; this package is a leaf).
PAGE_EVIDENCE_CATEGORIES = ("crowd", "articles", "submits")
MAX_BODY_BYTES = 2_000_000  # inclusive; also the parse bound
PARSE_TIME_LIMIT_S = 10.0
PARSE_MEMORY_LIMIT_BYTES = 1 << 30
MIN_PARSE_LEFT_S = 1.0
MAX_PARSERS = 2
HTML5LIB = "1.1"
PARSER_LIMITS = ("time", "memory", "signal", "recursion")
UNKNOWN = ("unknown", "conflicting")
# The only v8 reading that depends on the occurrence's own chain: a comment location.
LOCAL = {"crowd": "location:comment"}

_PARSERS = threading.BoundedSemaphore(MAX_PARSERS)


class _Outcome(Exception):
    """The row's outcome, raised where the first failing check decides it."""

    def __init__(self, outcome: str) -> None:
        super().__init__(outcome)
        self.outcome = outcome


def occurrence_id(subject: str, url_from_key: str, url_to_key: str) -> str:
    """known_source_read._occurrence_id (the id tools.dev_case_attach gives the same triple)."""
    return hashlib.sha256(f"{subject}\n{url_from_key}\n{url_to_key}".encode()).hexdigest()[:16]


def is_subject_link(url_to: Any, subject: str) -> bool:
    """An exact subject link: an exact key whose host is the subject or a subdomain of it."""
    key = evidence.exact_key(url_to) if isinstance(url_to, str) else None
    if key is None:
        return False
    host, subject = (urlsplit(key).hostname or "").lower(), subject.lower()
    return host == subject or host.endswith("." + subject)


# ---- before the parse ---------------------------------------------------------------------------------------------


def _before_parse(body: bytes, subject: str, label: str | None, reading: dict[str, Any]) -> None:
    """The checks that need no parse, class B before class C (C1-DOM amendment 9)."""
    if not body:
        raise _Outcome("unavailable:empty_document")
    if len(body) > MAX_BODY_BYTES:
        raise _Outcome("unavailable:over_parse_bound")
    if evidence._canonical_host(subject) is None:
        raise _Outcome("non_admissible:subject_host_ambiguous")
    name, source, _bom = evidence.decide_encoding(body[:evidence.PRESCAN_BYTES], label, "utf-8")
    reading["encoding"] = {"label": label, "decided": name, "source": source, "final": None}
    if source == "default" and not body.isascii():
        raise _Outcome("non_admissible:charset_undeclared_non_ascii")


def _evidence_class(found: Mapping[str, Any]) -> None:
    status = found.get("status")
    if status == "input_too_complex" and found.get("limit") == "cancelled":
        raise _Outcome("unavailable:cancelled")  # the owner closed before the parse started (contract 11.1)
    if status == "input_too_complex" and found.get("limit") in PARSER_LIMITS:
        raise _Outcome(f"unavailable:parser_limit:{found['limit']}")
    if status == "input_too_deep":
        raise _Outcome("unavailable:parser_too_deep")
    if status == "input_too_large":
        raise _Outcome("unavailable:over_parse_bound")
    if status not in ("found", "absent") or not isinstance(found.get("dom_provenance"), Mapping):
        raise _Outcome("unavailable:parser_error")


def _parse(body: bytes, url_from: str, targets: list[str], subject: str, final_url: str | None,
           label: str | None, left: Callable[[], float], reading: dict[str, Any],
           parsers: ParserOwner | None = None) -> dict[str, Any]:
    """One extract_dom_provenance call under the module's parser semaphore, at the contract's bounds."""
    if left() < MIN_PARSE_LEFT_S:
        raise _Outcome("abstained:parse_budget")
    if not _PARSERS.acquire(timeout=max(0.0, left() - MIN_PARSE_LEFT_S)):
        raise _Outcome("abstained:parse_budget")
    cleanup_confirmed = True
    try:
        remaining = left()
        if remaining < MIN_PARSE_LEFT_S:
            raise _Outcome("abstained:parse_budget")
        reading["parsed"] = True
        try:
            found = evidence.extract_dom_provenance(
                body, url_from, targets, subject=subject, final_url=final_url, transport_encoding=label,
                max_bytes=MAX_BODY_BYTES, time_limit=min(PARSE_TIME_LIMIT_S, remaining),
                memory_limit=PARSE_MEMORY_LIMIT_BYTES, runner=None if parsers is None else parsers.run)
        except evidence.EvidenceError as exc:
            cleanup_confirmed = getattr(exc, "_parser_cleanup_confirmed", True)
            raise _Outcome("unavailable:parser_error") from exc
    finally:
        if cleanup_confirmed:
            _PARSERS.release()
    _evidence_class(found)
    return found


# ---- after the parse ----------------------------------------------------------------------------------------------


def _one_to_one(indices: dict[int, int], preorders: list[int], complete: bool) -> bool:
    if any(not 0 <= i < len(preorders) or preorders[i] != p for i, p in indices.items()):
        return False
    return not complete or set(indices) == set(range(len(preorders)))


def _consistent(found: Mapping[str, Any], prov: Mapping[str, Any]) -> bool:
    occurrences, preorders = found.get("occurrences") or [], list(prov["occurrence_preorder"])
    extra, extra_preorders = prov["additional_occurrences"], list(prov["additional_preorder"])
    anchors, complete = prov["subject_anchors"], not prov["subject_anchors_capped"]
    on = [(a["occurrence"], a["preorder"]) for a in anchors if a["occurrence"] is not None]
    off = [(a["additional"], a["preorder"]) for a in anchors if a["additional"] is not None]
    every = [*preorders, *extra_preorders, *(a["preorder"] for a in anchors)]
    return (len(preorders) == len(occurrences) == len(set(preorders)) and preorders == sorted(preorders)
            and len(extra_preorders) == len(extra) == len(set(extra_preorders))
            and len(dict(on)) == len(on) and len(dict(off)) == len(off)
            and _one_to_one(dict(on), preorders, complete) and _one_to_one(dict(off), extra_preorders, complete)
            and all(isinstance(p, int) and 0 <= p < prov["elements"] for p in every))


def _check_provenance(found: Mapping[str, Any]) -> None:
    """The occurrence-to-anchor map (C1-DOM class A): a broken one is never read."""
    prov = found["dom_provenance"]
    if prov.get("version") != evidence.DOM_PROVENANCE_VERSION or prov.get("html5lib") != HTML5LIB:
        raise _Outcome("unavailable:provenance_inconsistent")
    try:
        consistent = _consistent(found, prov)
    except (KeyError, TypeError) as exc:
        raise _Outcome("unavailable:provenance_inconsistent") from exc
    if not consistent:
        raise _Outcome("unavailable:provenance_inconsistent")


def _after_parse(subject: str, found: Mapping[str, Any], reading: dict[str, Any]) -> None:
    """The DOM's own class C and class B findings (full_dom_sidecar._after_parse)."""
    prov = found["dom_provenance"]
    base = prov["base"]
    reading["encoding"]["final"] = prov["encoding"]
    anchors = prov["subject_anchors"]
    reading["enumeration"] = {
        "elements": prov["elements"], "subject_anchors": prov["subject_anchors_total"],
        **{kind: sum(a["kind"] == kind for a in anchors) for kind in ("exact", "indirect", "unreadable")},
        "subject_anchors_capped": prov["subject_anchors_capped"], "matches": found.get("matches"),
        "occurrences": len(found.get("occurrences") or []), "truncated": bool(found.get("truncated")),
        "additional_matches": prov["additional_matches"], "additional_occurrences": len(prov["additional_preorder"])}
    if base["href"] and subject.lower() in base["href"].lower():
        raise _Outcome("non_admissible:base_on_subject")
    if base["fallback"]:
        raise _Outcome("non_admissible:base_unparseable")
    if prov["encoding"] != reading["encoding"]["decided"]:
        raise _Outcome("non_admissible:charset_late_declaration")
    if found.get("truncated") or prov["additional_matches"] > len(prov["additional_preorder"]):
        raise _Outcome("unavailable:parser_limit:occurrence_cap")
    if prov["subject_anchors_capped"]:
        raise _Outcome("unavailable:parser_limit:subject_anchor_cap")


def _node_readings(view: Mapping[str, Any], page_type_source: str | None = None) -> list[dict[str, Any]] | None:
    """Each node's frozen v8 reading, in document order (known_source_sidecar._node_readings): occurrences are split
    only by the region each sits in, and each region's group is categorized together. None when not every
    occurrence was read (a truncated parse) or none was found."""
    if view.get("status") != "found" or view.get("truncated"):
        return None
    occurrences = list(view.get("occurrences") or [])
    regions = [evidence._reading(o) for o in occurrences]
    verdicts: dict[str, dict[str, Any]] = {}
    for region in dict.fromkeys(regions):
        group = [o for o, r in zip(occurrences, regions) if r == region]
        verdicts[region] = evidence.categorize({**view, "occurrences": group}, page_type_source=page_type_source)
    if page_type_source is not None:
        whole = evidence.categorize(view, page_type_source=page_type_source)
        if whole["conflicts"]:
            # The bridge must not turn only the editorial occurrence of a mixed
            # editorial/widget or editorial/comment target into an admitted link.
            for verdict in verdicts.values():
                verdict.update(hypothesis="unknown", conflicts=whole["conflicts"],
                               basis=list(dict.fromkeys([*verdict["basis"], *whole["basis"]])))
    return [{"hypothesis": verdicts[r]["hypothesis"], "basis": verdicts[r]["basis"],
             "conflicts": verdicts[r]["conflicts"]} for r in regions] or None


def node_verdict(subject: str, url_to: str, reading: Any, basis: Sequence[str], complete: bool
                 ) -> tuple[str, str | None]:
    """(reason, scope) of one DOM node, the first failing check of C1-DOM 3.3 without the vendor-loss gate; reason
    "" admits."""
    if not is_subject_link(url_to, subject):
        return "not_exact_link", None
    if reading in UNKNOWN or not isinstance(reading, str):
        return (f"{reading}_reading" if reading in UNKNOWN else "unknown_reading"), None
    if reading not in PAGE_EVIDENCE_CATEGORIES:
        return "no_category_reading", None
    if LOCAL.get(reading) in basis:
        return "", "whole" if complete else "partial"
    return ("", "whole") if complete else ("needs_whole_page", None)


def _nodes(found: Mapping[str, Any], own: list[tuple[dict[str, Any], int]], link: Mapping[str, Any],
           context: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The nodes of one link key, read from a view of that key split from the one parse."""
    if not own:
        return []
    view = {**{k: v for k, v in found.items() if k != "dom_provenance"},
            "occurrences": [o for o, _ in own], "status": "found", "matches": len(own), "truncated": False}
    vendor = context.get("vendor_page_context")
    # A source record's metadata never migrates to another href on the same page.
    assisted = bool(vendor and link["link"] == "target" and link["link_key"] == vendor["url_to"])
    readings = _node_readings(view, vendor["page_type_source"] if assisted else None) \
        or [{"hypothesis": None, "basis": [], "conflicts": []}] * len(own)
    nodes = []
    for (_, preorder), node in zip(own, readings):
        basis = list(node["basis"] or [])
        if assisted:
            basis.append(VENDOR_BASIS)
            if vendor["is_content"] is False and "location:editorial" in basis:
                basis.append("vendor_placement:disagrees_with_dom")
        reason, scope = node_verdict(context["subject"], link["url_to"], node["hypothesis"], basis,
                                     context["complete"])
        result = {"node_id": f"dom1:{context['capture']}:{preorder}", "preorder": preorder,
                  "link": link["link"], "link_key": link["link_key"], "reading": node["hypothesis"],
                  "basis": basis, "verdict": reason or f"admitted:{scope}", "scope": scope}
        if assisted:
            result["conflicts"] = list(node["conflicts"])
        nodes.append(result)
    return nodes


def _link_keys(url_from: str, subject: str, targets: Sequence[str], prov: Mapping[str, Any]
               ) -> list[dict[str, Any]]:
    """Every read target, then every additional exact subject key with its first anchor's resolved URL."""
    url_from_key = evidence.exact_key(url_from) or url_from
    links: list[dict[str, Any]] = []
    for url_to in targets:
        key = evidence.exact_key(url_to)
        if key is not None and all(link["link_key"] != key for link in links):
            links.append({"link": "target", "url_to": url_to, "link_key": key})
    first: dict[str, str] = {}
    for anchor in prov["subject_anchors"]:
        if anchor["kind"] == "exact" and anchor["additional"] is not None:
            first.setdefault(anchor["key"], anchor.get("url") or anchor["key"])
    links.extend({"link": "additional", "url_to": url_to, "link_key": key} for key, url_to in first.items())
    for link in links:
        link["occurrence_id"] = occurrence_id(subject, url_from_key, link["link_key"])
    return links


def _links(url_from: str, subject: str, targets: Sequence[str], found: Mapping[str, Any],
           context: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the links with their reason, every node of every link)."""
    prov = found["dom_provenance"]
    pairs = {"target": list(zip(found.get("occurrences") or [], prov["occurrence_preorder"])),
             "additional": list(zip(prov["additional_occurrences"], prov["additional_preorder"]))}
    links, nodes = [], []
    for link in _link_keys(url_from, subject, targets, prov):
        own = [(o, p) for o, p in pairs[link["link"]] if o["target"] == link["link_key"]]
        found_nodes = _nodes(found, own, link, context)
        nodes.extend(found_nodes)
        links.append({"link": link["link"], "link_key": link["link_key"], "occurrence_id": link["occurrence_id"],
                      "nodes": len(found_nodes), "reason": None if found_nodes else "link_absent_in_document"})
    return links, nodes


# ---- the reading --------------------------------------------------------------------------------------------------


def _read(body: bytes, url_from: str, targets: list[str], subject: str, final_url: str | None,
          label: str | None, left: Callable[[], float], reading: dict[str, Any],
          parsers: ParserOwner | None = None) -> None:
    _before_parse(body, subject, label, reading)
    found = _parse(body, url_from, targets, subject, final_url, label, left, reading, parsers)
    _check_provenance(found)
    _after_parse(subject, found, reading)
    prov = found["dom_provenance"]
    complete = not any(a["kind"] == "unreadable" for a in prov["subject_anchors"])
    context = {"subject": subject, "complete": complete, "capture": reading["capture_sha256"],
               "vendor_page_context": reading.get("vendor_page_context")}
    reading["links"], reading["nodes"] = _links(url_from, subject, targets, found, context)
    reading["dom_complete"] = complete
    if not prov["subject_anchors_total"]:
        reading.update(outcome="read_no_subject_link", reason="no_subject_link_in_document")
    else:
        reading["outcome"] = "read_whole" if complete else "read_partial"


def read_whole_document(body: bytes, url_from: str, targets: Sequence[str], *, subject: str,
                        final_url: str | None, transport_encoding: str | None,
                        left: Callable[[], float], parsers: ParserOwner | None = None,
                        vendor_page_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The whole-DOM reading of one fetched page: outcome, reason, dom_complete, capture_sha256, bytes, parsed,
    encoding {label, decided, source, final}, enumeration, links and nodes (each node_id, preorder, link, link_key,
    reading, basis, verdict ("admitted:<scope>" or the reason) and scope). Nothing of the page's text is kept.
    left is the caller's seconds-left callable; the parse needs at least MIN_PARSE_LEFT_S of it. parsers, when given,
    owns the parser child (a donor-read session); without it the parse runs as extract_dom_provenance's default."""
    reading: dict[str, Any] = {
        "outcome": None, "reason": None, "dom_complete": False, "capture_sha256": hashlib.sha256(body).hexdigest(),
        "bytes": len(body), "parsed": False, "encoding": None, "enumeration": None, "links": [], "nodes": []}
    # Contract 13.2: the page URL and base are parsed in exactly the normalized form that is hashed into the context
    # (exact_key aliases such as /a/%2e%2e and / resolve a relative link alike), never in the raw form.
    vendor = None
    if vendor_page_context is not None:
        try:
            vendor = validate_vendor_page_context(vendor_page_context, url_from=url_from,
                                                   subject=subject, targets=targets)
        except ValueError:
            reading.update(outcome="non_admissible:vendor_context_mismatch", dom_complete=False)
            context = reading_context(url_from, final_url, subject, transport_encoding, targets)
            reading.update(context=context, context_sha256=context_sha256(reading["capture_sha256"], context))
            return reading
        reading["vendor_page_context"] = vendor
    context = reading_context(url_from, final_url, subject, transport_encoding, targets, vendor_page_context=vendor)
    try:
        _read(body, context["url_from"] or url_from, list(targets), subject, context["final_url"] or final_url,
              transport_encoding, left, reading, parsers)
    except _Outcome as found:
        reading.update(outcome=found.outcome, dom_complete=False, links=[], nodes=[])
    reading["context"] = context
    reading["context_sha256"] = context_sha256(reading["capture_sha256"], reading["context"])
    return reading


# ---- parser children ----------------------------------------------------------------------------------------------


class ParserOwner:
    """The parser children of one owner (a live donor-read session; contract 11.1): exactly the subprocess.Popen
    handles it started, nothing found any other way. A child is spawned and registered under the owner's lock, and a
    closed owner starts nothing, so a close() that races a launch either prevents the spawn or kills the registered
    child. close() SIGKILLs only the live owned children; the thread that started each one waits for it (reaps it)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: set[subprocess.Popen[bytes]] = set()
        self._closed = False

    def run(self, payload: Mapping[str, Any], time_limit: float, memory_limit: int) -> dict[str, Any]:
        """The extract_dom_provenance runner for this owner's parses."""
        return evidence._parse_owned(payload, time_limit, memory_limit, spawn=self._spawn, release=self._release)

    def _spawn(self, argv: Sequence[str], **arguments: Any) -> subprocess.Popen[bytes] | None:
        with self._lock:
            if self._closed:
                return None
            policy = arguments.pop("_parser_policy", None)
            if policy is None:
                proc = subprocess.Popen(argv, **arguments)  # legacy private callers
            else:
                backend = evidence._process_backend()
                try:
                    proc = backend.spawn(argv, arguments, **policy)
                except backend.ParserBackendError as exc:
                    if not exc.cleanup_confirmed and exc.process is not None:
                        self._live.add(exc.process)
                    raise
            self._live.add(proc)
            return proc

    def _release(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._live.discard(proc)

    def close(self) -> int:
        """Start nothing more and SIGKILL the owned children still running; returns how many were signalled."""
        with self._lock:
            self._closed = True
            live = list(self._live)
        signalled = 0
        backend = evidence._process_backend()
        for proc in live:
            if isinstance(proc, backend.JobProcess):
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass  # finish also attempts the exact captured Popen handle.
                    signalled += 1
                backend.finish(proc)
                continue
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:  # it ended in between; its starter reaps it
                    continue
                signalled += 1
        return signalled
