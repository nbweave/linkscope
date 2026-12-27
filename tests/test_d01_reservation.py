"""D01 reservation regressions. Predictions are documented, not test results.

All aggregates enter through production backlink_stats with a fake transport;
no assertion derives its expected amount from an implementation helper.
"""

from datetime import date

import pytest

from linkscope.sources.ahrefs import AhrefsSource, COST_KEY_REFDOMAINS_EXACT
from tests.offline_ahrefs import DUMMY_API_KEY, TransportResponse, block_sockets

DAY = date(2026, 9, 13)
A, B = "a.example", "b.example"


class AggregateTransport:
    def __init__(self):
        self.totals = {A: 4, B: 3}
        self.calls = []

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        del method, headers, timeout
        params = dict(params or {})
        self.calls.append((path, params))
        assert path.endswith("backlinks-stats"), "admission must not enumerate"
        return TransportResponse(
            status_code=200, headers={}, url=path,
            body={"metrics": {"live": 20, "live_refdomains": self.totals[params["target"]]}},
        )


@pytest.fixture(autouse=True)
def no_network():
    with block_sockets():
        yield


@pytest.fixture
def rig():
    transport = AggregateTransport()
    source = AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, today=DAY,
        retries=0, exact_nonspam_row_budget=10,
    )
    return source, transport


def observe(source, transport, host, total):
    transport.totals[host] = total
    return source.backlink_stats(host, today=DAY)


def test_growing_admitted_host_cannot_hide_five_rows(rig):
    """BASELINE FAIL: the host shortcut leaves reserved=4 after A becomes 9."""
    source, transport = rig
    observe(source, transport, A, 4)
    assert source.admit_exact_nonspam_cohort([A])
    observe(source, transport, A, 9)
    assert source.admit_exact_nonspam_cohort([A])
    assert source._exact_nonspam_rows_reserved == 9
    observe(source, transport, B, 6)
    assert not source.admit_exact_nonspam_cohort([B])
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {A}


def test_other_host_admission_rechecks_a_refreshed_member(rig):
    """BASELINE FAIL: B is admitted against A's obsolete reservation."""
    source, transport = rig
    observe(source, transport, A, 4)
    assert source.admit_exact_nonspam_cohort([A])
    observe(source, transport, A, 9)
    observe(source, transport, B, 6)
    assert not source.admit_exact_nonspam_cohort([B])
    assert source._admitted_exact_nonspam_hosts == {A}


def test_overlapping_and_duplicate_cohorts_only_reserve_new_members(rig):
    """BASELINE FAIL: A is counted again and 4+4+3 is refused at budget 10."""
    source, transport = rig
    observe(source, transport, A, 4)
    observe(source, transport, B, 3)
    assert source.admit_exact_nonspam_cohort([A])
    assert source.admit_exact_nonspam_cohort([A, B, "https://www.A.example/x", B])
    assert source._exact_nonspam_rows_reserved == 7
    assert source.admit_exact_nonspam_cohort([B, A])
    assert source._exact_nonspam_rows_reserved == 7
    assert not any(row.endpoint == COST_KEY_REFDOMAINS_EXACT for row in source.ledger)


def test_shrink_does_not_refund_previously_reserved_work(rig):
    """PRESERVE: lowering a population is not fresh paid authority for B."""
    source, transport = rig
    observe(source, transport, A, 9)
    assert source.admit_exact_nonspam_cohort([A])
    observe(source, transport, A, 4)
    assert source.admit_exact_nonspam_cohort([A])
    assert source._exact_nonspam_rows_reserved == 9
    observe(source, transport, B, 2)
    assert not source.admit_exact_nonspam_cohort([B])


@pytest.mark.parametrize("total, admitted", [(9, True), (10, True), (11, False)])
def test_exact_budget_boundary_is_atomic(rig, total, admitted):
    """PRESERVE: below/equal fit; above refuses once and never partially reserves."""
    source, transport = rig
    observe(source, transport, A, total)
    assert source.admit_exact_nonspam_cohort([A]) is admitted
    assert source._exact_nonspam_rows_reserved == (total if admitted else 0)
    if not admitted:
        assert not source.admit_exact_nonspam_cohort([A])
        refusals = [row for row in source.ledger if row.endpoint == COST_KEY_REFDOMAINS_EXACT]
        assert len(refusals) == 1
        assert refusals[0].failed and refusals[0].measured_units == 0


def test_run_sticky_refusal_voids_inflight_direct_api_enumeration():
    """In-flight direct-API enumeration is voided by run-sticky refusal.

    Documented behavior in _exact_run.current_work: a run-sticky refusal
    intentionally voids in-flight direct-API enumerations. collect() is
    unaffected because admission is atomic.
    """
    refdomains_called = []

    class EnumeratingTransport:
        def __init__(self):
            self.calls = []

        def request(self, method, path, *, params=None, headers=None, timeout=None):
            del method, headers, timeout
            params = dict(params or {})
            self.calls.append((path, params))
            if path.endswith("backlinks-stats"):
                return TransportResponse(
                    status_code=200, headers={}, url=path,
                    body={"metrics": {"live": 20, "live_refdomains": 4}},
                )
            if path.endswith("refdomains"):
                refdomains_called.append(params["target"])
                # While this direct-API enumeration is in flight, an aggregate refusal occurs
                source._record_exact_nonspam_budget_refusal()
                return TransportResponse(
                    status_code=200, headers={}, url=path,
                    body={"refdomains": [{"domain": "spam1.example"}]},
                )
            raise AssertionError(f"unexpected path: {path}")

    transport = EnumeratingTransport()
    source = AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, today=DAY,
        retries=0, exact_nonspam_row_budget=10,
    )
    # Establish aggregate evidence for host A
    source.backlink_stats(A, today=DAY)

    # In-flight enumeration starts; transport triggers refusal mid-flight; current_work voids it
    result = source.exact_non_spam_refdomains(A, today=DAY)
    assert result is None
    assert refdomains_called == [A]
    assert source._exact_nonspam_budget_refused is True

    # Subsequent direct reads also return None because refusal is run-sticky
    assert source.exact_non_spam_refdomains(A, today=DAY) is None
