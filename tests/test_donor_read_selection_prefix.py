# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 13.1 (S1, root recheck 2): the admitted rows of a subject
form a reachable ordered selection. Duplicate claims of one candidate contribute no capacity; a not_attempted row
extends the quota only when it lies inside the reachable prefix walked so far; a row (read or diagnostic) beyond that
prefix neither is admitted nor extends anything, so a diagnostic can never bootstrap its own or a preceding unselected
read. Genuinely reachable host-cap replacements stay admitted. Written before the fix.

Real sessions on the fake transport (tests/donor_read_session_fakes.py, the DOM reading in its real isolated
child, no network); a forged row is a GENUINE row of a real run of the very donor it names, re-labelled with the
candidate's rank, so every per-row check (capture, nodes, context hash) holds and only the selection rule can refuse
it. The selections below have no gaps (every walked candidate has a row), so they do not depend on how a gap is
treated. Every wait is bounded.

Assumptions beyond the contract's names (listed in the falsifier's report): admitted_page_evidence(result, raw) ->
(mapping keyed (subject, donor_domain), dropped); DonorReadResult is a dataclass whose rows are dicts.
"""

from __future__ import annotations

import copy
import dataclasses
from typing import Any

import pytest

from tests import donor_read_session_fakes as fakes
from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    call_with_timeout,
    donor,
    eligible_donors,
    field,
    new_session,
    offer,
    rows,
    run_wave,
    start_and_bind,
)

C0 = 1000.0
CLIENT = "client.example"


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    return admitted_page_evidence(result, raw)[0]


def raw_of(donors: list[dict[str, Any]]) -> dict[str, Any]:
    return {"client": {"domain": CLIENT, "donors": donors}, "competitors": []}


def run_one(donors: list[dict[str, Any]]) -> Any:
    run = new_session(Book(FakeClock(C0), threads=1), [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        return call_with_timeout(run.session.join, "join()", timeout=120.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)


def genuine_row_of(donor_row: dict[str, Any]) -> dict[str, Any]:
    only = dict(rows(run_one([donor_row]))[0])
    assert only["outcome"] == "read_whole", only["outcome"]
    return only


class Sample:
    """A real run of `count` eligible donors of one subject, and what is needed to forge rows for its candidates."""

    def __init__(self, count: int, prefix: str) -> None:
        self.donors = eligible_donors(prefix, count)
        self.result = run_one(self.donors)
        self.raw = raw_of(self.donors)
        self.order = fakes.ref_order(CLIENT, self.donors)  # donor indices in rank order
        self.by_rank = {field(r, "rank"): r for r in rows(self.result)}
        assert admitted(self.result, self.raw) and len(self.by_rank) == 12, len(self.by_rank)

    def key(self, rank: int) -> tuple[str, str]:
        return CLIENT, self.donors[self.order[rank]]["root_name_source"]

    def read(self, rank: int) -> dict[str, Any]:
        """A genuine read row for the candidate at `rank` (never selected by the run when rank >= 12)."""
        found = genuine_row_of(self.donors[self.order[rank]])
        found.update(j=0, subject=CLIENT, rank=rank, donor_index=self.order[rank],
                     donor_domain=self.donors[self.order[rank]]["root_name_source"])
        return found

    def diagnostic(self, rank: int, outcome: str = "not_attempted:host_cap") -> dict[str, Any]:
        index = self.order[rank]
        return {"j": 0, "subject": CLIENT, "donor_index": index, "rank": rank,
                "donor_domain": self.donors[index]["root_name_source"], "outcome": outcome, "attempted": False,
                "nodes": []}

    def with_rows(self, *extra: dict[str, Any], drop_rank: int | None = None) -> Any:
        found = [copy.deepcopy(dict(r)) for r in rows(self.result) if field(r, "rank") != drop_rank]
        for item in extra:
            found.append({**copy.deepcopy(item), "id": f"r{len(found) + 1:03d}"})
        return dataclasses.replace(self.result, rows=found)


@pytest.fixture(scope="module")
def thirteen() -> Sample:
    return Sample(13, "prefix-a")


@pytest.fixture(scope="module")
def fifteen() -> Sample:
    return Sample(15, "prefix-b")


def test_the_genuine_twelve_stay_admitted(thirteen: Sample) -> None:
    """Control."""
    mapping = admitted(thirteen.result, thirteen.raw)
    assert len(mapping) == 12 and thirteen.key(12) not in mapping


def test_a_host_cap_diagnostic_of_a_shared_host_with_per_host_attempts_admits_the_replacement_read() -> None:
    """Positive control (contract 13.1 correction): the capped candidate's host already has per_host attempted rows
    earlier in the walk, so the host_cap row extends the limit and the promoted rank-12 read is admitted."""
    from linkscope.pipeline.donor_read_plan import POLICY

    sample = _host_capped()
    capped = [r for r in rows(sample["result"]) if field(r, "outcome") == "not_attempted:host_cap"]
    host = capped[0]["donor_domain"]
    earlier = [r for r in rows(sample["result"]) if field(r, "outcome") == "read_whole"
               and field(r, "rank") < field(capped[0], "rank")
               and str(field(r, "donor_domain")).startswith("shared-")]
    assert len(earlier) == POLICY["per_host"], (host, len(earlier))
    assert sample["replacement"] in admitted(sample["result"], sample["raw"])


def test_a_bare_host_cap_diagnostic_on_a_distinct_host_extends_nothing(thirteen: Sample) -> None:
    """Refusal (contract 13.1 correction): rank 3 'host-capped' although its host has no attempted rows is a
    self-supporting claim, so the rank-12 read stays outside the quota and only the 11 other reads are admitted."""
    result = thirteen.with_rows(thirteen.diagnostic(3), thirteen.read(12), drop_rank=3)
    mapping = admitted(result, thirteen.raw)
    assert thirteen.key(12) not in mapping and thirteen.key(3) not in mapping and len(mapping) == 11, len(mapping)


# ---- duplicate claims add no capacity -----------------------------------------------------------------------------


def test_a_duplicate_diagnostic_over_an_attempted_rank_adds_no_capacity(thirteen: Sample) -> None:
    """Root's recipe 1: a closed host_cap diagnostic that duplicates the attempted rank-0 row made room for rank 12."""
    duplicate = thirteen.diagnostic(0)
    result = thirteen.with_rows(duplicate, thirteen.read(12))
    assert thirteen.key(12) not in admitted(result, thirteen.raw)


