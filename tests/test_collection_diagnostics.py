"""Prospective diagnostics only: synthetic requests, no historical-cause claim."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from linkscope.launch._session_source import SessionSource
from linkscope.pipeline import _collection_evidence as diagnostics
from linkscope.pipeline.diagnostics import DiagnosticCollector
from linkscope.pipeline.logging import RunLog
from linkscope.pipeline.steps import run_collect
from linkscope.sources.ahrefs import HttpResponse, PATHS
from tests.offline_ahrefs import DUMMY_API_KEY
from tests.test_d01_lifecycle import CLIENT, RIVALS, METRIC, settings, source_for
from tests.test_exact_nonspam_bounded_cohort import PopulationTransport

HOSTS = (CLIENT, *RIVALS)


def execute(tmp_path, source, *, form=None, domain=CLIENT, run_id="collection-one"):
    return run_collect(domain=domain, competitors=RIVALS,
                       cfg=SimpleNamespace(collect_mapping=lambda: settings() if form is None else form),
                       source=source, dest=tmp_path / "raw.json", run_id=run_id,
                       log=RunLog(run_id), collector=DiagnosticCollector())


def read(tmp_path):
    return json.loads((tmp_path / diagnostics.NAME).read_text())


@pytest.mark.parametrize("case,reason", [
    ("row", "row_budget_exhausted"), ("unit", "observed_units_exceeded"),
    ("http", "http_refused"), ("invalid", "invalid_page"),
])
def test_distinct_refusals_survive_raw_diagnostic_coalescing(tmp_path, case, reason):
    transport = PopulationTransport(spam=(2, 587, 1093, 25025) if case == "row" else (2, 2, 2, 2))
    if case == "unit":
        transport.scripts[RIVALS[0]] = [HttpResponse(200, headers={"x-api-units-cost-total-actual": "20401"}, body={"refdomains": []})]
    if case in {"http", "invalid"}:
        for host in HOSTS:
            transport.scripts[host] = [HttpResponse(404, body={"error": "PRIVATE_SENTINEL"}) if case == "http" else HttpResponse(200, body={"refdomains": None})]
    source = source_for(transport, budget=10000)
    raw, error = execute(tmp_path, source)
    assert raw is not None and error is None
    record = read(tmp_path)
    assert reason in {row["reason"] for row in record["exact"]["reasons"]}
    assert record["subjects"] == list(HOSTS)
    assert record["raw_sha256"] == hashlib.sha256((tmp_path / "raw.json").read_bytes()).hexdigest()
    assert record["collection_run_id"] == raw["run_id"] == "collection-one"
    assert record["recorded_totals"]["measured_units"] == source.measured_units
    assert record["ledger_entries"] == len(source.ledger)
    assert source.requested_rows == sum(entry.requested_rows for entry in source.ledger)
    if case in {"row", "unit"}:
        assert record["exact"]["reader_results"][CLIENT] == 2551
        assert record["published_exact"][CLIENT] is None
        assert all(METRIC not in profile["metrics"] for profile in [raw["client"], *raw["competitors"]])
        assert record["exact"]["budget_refused"] is True
        requested = sum(row["limit"] for row in transport.attempts)
        assert requested == (10000 if case == "row" else 501)
    if case == "http":
        assert len(transport.attempts) == 4
        assert {row["http_status"] for row in record["exact"]["reasons"]} == {404}
        assert any(row["failed"] and row["status_code"] == 404 for row in record["ledger"])
    assert "PRIVATE_SENTINEL" not in (tmp_path / diagnostics.NAME).read_text()
    assert (tmp_path / diagnostics.NAME).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("wrapped", [False, True])
def test_measured_zero_and_normal_success_are_not_missing(tmp_path, wrapped):
    transport = PopulationTransport(spam=(2553, 0, 0, 0))
    source = source_for(transport, budget=10000)
    owned = SessionSource(source, DUMMY_API_KEY) if wrapped else source
    raw, error = execute(tmp_path, owned)
    assert error is None and raw["client"]["metrics"][METRIC]["value"] == 0
    record = read(tmp_path)
    assert record["exact"]["reader_results"][CLIENT] == 0
    assert record["published_exact"][CLIENT] == 0
    assert record["exact"]["reasons"] == []
    assert not record["exact"]["budget_refused"]
    assert len(transport.attempts) == 15


def test_reused_source_preflight_failure_does_not_relabel_prior_state(tmp_path):
    source = source_for(PopulationTransport(spam=(2553, 587, 1093, 25025)), budget=10000)
    execute(tmp_path, source)
    assert read(tmp_path)["exact"]["budget_refused"]
    owned = SessionSource(source, DUMMY_API_KEY)
    raw, error = execute(tmp_path, owned, form=settings(remaining_units=0), run_id="collection-two")
    assert raw is None and error
    record = read(tmp_path)
    assert record["collection_run_id"] == "collection-two"
    assert record["exact"] is None and record["raw_sha256"] is None
    assert record["preflight"]["allowed"] is False


def test_exception_and_diagnostic_write_failure_preserve_primary_failure(tmp_path, monkeypatch):
    from linkscope.pipeline import steps

    class OriginalFailure(Exception):
        pass

    def fail(*args, **kwargs):
        raise OriginalFailure("original")

    monkeypatch.setattr(steps, "collect", fail)
    monkeypatch.setattr(diagnostics.tempfile, "NamedTemporaryFile", lambda **kw: (_ for _ in ()).throw(OSError("no write")))
    old = tmp_path / diagnostics.NAME
    old.write_text("stale")
    with pytest.raises(OriginalFailure, match="original"):
        execute(tmp_path, SimpleNamespace(ledger=[]))
    assert not old.exists()
    assert not list(tmp_path.glob(".collection-diagnostics-*"))


def test_typed_projection_is_bounded_and_excludes_untrusted_text(tmp_path):
    sentinel = "Bearer SYNTHETIC_PRIVATE_SENTINEL"
    raw = tmp_path / "raw.json"
    raw.write_text("{}")
    rows = [dict(endpoint=sentinel, requested_rows=1, measured_units=2, headers={"Authorization": sentinel},
                 error=sentinel, params={"key": sentinel}, status_code=404, failed=True)] * 1000
    result = SimpleNamespace(document=None, call_log=[dict(kind="preflight", allowed=False, reason=sentinel, message=sentinel)])
    diagnostics.persist(dest=raw, run_id="run", domain=CLIENT, competitors=RIVALS,
                        source=None, before={}, telemetry=rows, result=result)
    record = read(tmp_path)
    assert record["ledger_entries"] == 1000 and record["ledger_omitted"] == 744
    assert len(record["ledger"]) == 256
    assert record["recorded_totals"]["measured_units"] == 2000
    assert record["preflight"]["reason"] == "unknown"
    assert sentinel not in (tmp_path / diagnostics.NAME).read_text()
    assert (tmp_path / diagnostics.NAME).stat().st_size < 160000


def test_http_and_observed_overrun_coexist(tmp_path):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(400, headers={"x-api-units-cost-total-actual": "20401"}, body={"error": "private"})]
    source = source_for(transport, budget=10000)
    execute(tmp_path, source)
    record = read(tmp_path)
    assert "observed_units_exceeded" in {row["reason"] for row in record["exact"]["reasons"]}
    assert any(row["status_code"] == 400 for row in record["ledger"])
    assert len(transport.attempts) == 1


@pytest.mark.parametrize("legacy_missing", [False, True])
def test_actual_pipeline_continuation_preserves_collection_companion(tmp_path, legacy_missing):
    from tests.test_pipeline import _run

    first = _run(tmp_path, stop_after="collect", run_id="original")
    assert first.error is None
    path = tmp_path / diagnostics.NAME
    old_bytes, old_mtime = path.read_bytes(), path.stat().st_mtime_ns
    assert read(tmp_path)["collection_run_id"] == "original"
    if legacy_missing:
        path.unlink()
    second = _run(tmp_path, stop_after="classify", run_id="continuation")
    assert "collect" not in second.ran and "classify" in second.ran
    assert second.error is None
    if legacy_missing:
        assert not path.exists()  # no reconstruction from historical raw
    else:
        assert path.read_bytes() == old_bytes and path.stat().st_mtime_ns == old_mtime


def test_unit_floor_refusal_does_not_claim_exhausted_rows(tmp_path):
    transport = PopulationTransport((25025, 0, 0, 0), (1, 0, 0, 0))
    source = source_for(transport, budget=300)
    # Existing late-bound preflight reserve seam: admit 500 units, spend one
    # full 250-row page, leave 50 rows but no units for the required empty proof.
    original = source._prepare_exact_nonspam_preflight

    def prepare(**kwargs):
        finish = original(**{**kwargs, "units": 500})
        return finish

    source._prepare_exact_nonspam_preflight = prepare
    execute(tmp_path, source)
    record = read(tmp_path)
    reasons = {row["reason"] for row in record["exact"]["reasons"]}
    assert "unit_budget_exhausted" in reasons and "row_budget_exhausted" not in reasons
    assert record["exact"]["attempted_rows"] == 250 < record["exact"]["row_budget"]
    assert len(transport.attempts) == 1


def test_missing_aggregate_is_distinct_and_adds_no_exact_request(tmp_path):
    transport = PopulationTransport()
    request = transport.request

    def incomplete(method, path, *, params=None, **kwargs):
        if path == PATHS["backlinks-stats"]:
            return HttpResponse(200, body={"metrics": {"live_refdomains": transport.totals[params["target"]]}})
        return request(method, path, params=params, **kwargs)

    transport.request = incomplete
    execute(tmp_path, source_for(transport, budget=10000))
    assert not transport.attempts
    assert "aggregate_unavailable" in {row["reason"] for row in read(tmp_path)["exact"]["reasons"]}
