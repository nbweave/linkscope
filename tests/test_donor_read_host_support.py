# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 14 (root recheck 3): a `not_attempted:host_cap` row extends
its subject's limit only when its host already had `per_host` genuinely dispatched rows before it. A genuinely
dispatched row is a valid, non-duplicate, attempted row (a read, or an `unavailable:*` outcome that followed dispatch)
of a subject at a rank below that subject's reachable limit; the reachable limits are the least fixed point rooted in
the initial quotas, growing only through supported host-cap extensions, so mutual support cannot bootstrap anything.
Support counts only dispatched rows earlier in the result's recorded global row order (ids are assigned in pick
order). Written before the fix.

Two kinds of fixtures:
- REAL sessions (fake clock and transport, real isolated DOM parses; root's exact counterexample and positive control);
- SYNTHETIC results (no session): rows built from the planner's own candidates, carrying genuine context hashes, so
  one support rule can be broken alone and the global row order can be chosen.

Assumptions beyond the contract's names (listed in the falsifier's report): admitted_page_evidence(result, raw) ->
(mapping keyed (subject, donor_domain), dropped); refused_rows(result); a result's row order is the order of its rows
list and its ids r001.. follow that order; per_host is POLICY["per_host"] (2). The synthetic searches vary donor paths
(never hosts) until the planner's hash order puts the donors at the needed ranks.
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from tests import donor_read_session_fakes as fakes
from tests.donor_read_session_fakes import Book, FakeClock, comment, donor, eligible_donors, field, html, rows
from tests.donor_read_session_fakes import run_wave

CLIENT, ONE, TWO = "client.example", "rival-one.example", "rival-two.example"
DOMAINS = [CLIENT, ONE, TWO]
SHA = "cd" * 32


def record() -> Any:
    from linkscope.pipeline import donor_reads_record

    return donor_reads_record


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    return record().admitted_page_evidence(result, raw)[0]


def raw_of(subjects: Sequence[tuple[str, list[dict[str, Any]]]]) -> dict[str, Any]:
    return {"client": {"domain": subjects[0][0], "donors": subjects[0][1]},
            "competitors": [{"domain": d, "donors": ds} for d, ds in subjects[1:]]}


# ======================================================================================================================
# Real sessions: root's counterexample and positive control
# ======================================================================================================================


def _placed(subjects_count: int, condition: Callable[[int, int], bool], prefix: str) -> list[tuple[str, list[Any]]]:
    """Per subject 12 unique donors and one on the shared host, whose planner rank satisfies condition(j, rank)."""
    from linkscope.pipeline.donor_read_plan import eligible_order

    placed = []
    for j, domain in enumerate(DOMAINS[:subjects_count]):
        uniques = eligible_donors(f"{prefix}{j}", 12)
        for suffix in range(300):
            donors = [donor("shared-reach.example", path=f"/j{j}-{suffix}", root=f"shared-{prefix}{j}.example"),
                      *uniques]
            order = eligible_order(domain, j, donors)[0]
            rank = next(c.rank for c in order if c.url_from.startswith("https://shared-reach.example"))
            if condition(j, rank):
                break
        else:
            raise AssertionError("bounded fixture generation failed")
        placed.append((domain, donors))
    return placed


def _real_wave(subjects: list[tuple[str, list[Any]]], body: bytes | None = None) -> Any:
    book = Book(FakeClock(1000.0), threads=1, default_body=body)
    result, _run = run_wave(book, subjects)
    return result


ALL_LINKS = html("".join(comment(f"https://{d}/services") for d in DOMAINS))