def test_two_diagnostics_for_one_candidate_add_no_capacity(thirteen: Sample) -> None:
    """The same candidate under two row ids (and two reasons): neither counts, so rank 12 is still past the quota."""
    result = thirteen.with_rows(thirteen.diagnostic(3), thirteen.diagnostic(3, "not_attempted:run_reserve"),
                                thirteen.read(12), drop_rank=3)
    assert thirteen.key(12) not in admitted(result, thirteen.raw)


def test_a_duplicated_bound_diagnostic_of_a_real_host_cap_adds_no_capacity() -> None:
    sample = _host_capped()
    capped = [r for r in rows(sample["result"]) if field(r, "outcome") == "not_attempted:host_cap"]
    twin = {**copy.deepcopy(dict(capped[0])), "id": f"r{len(rows(sample['result'])) + 1:03d}"}
    result = dataclasses.replace(sample["result"], rows=[*copy.deepcopy([dict(r) for r in rows(sample["result"])]),
                                                         twin])
    assert sample["replacement"] not in admitted(result, sample["raw"])


# ---- a diagnostic outside the reachable prefix extends nothing -------------------------------------------------------


def test_a_diagnostic_after_an_unselected_read_cannot_bootstrap_it(fifteen: Sample) -> None:
    """Root's recipe 2: a valid host_cap diagnostic for rank 13 beside a forged rank-12 read."""
    result = fifteen.with_rows(fifteen.diagnostic(13), fifteen.read(12))
    mapping = admitted(result, fifteen.raw)
    assert fifteen.key(12) not in mapping and len(mapping) == 12, len(mapping)


@pytest.mark.parametrize("ranks", [(13, 14), (14,)], ids=["13-14", "14"])
def test_diagnostics_beyond_the_prefix_add_no_capacity_whatever_their_number(fifteen: Sample,
                                                                             ranks: tuple[int, ...]) -> None:
    extra = [fifteen.diagnostic(rank) for rank in ranks]
    result = fifteen.with_rows(*extra, fifteen.read(12))
    assert fifteen.key(12) not in admitted(result, fifteen.raw)


