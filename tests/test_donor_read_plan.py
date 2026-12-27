# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 v2, section 4 (the pure planner, linkscope/pipeline/donor_read_plan.py)
and the matching bullets of section 9 (rows, per subject, per host, requests; q under every arrival permutation).

Written from the contract text before the code exists. The planner's rules are re-derived independently in
tests/donor_read_session_fakes.py (ref_reservations, ref_quotas, ref_order, ref_reason) and every observable of
the module is compared with them: directly where the contract names the function (POLICY, policy_sha256), and through
DonorReadSession (section 5.1's API) with fake transports and a one-thread executor elsewhere.

Assumptions beyond the contract's names (listed in the report):
- donor_read_plan.reservations(n) -> the b vector, and donor_read_plan.quotas(sizes) -> the final q vector for
  the eligible counts |E_j| in j order (n = len(sizes));
- donor_read_plan.sample_sha256(subjects) takes [(domain_j, raw donor dicts of subject j)] in j order (what raw.json
  holds) and returns the hex digest the session reports as DonorReadResult.sample_sha256;
- POLICY["policy_id"] holds "donor-read-v1"; policy_sha256() reads the module's POLICY when called and is the sha256
  of json.dumps(POLICY, sort_keys=True, separators=(",", ":"), ensure_ascii=False);
- the order hash is compared as lowercase hex, ascending;
- DonorReadResult.subjects holds, per subject, "not_selected" counts keyed by reason (url_rule:<code> reasons start
  with "url_rule:"), and is a list in j order or a mapping keyed by domain.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
from collections.abc import Mapping
from typing import Any

import pytest

from tests.donor_read_session_fakes import (
    BYTE_LEDGER,
    C_PER_SUBJECT,
    HOST_CAP,
    PAGE_BYTES,
    POLICY_ID,
    REQUEST_CAP,
    ROBOTS_BYTES,
    T_ROWS,
    WINDOW_S,
    Book,
    FakeClock,
    Page,
    dispatched,
    donor,
    eligible_donors,
    field,
    no_spam_flag,
    outcomes,
    plan,
    read_count,
    ref_order,
    ref_quotas,
    ref_rank_key,
    ref_reservations,
    rows,
    run_wave,
    seeded,
)

CLIENT = "client.example"


def subjects_of(sizes: list[int], prefix: str = "s") -> list[tuple[str, list[dict[str, Any]]]]:
    return [(f"{prefix}{j}.example", eligible_donors(f"{prefix}{j}-d", size)) for j, size in enumerate(sizes)]


def per_subject(result: Any) -> dict[str, Any]:
    subjects = field(result, "subjects")
    if isinstance(subjects, Mapping):
        return dict(subjects)
    return {field(s, "subject", None) or field(s, "domain"): s for s in subjects}


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _leaves(value: Any) -> list[Any]:
    if isinstance(value, Mapping):
        return [leaf for v in value.values() for leaf in _leaves(v)]
    if isinstance(value, (list, tuple)):
        return [leaf for v in value for leaf in _leaves(v)]
    return [value]


# ======================================================================================================================
# POLICY and policy_sha256
# ======================================================================================================================


def test_policy_names_the_contract_values() -> None:
    policy = plan().POLICY
    assert policy["policy_id"] == POLICY_ID
    leaves = _leaves(_plain(policy))
    numbers = {leaf for leaf in leaves if isinstance(leaf, (int, float)) and not isinstance(leaf, bool)}
    expected = {4, T_ROWS, C_PER_SUBJECT, HOST_CAP, REQUEST_CAP, BYTE_LEDGER, PAGE_BYTES, ROBOTS_BYTES, 5, 12, 3,
                WINDOW_S, 2}
    assert expected <= numbers, sorted(expected - numbers)
    rule = [leaf for leaf in leaves if isinstance(leaf, str) and "sha256" in leaf]
    assert rule, "the selection rule text is part of POLICY"


def test_policy_sha256_is_the_canonical_json_fingerprint() -> None:
    module = plan()
    text = json.dumps(_plain(module.POLICY), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert module.policy_sha256() == hashlib.sha256(text.encode("utf-8")).hexdigest()


def _changed(value: Any) -> Any:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str):
        return value + "-changed"
    if isinstance(value, (list, tuple)):
        return [*value, "changed"]
    if isinstance(value, Mapping):
        return {**value, "changed": True}
    return "changed"


def _paths(value: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    if isinstance(value, Mapping):
        return [p for k, v in value.items() for p in _paths(v, (*prefix, k))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _paths(v, (*prefix, i))]
    return [prefix]


def test_policy_sha256_changes_when_any_policy_value_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = plan()
    base = module.policy_sha256()
    plain = _plain(module.POLICY)
    paths = _paths(plain)
    assert len(paths) >= 18, paths  # section 4 names at least eighteen values
    seen = {base}
    for path in paths:
        changed = copy.deepcopy(plain)
        holder = changed
        for step in path[:-1]:
            holder = holder[step]
        holder[path[-1]] = _changed(holder[path[-1]])
        monkeypatch.setattr(module, "POLICY", changed)
        sha = module.policy_sha256()
        assert sha not in seen, path
        seen.add(sha)
    monkeypatch.undo()
    assert module.policy_sha256() == base


# ======================================================================================================================
# Reservation and quotas
# ======================================================================================================================


def test_reservations_match_the_contract_for_every_n() -> None:
    assert list(plan().reservations(7)) == [6, 6, 6, 6, 6, 5, 5]
    for n in range(1, 61):
        assert list(plan().reservations(n)) == ref_reservations(n), n
    assert list(plan().reservations(41))[-1] == 0


@pytest.mark.parametrize(("sizes", "expected"), [
    ([11], [11]), ([12], [12]), ([13], [12]),
    ([10, 10, 10, 9], [10, 10, 10, 9]), ([10, 10, 10, 10], [10, 10, 10, 10]), ([11, 10, 10, 10], [10, 10, 10, 10]),
    ([12, 12, 12, 3], [12, 12, 12, 3]), ([12, 12, 12, 4], [12, 12, 12, 4]), ([12, 12, 12, 5], [12, 12, 11, 5]),
    ([0, 30, 0], [0, 12, 0]), ([1, 1, 40, 40], [1, 1, 12, 12]),
    ([6, 6, 6, 6, 6, 5, 5], [6, 6, 6, 6, 6, 5, 5]), ([7, 0, 9, 9, 9, 9, 9], [7, 0, 7, 7, 7, 6, 6]),
])
def test_quotas_hold_the_contract_boundaries(sizes: list[int], expected: list[int]) -> None:
    assert ref_quotas(sizes) == expected  # the reference itself, against the contract's numbers
    assert list(plan().quotas(sizes)) == expected


def test_quotas_equal_the_reference_on_random_sizes() -> None:
    rng = seeded(20261004)
    for _ in range(500):
        n = rng.randint(1, 45)
        sizes = [rng.choice([0, 1, 2, 5, 9, 11, 12, 13, 30]) for _ in range(n)]
        assert list(plan().quotas(sizes)) == ref_quotas(sizes), sizes


# ======================================================================================================================
# Through the session: eligibility, order, quotas, host cap, request ceiling
# ======================================================================================================================


def test_not_selected_reasons_and_eligibility() -> None:
    donors = [
        donor("ok-1.example", "/a"),
        donor("spam.example", "/a", is_spam=True),
        no_spam_flag("unknown.example", "/a"),
        donor("none.example", "/a", is_spam=None),
        donor("zero.example", "/a", is_spam=0),  # not `is False`
        donor("query.example", url="https://query.example/a?id=1"),
        donor("fragment.example", url="https://fragment.example/a#x"),
        donor("creds.example", url="https://user:pw@creds.example/a"),
        donor("ftp.example", url="ftp://ftp.example/a"),
        donor("wa.me", url="https://wa.me/123456"),
        donor("t.me", url="https://t.me/someone"),
        donor("chat.whatsapp.com", root="whatsapp.com", url="https://chat.whatsapp.com/abc"),
        donor("ok-2.example", "/b"),
    ]
    book = Book(FakeClock())
    result, _run = run_wave(book, [(CLIENT, donors)])
    stats = per_subject(result)[CLIENT]
    reasons = dict(field(stats, "not_selected"))
    url_rule = {k: v for k, v in reasons.items() if k.startswith("url_rule:")}
    assert reasons.get("spam_or_unknown") == 4, reasons
    assert sum(url_rule.values()) == 4 and all(len(k) > len("url_rule:") for k in url_rule), reasons
    assert reasons.get("messaging_host") == 3, reasons
    assert reasons.get("over_quota", 0) == 0
    assert sorted(book.entered) == ["https://ok-1.example/a", "https://ok-2.example/b"]
    assert len(rows(result)) == 2


def test_rows_of_one_subject_are_dispatched_in_the_hash_order() -> None:
    donors = eligible_donors("order", 12)
    book = Book(FakeClock())
    _result, _run = run_wave(book, [(CLIENT, donors)])
    expected = [donors[i]["url_from"] for i in ref_order(CLIENT, donors)]
    assert book.entered == expected
    assert expected != [d["url_from"] for d in donors]  # the hash, not the raw order, decides


def test_the_order_depends_on_the_subject_domain() -> None:
    donors = eligible_donors("same", 12)
    one, two = Book(FakeClock()), Book(FakeClock())
    run_wave(one, [("first-subject.example", donors)])
    run_wave(two, [("second-subject.example", donors)])
    assert one.entered == [donors[i]["url_from"] for i in ref_order("first-subject.example", donors)]
    assert two.entered == [donors[i]["url_from"] for i in ref_order("second-subject.example", donors)]
    assert one.entered != two.entered


@pytest.mark.parametrize(("size", "expected"), [(11, 11), (12, 12), (13, 12)])
def test_one_subject_takes_at_most_c_rows(size: int, expected: int) -> None:
    book = Book(FakeClock())
    result, _run = run_wave(book, subjects_of([size]))
    assert dispatched(result) == expected == len(book.entered)
    stats = per_subject(result)["s0.example"]
    assert dict(field(stats, "not_selected")).get("over_quota", 0) == size - expected


@pytest.mark.parametrize(("sizes", "expected"), [
    ([10, 10, 10, 9], 39), ([10, 10, 10, 10], 40), ([11, 10, 10, 10], 40),
    ([12, 12, 12, 3], 39), ([12, 12, 12, 4], 40), ([12, 12, 12, 5], 40),
])
def test_four_subjects_take_at_most_t_rows(sizes: list[int], expected: int) -> None:
    book = Book(FakeClock())
    result, _run = run_wave(book, subjects_of(sizes))
    assert dispatched(result) == expected == len(book.entered)
    for j, q in enumerate(ref_quotas(sizes)):
        assert dispatched(result, f"s{j}.example") == q, (j, sizes)


def test_seven_subjects_reserve_six_or_five() -> None:
    sizes = [12] * 7
    book = Book(FakeClock())
    result, _run = run_wave(book, subjects_of(sizes))
    assert [dispatched(result, f"s{j}.example") for j in range(7)] == [6, 6, 6, 6, 6, 5, 5]


def _permutations(n: int, rng: Any) -> list[tuple[int, ...]]:
    every = list(itertools.permutations(range(n)))
    return every if len(every) <= 24 else rng.sample(every, 8)


def test_q_is_invariant_under_every_arrival_permutation() -> None:
    rng = seeded(4)
    cases = [[12, 12, 12, 5], [0, 30, 1], [13, 2, 13, 2], [3, 3, 3, 3, 30]]
    cases += [[rng.choice([0, 1, 4, 9, 12, 13, 20]) for _ in range(rng.randint(1, 5))] for _ in range(6)]
    for sizes in cases:
        expected = ref_quotas(sizes)
        subjects = subjects_of(sizes, prefix="p")
        for order in _permutations(len(sizes), rng):
            book = Book(FakeClock())
            result, _run = run_wave(book, subjects, order=order)
            got = [dispatched(result, f"p{j}.example") for j in range(len(sizes))]
            assert got == expected, (sizes, order)


def _shared_host_donor(domain: str, others: list[dict[str, Any]], host: str) -> dict[str, Any]:
    """A donor on `host` whose url ranks inside the subject's first C candidates (chosen by the contract's hash)."""
    for attempt in range(500):
        candidate = donor(host, f"/shared-{attempt}", root=f"{host}")
        keys = sorted([ref_rank_key(domain, d["url_from"]) for d in others])
        if ref_rank_key(domain, candidate["url_from"]) < keys[C_PER_SUBJECT - 2]:
            return candidate
    raise AssertionError("no rank found")


@pytest.mark.parametrize(("sharing", "expected"), [(1, 1), (2, 2), (3, 2)])
def test_a_host_shared_by_subjects_dispatches_at_most_two_rows(sharing: int, expected: int) -> None:
    host = "shared-host.example"
    subjects = []
    for j in range(3):
        domain = f"h{j}.example"
        others = eligible_donors(f"h{j}-own", 12)
        rows_j = [*others]
        if j < sharing:
            rows_j.append(_shared_host_donor(domain, others, host))
        subjects.append((domain, rows_j))
    book = Book(FakeClock())
    result, _run = run_wave(book, subjects)
    shared = [r for r in rows(result) if host in str(field(r, "donor_domain"))]
    sent = [url for url in book.entered if f"//{host}/" in url]
    assert len(sent) == expected
    assert sum(field(r, "outcome") == "not_attempted:host_cap" for r in shared) == sharing - expected
    for j in range(3):
        # a host-capped candidate uses no quota: the next candidate is promoted, so every subject still fills C
        assert dispatched(result, f"h{j}.example") == C_PER_SUBJECT


@pytest.mark.parametrize(("need", "capped"), [(159, 0), (160, 0), (161, 1)])
def test_the_request_ceiling_refuses_the_request_past_160(need: int, capped: int) -> None:
    subjects = subjects_of([10, 10, 10, 10], prefix="r")
    book = Book(FakeClock())
    book.default = Page(requests=4)  # robots, two redirect hops, the page
    odd = subjects[3][1][0]["url_from"]
    book.pages[odd] = Page(requests=4 + need - 160)
    result, _run = run_wave(book, subjects)
    counts = outcomes(result)
    assert book.sent == min(need, REQUEST_CAP)
    assert counts.get("unavailable:request_cap", 0) == capped
    assert read_count(counts) == 40 - capped
    assert counts.get("not_attempted:request_cap", 0) == 0


def test_rows_not_started_after_the_ceiling_are_not_attempted() -> None:
    subjects = subjects_of([10, 10, 10, 10], prefix="n")
    book = Book(FakeClock())
    book.default = Page(requests=8)
    result, _run = run_wave(book, subjects)
    counts = outcomes(result)
    assert book.sent == REQUEST_CAP
    assert read_count(counts) == 20
    assert counts.get("not_attempted:request_cap", 0) == 20, counts
    assert len(book.entered) == 20


# ======================================================================================================================
# sample_sha256
# ======================================================================================================================


def _sample_subjects() -> list[tuple[str, list[dict[str, Any]]]]:
    return [(CLIENT, [*eligible_donors("c", 13), donor("spam-c.example", is_spam=True)]),
            ("rival.example", eligible_donors("r", 5))]


def test_sample_sha256_is_what_the_session_reports_and_recomputable() -> None:
    subjects = _sample_subjects()
    book = Book(FakeClock())
    result, _run = run_wave(book, subjects, order=[1, 0])
    value = plan().sample_sha256(subjects)
    assert isinstance(value, str) and len(value) == 64 and int(value, 16) >= 0
    assert field(result, "sample_sha256") == value
    assert plan().sample_sha256(copy.deepcopy(subjects)) == value


def test_sample_sha256_ignores_rows_that_are_not_eligible() -> None:
    subjects = _sample_subjects()
    more = [(d, [*rows_j, donor("late-spam.example", is_spam=True), donor("q.example", url="https://q.example/?a=1")])
            for d, rows_j in subjects]
    assert plan().sample_sha256(more) == plan().sample_sha256(subjects)


def test_sample_sha256_changes_with_the_order_and_the_quotas() -> None:
    subjects = _sample_subjects()
    base = plan().sample_sha256(subjects)
    renamed = [("client-renamed.example", subjects[0][1]), subjects[1]]  # another order within subject 0
    swapped = [subjects[1], subjects[0]]  # j changes
    grown = [subjects[0], ("rival.example", eligible_donors("r", 6))]  # one more eligible row and a new q
    shrunk = [(CLIENT, subjects[0][1][:12]), subjects[1]]  # |E_0| 13 -> 12: same q_0 = 12, one row fewer
    values = {base, *(plan().sample_sha256(s) for s in (renamed, swapped, grown, shrunk))}
    assert len(values) == 5