def test_rival_rank_twelve_rows_refused_by_their_own_quota_never_support_a_client_host_cap() -> None:
    """Root's counterexample. The shared donor is in the client's selection (rank < 12) and beyond both rivals'
    quotas (rank 12). The client's row is rewritten as a host_cap and genuine reads of the two rivals' rank-12 rows
    (refused by their own quotas) are appended as 'support', followed by a genuine client rank-12 read."""
    from linkscope.pipeline.donor_read_plan import eligible_order

    subjects = _placed(3, lambda j, rank: rank < 12 if j == 0 else rank == 12, "reach")
    result = _real_wave(subjects, ALL_LINKS)
    raw = raw_of(subjects)
    assert len(rows(result)) == 36 and not any(field(r, "outcome") == "not_attempted:host_cap" for r in rows(result))
    before = set(admitted(result, raw))
    assert len(before) == 36

    found = copy.deepcopy([dict(r) for r in rows(result)])
    common = next(r for r in found if r["j"] == 0 and r["donor_domain"] == "shared-reach0.example")
    common.update(outcome="not_attempted:host_cap", attempted=False, nodes=[])
    for j in (1, 2, 0):  # genuine receipts of the very candidates, from single-donor sessions
        domain, donors = subjects[j]
        candidate = eligible_order(domain, j, donors)[0][12]
        single = _real_wave([(domain, [dict(candidate.row)])], ALL_LINKS)
        genuine = copy.deepcopy(dict(rows(single)[0]))
        genuine.update(id=f"r{len(found) + 1:03d}", j=j, subject=domain, rank=12, donor_index=candidate.index,
                       donor_domain=candidate.donor_domain)
        found.append(genuine)
    changed = dataclasses.replace(result, rows=found)
    victim = (CLIENT, eligible_order(CLIENT, 0, subjects[0][1])[0][12].donor_domain)
    mapping = admitted(changed, raw)
    assert victim not in mapping, f"the client's rank-12 donor was promoted ({len(mapping)} admitted)"
    assert set(mapping) == before - {(CLIENT, "shared-reach0.example")}, sorted(set(mapping) ^ before)


def test_the_independent_three_subject_control_stays_exact() -> None:
    """Root's positive control: one shared donor per subject, all inside the quotas: exactly one host_cap row (the
    third dispatch of the host, supported across subjects), 37 rows, 36 admitted, 39 classified."""
    from linkscope.modules.classify import classify

    subjects = _placed(3, lambda j, rank: rank < 12, "positive")
    body_of = {d["url_from"]: (ALL_LINKS if d["root_name_source"].startswith("shared-")
                               else html(comment(f"https://{domain}/services")))
               for domain, ds in subjects for d in ds}
    book = Book(FakeClock(1000.0), threads=1)
    for url, body in body_of.items():
        book.pages[url] = fakes.Page(body=body)
    result, _run = run_wave(book, subjects)
    raw = raw_of(subjects)
    mapping = admitted(result, raw)
    counts = (sum(field(r, "outcome") == "not_attempted:host_cap" for r in rows(result)), len(rows(result)),
              len(mapping), len(classify(raw, produced_at="frozen", page_evidence=mapping)["donors"]))
    assert counts == (1, 37, 36, 39), counts


# ======================================================================================================================
# Synthetic results
# ======================================================================================================================


def _donor(host: str, path: str, root: str, domain: str) -> dict[str, Any]:
    return {"url_from": f"https://{host}{path}", "root_name_source": root, "url_to": f"https://{domain}/services",
            "is_spam": False, "is_content": False, "link_type": "text", "is_dofollow": True,
            "domain_rating_source": 20}