def test_a_diagnostic_cannot_bootstrap_its_own_rank(thirteen: Sample) -> None:
    """A rank-12 diagnostic next to a rank-12 read: one candidate, two claims (control: already refused)."""
    result = thirteen.with_rows(thirteen.diagnostic(12), thirteen.read(12))
    assert thirteen.key(12) not in admitted(result, thirteen.raw)


def test_a_diagnostic_at_the_end_of_the_quota_extends_nothing_for_the_next_read(fifteen: Sample) -> None:
    """Twelve reads fill the quota; a diagnostic for rank 12 (nothing is popped after the quota is served) must not
    admit a read of rank 13 (control: refused already by the plain limit)."""
    result = fifteen.with_rows(fifteen.diagnostic(12), fifteen.read(13))
    assert fifteen.key(13) not in admitted(result, fifteen.raw)


# ---- the positive controls ------------------------------------------------------------------------------------------


def _host_capped() -> dict[str, Any]:
    """Three eligible donors on one host (the per-host cap is 2), ten on their own: a real rank-12 replacement."""
    donors = [*eligible_donors("solo", 10),
              *[donor("shared-host.example", f"/p{i}", root=f"shared-{i}.example") for i in range(3)]]
    result = run_one(donors)
    capped = [r for r in rows(result) if field(r, "outcome") == "not_attempted:host_cap"]
    assert len(capped) == 1, [field(r, "outcome") for r in rows(result)]
    last = max((r for r in rows(result) if field(r, "outcome") == "read_whole"), key=lambda r: field(r, "rank"))
    assert field(last, "rank") == 12, "the cap did not promote the 13th candidate"
    return {"result": result, "raw": raw_of(donors), "replacement": (CLIENT, field(last, "donor_domain"))}


def test_a_real_host_cap_replacement_admits_every_read_row() -> None:
    sample = _host_capped()
    read = [r for r in rows(sample["result"]) if field(r, "outcome") == "read_whole"]
    mapping = admitted(sample["result"], sample["raw"])
    assert len(read) == 12 and set(mapping) == {(CLIENT, field(r, "donor_domain")) for r in read}
    assert sample["replacement"] in mapping


def test_three_subjects_with_one_host_cap_keep_37_rows_36_admitted_and_39_classified() -> None:
    """Root's independent positive control: A has 13 eligible donors (three on one host), B and C have 12 each, and
    C carries two spam donors: 37 rows, 36 admitted donors (one is the genuine rank-12 replacement), 39 donors."""
    from linkscope.modules.classify import classify

    a = [*eligible_donors("trio-a", 10), *[donor("trio-shared.example", f"/p{i}", root=f"trio-s{i}.example")
                                           for i in range(3)]]
    b = eligible_donors("trio-b", 12)
    c = [*eligible_donors("trio-c", 12), donor("trio-spam-0.example", "/s", is_spam=True),
         donor("trio-spam-1.example", "/s", is_spam=True)]
    domains = [CLIENT, "rival-one.example", "rival-two.example"]
    book = Book(FakeClock(C0), threads=1)
    for subject, donors in zip(domains, [a, b, c]):  # every page links to its own subject
        for row in donors:
            book.pages[row["url_from"]] = fakes.Page(body=fakes.html(fakes.comment(f"https://{subject}/services")))
    result, _run = run_wave(book, list(zip(domains, [a, b, c])))
    raw = {"client": {"domain": domains[0], "donors": a},
           "competitors": [{"domain": domains[1], "donors": b}, {"domain": domains[2], "donors": c}]}
    assert len(rows(result)) == 37, len(rows(result))
    assert sum(field(r, "outcome") == "not_attempted:host_cap" for r in rows(result)) == 1
    mapping = admitted(result, raw)
    assert len(mapping) == 36, len(mapping)
    replaced = [r for r in rows(result) if field(r, "rank") == 12 and field(r, "subject") == CLIENT]
    assert len(replaced) == 1 and (CLIENT, field(replaced[0], "donor_domain")) in mapping
    classified = classify(raw, run_id="prefix-control", produced_at="2026-10-04T00:00:00Z", page_evidence=mapping)
    assert len(classified["donors"]) == 39, len(classified["donors"])
