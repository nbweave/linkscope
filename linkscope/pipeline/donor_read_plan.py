# -*- coding: utf-8 -*-
"""The pure donor-read planner (contract LIVE-DONOR-READS-20261004 v2, section 4).

POLICY is the provisional donor-read policy; policy_sha256() fingerprints its canonical JSON, the selection rule text
included. Eligibility, the per-subject order, the reservation b, the quotas q, the least-served pick with the per-host
cap, and sample_sha256 are all here, without threads, clocks or I/O: the session (linkscope.pipeline.donor_reads) holds
the lock around a Selection and decides what a picked row does.

q depends only on n and the eligible counts |E_j|; host-cap outcomes depend on arrival order (section 10).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from linkscope.pagereads.evidence import exact_key, target_safety

POLICY: dict[str, Any] = {
    "policy_id": "donor-read-v1",
    "selection_rule": (
        "eligible: vendor is_spam is False, target_safety(url_from) passes, not a messaging host; order within a "
        "subject: ascending hex sha256 of '{policy_id}|{policy_sha256}|{domain_j}|{exact_key(url_from)}', ties by "
        "donor index; b_j = min(C, floor(T/n) + [j < T mod n]); before the n-th arrival q_j = min(|E_j|, b_j), at it "
        "P = T - sum q_j is handed out round-robin over j while q_j < min(|E_j|, C); pick: the arrived subject with "
        "the smallest served_j (ties to the smallest j) with served_j < q_j pops its next candidate; a candidate "
        "whose host already has the per-host rows dispatched is not_attempted:host_cap and the next is promoted "
        "without using quota"),
    "workers": 4,
    "max_rows": 40,
    "per_subject": 12,
    "per_host": 2,
    "max_requests": 160,
    "byte_ledger_bytes": 50_331_648,
    "max_body_bytes": 2_000_000,
    "max_robots_bytes": 512_000,
    "connect_timeout_s": 5,
    "read_gap_s": 5,
    "page_total_s": 12,
    "dns_timeout_s": 3,
    "per_host_interval_s": 5,
    "max_page_hops": 3,
    "max_robots_hops": 5,
    "retries": 0,
    "local_window_s": 90,
    "max_parsers": 2,
    "parse_time_limit_s": 10,
    "parse_memory_limit_bytes": 1 << 30,
    "min_parse_left_s": 1,
    "min_pick_left_s": 3,
    "min_reserve_margin_s": 10,
    "reserve_host_s": 200,
    "reserve_plain_s": 30,
}

NOT_SELECTED_REASONS = ("spam_or_unknown", "messaging_host", "over_quota")  # plus url_rule:<code>
# target_safety's reasons, as the short codes of url_rule:<code>
URL_RULE_CODES = {
    "an unparsable URL": "unparsable",
    "not an http(s) URL with a host": "not_http",
    "credentials in the URL": "credentials",
    "a query or fragment": "query_or_fragment",
    "a host that IDNA remaps": "idna_remapped_host",
    "a host with characters outside letters, digits, dots and hyphens": "host_characters",
    "a non-public address": "non_public_address",
    "a numeric host that is not a plain address": "numeric_host",
    "a local host name": "local_host",
}


def _policy(policy: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return POLICY if policy is None else policy


def policy_sha256(policy: Mapping[str, Any] | None = None) -> str:
    """sha256 of the canonical JSON of the policy (the module's POLICY, read when called, by default)."""
    text = json.dumps(_policy(policy), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def reservations(n: int, policy: Mapping[str, Any] | None = None) -> list[int]:
    """b_j = min(C, floor(T/n) + [j < T mod n]) for j = 0..n-1."""
    rules = _policy(policy)
    total, per_subject = rules["max_rows"], rules["per_subject"]
    if n <= 0:
        return []
    return [min(per_subject, total // n + (1 if j < total % n else 0)) for j in range(n)]


def quotas(sizes: Sequence[int], policy: Mapping[str, Any] | None = None) -> list[int]:
    """The final q vector for the eligible counts |E_j| in j order (n = len(sizes))."""
    rules = _policy(policy)
    q = [min(size, b) for size, b in zip(sizes, reservations(len(sizes), rules))]
    left = rules["max_rows"] - sum(q)
    while left > 0:
        moved = False
        for j, size in enumerate(sizes):
            if left > 0 and q[j] < min(size, rules["per_subject"]):
                q[j] += 1
                left -= 1
                moved = True
        if not moved:
            break
    return q


def url_rule_code(reason: str) -> str:
    return URL_RULE_CODES.get(reason, "other")


def not_eligible_reason(row: Mapping[str, Any]) -> str | None:
    """Why a raw donor row is not eligible (a not-selected reason), or None when it is."""
    if row.get("is_spam") is not False:
        return "spam_or_unknown"
    url = row.get("url_from")
    if not isinstance(url, str):
        return "url_rule:unparsable"
    unsafe = target_safety(url)
    if unsafe is not None:
        return f"url_rule:{url_rule_code(unsafe)}"
    if exact_key(url) is None:
        return "url_rule:uncomparable"
    # imported here: importing the planner (admission, manifests) must not load the fetcher's http.client/ssl
    from linkscope.pagereads.fetch import messaging_host

    if messaging_host(urlsplit(url).hostname):
        return "messaging_host"
    return None


def order_hash(domain: str, url_from: str, policy: Mapping[str, Any] | None = None,
               sha: str | None = None) -> str:
    rules = _policy(policy)
    text = f"{rules['policy_id']}|{sha or policy_sha256(rules)}|{domain}|{exact_key(url_from)}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def host_key(url_from: str) -> str:
    """The donor host the per-host cap counts: one site with or without www."""
    host = (urlsplit(url_from).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


@dataclass(frozen=True)
class Candidate:
    """One eligible row of subject j: its raw index, its rank in the subject's order and its host."""

    j: int
    index: int
    rank: int
    url_from: str
    host: str
    donor_domain: str
    row: Mapping[str, Any]


@dataclass
class SubjectPlan:
    j: int
    domain: str
    raw_rows: int
    eligible: list[Candidate]
    not_selected: Counter[str]
    served: int = 0
    popped: int = 0


def eligible_order(domain: str, j: int, rows: Sequence[Mapping[str, Any]], policy: Mapping[str, Any] | None = None,
                   sha: str | None = None) -> tuple[list[Candidate], Counter[str]]:
    """(the eligible rows in the contract's order, the not-selected counts of the others by reason)."""
    rules = _policy(policy)
    sha = sha or policy_sha256(rules)
    reasons: Counter[str] = Counter()
    keyed = []
    for index, row in enumerate(rows):
        reason = not_eligible_reason(row)
        if reason is not None:
            reasons[reason] += 1
            continue
        keyed.append((order_hash(domain, row["url_from"], rules, sha), index, row))
    keyed.sort(key=lambda item: (item[0], item[1]))
    candidates = [Candidate(j, index, rank, row["url_from"], host_key(row["url_from"]),
                            str(row.get("root_name_source") or ""), row)
                  for rank, (_hash, index, row) in enumerate(keyed)]
    return candidates, reasons


def sample_sha256(subjects: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
                  policy: Mapping[str, Any] | None = None) -> str:
    """Fingerprint of the ordered (j, rank, exact_key(url_from)) of every eligible row of every subject, plus the
    final q vector; subjects is [(domain_j, raw donor dicts of subject j)] in j order (what raw.json holds)."""
    rules = _policy(policy)
    sha = policy_sha256(rules)
    entries: list[list[Any]] = []
    sizes = []
    for j, (domain, rows) in enumerate(subjects):
        candidates, _reasons = eligible_order(domain, j, rows, rules, sha)
        sizes.append(len(candidates))
        entries.extend([j, c.rank, exact_key(c.url_from)] for c in candidates)
    document = {"policy_id": rules["policy_id"], "policy_sha256": sha, "eligible": entries,
                "q": quotas(sizes, rules)}
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Selection:
    """The selection state of one wave of n subjects (n known at bind). Not thread-safe: the caller locks."""

    domains: list[str]
    policy: Mapping[str, Any] = field(default_factory=lambda: POLICY)
    subjects: list[SubjectPlan | None] = field(init=False)
    reserved: list[int] = field(init=False)
    final: list[int] | None = field(init=False, default=None)
    host_rows: Counter[str] = field(init=False, default_factory=Counter)

    def __post_init__(self) -> None:
        self.subjects = [None] * len(self.domains)
        self.reserved = reservations(len(self.domains), self.policy)
        self._sha = policy_sha256(self.policy)

    @property
    def n(self) -> int:
        return len(self.domains)

    def arrived(self, j: int) -> bool:
        return self.subjects[j] is not None

    def arrive(self, j: int, rows: Sequence[Mapping[str, Any]]) -> SubjectPlan:
        """Subject j's raw rows arrive; at the n-th arrival (the barrier) the final q is fixed."""
        candidates, reasons = eligible_order(self.domains[j], j, rows, self.policy, self._sha)
        plan = SubjectPlan(j, self.domains[j], len(rows), candidates, reasons)
        self.subjects[j] = plan
        if all(s is not None for s in self.subjects):
            self.final = quotas([len(s.eligible) for s in self.subjects if s is not None], self.policy)
        return plan

    def quota(self, j: int) -> int:
        if self.final is not None:
            return self.final[j]
        plan = self.subjects[j]
        return 0 if plan is None else min(len(plan.eligible), self.reserved[j])

    def _ready(self) -> list[SubjectPlan]:
        return [s for s in self.subjects
                if s is not None and s.served < self.quota(s.j) and s.popped < len(s.eligible)]

    def pickable(self) -> bool:
        return bool(self._ready())

    def available(self) -> int:
        """Rows that could be picked now (an upper bound: a host cap may promote fewer)."""
        return sum(min(self.quota(s.j) - s.served, len(s.eligible) - s.popped) for s in self._ready())

    def pick(self) -> tuple[list[Candidate], Candidate | None]:
        """(the host-capped candidates passed over, the picked candidate or None). The pick uses quota; a host-capped
        candidate does not, and the next one of the same subject is promoted."""
        capped: list[Candidate] = []
        while True:
            ready = self._ready()
            if not ready:
                return capped, None
            plan = min(ready, key=lambda s: (s.served, s.j))
            candidate = plan.eligible[plan.popped]
            plan.popped += 1
            if self.host_rows[candidate.host] >= self.policy["per_host"]:
                capped.append(candidate)
                continue
            plan.served += 1
            return capped, candidate

    def dispatch(self, candidate: Candidate) -> None:
        """The picked candidate is really dispatched: it counts against its host's cap."""
        self.host_rows[candidate.host] += 1

    def stats(self, j: int) -> dict[str, Any]:
        """Subject j's eligible count, final quota and not-selected counts (over_quota: eligible rows never picked)."""
        plan = self.subjects[j]
        if plan is None:
            return {"arrived": False, "raw_rows": 0, "eligible": 0, "q": 0,
                    "not_selected": {reason: 0 for reason in NOT_SELECTED_REASONS}}
        not_selected = {reason: 0 for reason in NOT_SELECTED_REASONS}
        not_selected.update(plan.not_selected)
        not_selected["over_quota"] = len(plan.eligible) - plan.popped
        return {"arrived": True, "raw_rows": plan.raw_rows, "eligible": len(plan.eligible), "q": self.quota(j),
                "not_selected": dict(sorted(not_selected.items()))}