class World:
    """Subjects with their planner candidates, and builders of well-formed rows for them."""

    def __init__(self, subjects: list[tuple[str, list[dict[str, Any]]]]) -> None:
        from linkscope.pipeline.donor_read_hook import canonical_rows
        from linkscope.pipeline.donor_read_plan import POLICY, eligible_order, policy_sha256, sample_sha256

        self.subjects = subjects
        self.order = [eligible_order(domain, j, donors)[0] for j, (domain, donors) in enumerate(subjects)]
        self.policy = SimpleNamespace(policy_id=POLICY["policy_id"], policy_sha256=policy_sha256(),
                                      sample_sha256=sample_sha256(subjects),
                                      snapshots=[(d, tuple(canonical_rows(ds))) for d, ds in subjects])
        self.raw = raw_of(subjects)

    def rank_of(self, j: int, root: str) -> int:
        return next(c.rank for c in self.order[j] if c.donor_domain == root)

    def read(self, j: int, rank: int, outcome: str = "read_whole") -> dict[str, Any]:
        from linkscope.pagereads.reading_context import context_sha256, reading_context

        candidate, domain = self.order[j][rank], self.subjects[j][0]
        url_to = candidate.row.get("url_to")
        final_key = candidate.url_from
        node = {"node_id": f"dom1:{SHA}:3", "preorder": 3, "link_key": f"https://{domain}/services",
                "reading": "crowd", "basis": ["location:comment"], "verdict": "admitted:whole", "scope": "whole"}
        base = {"j": j, "subject": domain, "donor_index": candidate.index, "rank": rank,
                "donor_domain": candidate.donor_domain, "attempted": True, "outcome": outcome}
        if outcome != "read_whole":
            return {**base, "nodes": []}
        context = reading_context(candidate.url_from, final_key, domain, "utf-8", [url_to])
        return {**base, "dom_complete": True, "capture_sha256": SHA, "final_key": final_key, "charset": "utf-8",
                "nodes": [node], "context_sha256": context_sha256(SHA, context)}

    def skipped(self, j: int, rank: int, outcome: str = "not_attempted:host_cap") -> dict[str, Any]:
        candidate = self.order[j][rank]
        return {"j": j, "subject": self.subjects[j][0], "donor_index": candidate.index, "rank": rank,
                "donor_domain": candidate.donor_domain, "outcome": outcome, "attempted": False, "nodes": []}

    def result(self, found: list[dict[str, Any]]) -> Any:
        numbered = [{**row, "id": f"r{n:03d}"} for n, row in enumerate(found, start=1)]
        return SimpleNamespace(rows=numbered, **vars(self.policy))

    def key(self, j: int, rank: int) -> tuple[str, str]:
        return self.subjects[j][0], self.order[j][rank].donor_domain


def _search(shapes: list[Callable[[str, int, int], tuple[list[dict[str, Any]], Callable[[World], bool]]]]) -> World:
    """Vary donor paths until every subject's shape is satisfied by the planner's order."""
    for seed in range(400):
        subjects, tests = [], []
        for j, shape in enumerate(shapes):
            donors, check = shape(DOMAINS[j], j, seed)
            subjects.append((DOMAINS[j], donors))
            tests.append(check)
        world = World(subjects)
        if all(check(world) for check in tests):
            return world
    raise AssertionError("bounded fixture generation failed")


def _uniques(domain: str, j: int, count: int, seed: int) -> list[dict[str, Any]]:
    return [_donor(f"u{j}-{i}.example", f"/p{seed}-{i}", f"u{j}-{i}.example", domain) for i in range(count)]


def _shared(domain: str, host: str, count: int, seed: int, tag: str) -> list[dict[str, Any]]:
    return [_donor(host, f"/s{seed}-{k}", f"{tag}-{k}.example", domain) for k in range(count)]


def _shared_ranks(world: World, j: int, tag: str) -> list[int]:
    return sorted(c.rank for c in world.order[j] if c.donor_domain.startswith(f"{tag}-"))


# ---- one subject: three donors on one host --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def own() -> World:
    """Subject A: 13 eligible donors, three on the host X (the cap is 2): the third in rank order (rank < 12) is
    host-capped and the 13th candidate (rank 12) is the replacement."""
    def shape(domain: str, j: int, seed: int) -> tuple[list[dict[str, Any]], Callable[[World], bool]]:
        donors = [*_shared(domain, "x-host.example", 3, seed, "own"), *_uniques(domain, j, 10, seed)]
        return donors, lambda w: _shared_ranks(w, 0, "own")[2] < 12 and _shared_ranks(w, 0, "own")[0] < \
            _shared_ranks(w, 0, "own")[2]

    return _search([shape])


def _own_rows(world: World, *, supporter: Callable[[dict[str, Any]], dict[str, Any] | None] = lambda r: r
              ) -> list[dict[str, Any]]:
    """Pick order of subject 0 with the third X donor capped; `supporter` may rewrite or drop the first X row."""
    shared = _shared_ranks(world, 0, "own")
    found = []
    for rank in range(13):
        if rank == shared[2]:
            found.append(world.skipped(0, rank))
            continue
        row = world.read(0, rank)
        if rank == shared[0]:
            row = supporter(row)
            if row is None:
                continue
        found.append(row)
    return found


def _replacement(world: World) -> tuple[str, str]:
    return world.key(0, 12)


def test_a_legitimate_own_subject_replacement_is_admitted(own: World) -> None:
    """Control: two dispatched X rows precede the host_cap row, so the 13th candidate (rank 12) is admitted."""
    mapping = admitted(own.result(_own_rows(own)), own.raw)
    assert _replacement(own) in mapping and len(mapping) == 12, len(mapping)


def test_an_unavailable_row_that_followed_dispatch_still_supports_the_host_cap(own: World) -> None:
    """Control: the first X row ended unavailable:http_error after its dispatch; it is still a dispatched row."""
    rewrite = lambda r: {**own.read(0, r["rank"], "unavailable:http_error")}  # noqa: E731
    mapping = admitted(own.result(_own_rows(own, supporter=rewrite)), own.raw)
    assert _replacement(own) in mapping and len(mapping) == 11, len(mapping)


def _reordered(own: World, move: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> Any:
    return own.result(move(_own_rows(own)))


def test_support_that_comes_after_the_host_cap_row_in_row_order_does_not_count(own: World) -> None:
    def support_last(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
        capped = [r for r in found if r["outcome"] == "not_attempted:host_cap"]
        host = [r for r in found if str(r["donor_domain"]).startswith("own-") and r not in capped]
        rest = [r for r in found if r not in capped and r not in host]
        return [*capped, *rest, *host]

    mapping = admitted(_reordered(own, support_last), own.raw)
    assert _replacement(own) not in mapping


def _without_support(own: World, damage: Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]] | None]) -> Any:
    shared = _shared_ranks(own, 0, "own")
    found = []
    for row in _own_rows(own):
        if row["rank"] == shared[0] and row["outcome"] != "not_attempted:host_cap":
            replaced = damage(row)
            found.extend([] if replaced is None else [replaced] if isinstance(replaced, dict) else replaced)
        else:
            found.append(row)
    return own.result(found)


SUPPORT_DAMAGE: dict[str, Callable[[dict[str, Any]], Any]] = {
    "not_attempted_outcome": lambda r: {**r, "outcome": "not_attempted:donor_budget", "attempted": False, "nodes": []},
    "attempted_flag_false": lambda r: {**r, "attempted": False},
    "duplicated_row": lambda r: [r, {**copy.deepcopy(r)}],
    "bad_context_hash": lambda r: {**r, "context_sha256": "0" * 64},
    "malformed_rank": lambda r: {**r, "rank": str(r["rank"])},
    "unbound_candidate": lambda r: {**r, "donor_index": 999},
}


@pytest.mark.parametrize("damage", sorted(SUPPORT_DAMAGE))
def test_a_row_that_was_not_genuinely_dispatched_never_supports_a_host_cap(own: World, damage: str) -> None:
    """With only one valid dispatched X row left the host is below per_host, so the cap extends nothing."""
    mapping = admitted(_without_support(own, SUPPORT_DAMAGE[damage]), own.raw)
    assert _replacement(own) not in mapping, damage


def test_a_bare_host_cap_without_any_support_extends_nothing(own: World) -> None:
    mapping = admitted(_without_support(own, lambda r: None), own.raw)
    assert _replacement(own) not in mapping


# ---- two subjects: cross-subject support ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cross() -> dict[str, Any]:
    """A (client): 12 eligible donors, one on X, all read. B (rival one): 13 eligible donors, two on X; the second X
    donor in rank order (rank < 12) is host-capped, so B's rank 12 is the replacement. Support: A's X row and B's
    first X row, both dispatched earlier in row order than B's host_cap."""
    def a(domain: str, j: int, seed: int) -> tuple[list[dict[str, Any]], Callable[[World], bool]]:
        return [*_shared(domain, "x-host.example", 1, seed, "sa"), *_uniques(domain, j, 11, seed)], lambda w: True

    def b(domain: str, j: int, seed: int) -> tuple[list[dict[str, Any]], Callable[[World], bool]]:
        donors = [*_shared(domain, "x-host.example", 2, seed, "sb"), *_uniques(domain, j, 11, seed)]
        return donors, lambda w: _shared_ranks(w, 1, "sb")[1] < 12

    return {"world": _search([a, b])}


def _cross_rows(world: World, *, a_first: bool = True, a_row: Callable[[dict[str, Any]], Any] = lambda r: r,
                a_outside: bool = False) -> list[dict[str, Any]]:
    shared_b = _shared_ranks(world, 1, "sb")
    a_rows = [a_row(world.read(0, rank)) for rank in range(len(world.order[0]))]
    b_rows = [world.skipped(1, rank) if rank == shared_b[1] else world.read(1, rank) for rank in range(13)]
    return [*a_rows, *b_rows] if a_first else [*b_rows, *a_rows]


def test_a_legitimate_cross_subject_replacement_is_admitted(cross: dict[str, Any]) -> None:
    """Control: the support is another subject's genuinely dispatched, in-quota X row earlier in row order."""
    world = cross["world"]
    mapping = admitted(world.result(_cross_rows(world)), world.raw)
    assert world.key(1, 12) in mapping and len(mapping) == 24, len(mapping)


def test_cross_subject_support_that_comes_later_in_row_order_does_not_count(cross: dict[str, Any]) -> None:
    world = cross["world"]
    mapping = admitted(world.result(_cross_rows(world, a_first=False)), world.raw)
    assert world.key(1, 12) not in mapping


def test_another_subjects_not_attempted_row_does_not_support(cross: dict[str, Any]) -> None:
    world = cross["world"]
    shared_a = _shared_ranks(world, 0, "sa")[0]
    refuse = lambda r: ({**r, "outcome": "not_attempted:donor_budget", "attempted": False, "nodes": []}  # noqa: E731
                        if r["rank"] == shared_a else r)
    mapping = admitted(world.result(_cross_rows(world, a_row=refuse)), world.raw)
    assert world.key(1, 12) not in mapping


@pytest.fixture(scope="module")
def cross_outside() -> World:
    """Like `cross`, but A has 13 eligible donors and its X donor is the 13th (rank 12): beyond A's quota."""
    def a(domain: str, j: int, seed: int) -> tuple[list[dict[str, Any]], Callable[[World], bool]]:
        return [*_shared(domain, "x-host.example", 1, seed, "sa"), *_uniques(domain, j, 12, seed)], \
            lambda w: _shared_ranks(w, 0, "sa") == [12]

    def b(domain: str, j: int, seed: int) -> tuple[list[dict[str, Any]], Callable[[World], bool]]:
        donors = [*_shared(domain, "x-host.example", 2, seed, "sb"), *_uniques(domain, j, 11, seed)]
        return donors, lambda w: _shared_ranks(w, 1, "sb")[1] < 12

    return _search([a, b])


def test_a_row_beyond_another_subjects_quota_never_supports_a_host_cap(cross_outside: World) -> None:
    world = cross_outside
    shared_b = _shared_ranks(world, 1, "sb")
    a_rows = [world.read(0, rank) for rank in range(13)]  # ranks 0..11 in quota, rank 12 (the X donor) beyond it
    b_rows = [world.skipped(1, rank) if rank == shared_b[1] else world.read(1, rank) for rank in range(13)]
    mapping = admitted(world.result([*a_rows, *b_rows]), world.raw)
    assert world.key(0, 12) not in mapping and world.key(1, 12) not in mapping


# ---- mutual support cannot bootstrap ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def circular() -> World:
    """Two subjects of 13 eligible donors. A: an X donor read inside its quota (x1), an X donor host-capped (x2) and a
    Y donor at rank 12 (outside its quota). B: the same with the hosts swapped. A's cap claims support from B's
    outside X row and B's cap from A's outside Y row: each extension would put the other's outside row inside."""
    def side(first: str, second: str, tag: str, other: str):  # noqa: ANN202
        def shape(domain: str, j: int, seed: int) -> tuple[list[dict[str, Any]], Callable[[World], bool]]:
            donors = [*_shared(domain, f"{first}-host.example", 2, seed, f"{tag}f"),
                      *_shared(domain, f"{second}-host.example", 1, seed, f"{tag}s"),
                      *_uniques(domain, j, 10, seed)]
            return donors, lambda w: _shared_ranks(w, j, f"{tag}s") == [12] and _shared_ranks(w, j, f"{tag}f")[1] < 12

        return shape

    return _search([side("x", "y", "ca", "cb"), side("y", "x", "cb", "ca")])


def test_two_subjects_cannot_support_each_others_host_caps_by_rows_outside_their_quotas(circular: World) -> None:
    w = circular
    first_a, first_b = _shared_ranks(w, 0, "caf"), _shared_ranks(w, 1, "cbf")
    outside_a, outside_b = w.read(0, 12), w.read(1, 12)  # A's Y row, B's X row: both beyond their quotas
    a_rows = [w.skipped(0, r) if r == first_a[1] else w.read(0, r) for r in range(12)]
    b_rows = [w.skipped(1, r) if r == first_b[1] else w.read(1, r) for r in range(12)]
    # the outside rows come first in row order, so each cap sees the other's as 'earlier'
    mapping = admitted(w.result([outside_a, outside_b, *a_rows, *b_rows]), w.raw)
    assert w.key(0, 12) not in mapping and w.key(1, 12) not in mapping
    assert len(mapping) == 22, len(mapping)  # the 11 + 11 reads inside the quotas


# ---- controls: refusals, duplicates, gaps, malformed data ------------------------------------------------------------


@pytest.fixture(scope="module")
def plain() -> World:
    return _search([lambda d, j, s: (_uniques(d, j, 13, s), lambda w: True)])


def test_a_budget_refusal_serves_quota_and_extends_nothing(plain: World) -> None:
    """Control: rank 5 was refused by the donor budget (it counts as served), so the 13th candidate is past the quota."""
    found = [plain.skipped(0, r, "not_attempted:donor_budget") if r == 5 else plain.read(0, r) for r in range(13)]
    mapping = admitted(plain.result(found), plain.raw)
    assert plain.key(0, 12) not in mapping and len(mapping) == 11


def test_a_duplicated_rank_admits_neither_row(plain: World) -> None:
    found = [plain.read(0, r) for r in range(12)]
    found.append(copy.deepcopy(found[4]))
    mapping = admitted(plain.result(found), plain.raw)
    assert plain.key(0, 4) not in mapping and len(mapping) == 11


def test_a_gap_makes_no_room_for_the_next_candidate(plain: World) -> None:
    found = [plain.read(0, r) for r in range(13) if r != 3]  # rank 3 has no row at all
    mapping = admitted(plain.result(found), plain.raw)
    assert plain.key(0, 12) not in mapping and plain.key(0, 3) not in mapping and len(mapping) == 11


@pytest.mark.parametrize("damage", [lambda r: r.update(j=[0]), lambda r: r.update(rank={"x": 1}),
                                    lambda r: r.update(nodes=5)],
                         ids=["j-unhashable", "rank-unhashable", "nodes-not-a-list"])
def test_malformed_rows_fail_closed(own: World, damage: Callable[[dict[str, Any]], None]) -> None:
    found = _own_rows(own)
    damage(found[0])
    try:
        mapping = admitted(own.result(found), own.raw)
    except Exception as error:  # noqa: BLE001
        pytest.fail(f"{type(error).__name__} escaped admission: {error}")
    assert mapping == {}
