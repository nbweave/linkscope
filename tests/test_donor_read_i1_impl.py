# -*- coding: utf-8 -*-
"""Implementer tests for the I1 donor-read wiring (contract LIVE-DONOR-READS-20261004 s3, s5.5, s6.3, s7, s8).

They pin the I1-owned pieces with synthetic DonorReadResult rows shaped as contract 5.4 states, so they do not
depend on the I2 reader: the admitted mapping and its donor resolution, donor-reads.json, the final match, the
hook's failure handling, the CLI policy check and the launch spec field. Offline only.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from linkscope.launch import runtime, spec
from linkscope.launch.inputs import LaunchError
from linkscope.pipeline import donor_read_hook as hook
from linkscope.pipeline import donor_reads_record as record
from linkscope.pipeline.__main__ import main as pipeline_main
from tests.offline_ahrefs import block_sockets

CLIENT, RIVAL = "client.example", "rival.example"
SHA = "ab" * 32


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def donor(name: str, **extra: Any) -> dict[str, Any]:
    host = f"donor-{name}.example"
    row = {"url_from": f"https://{host}/post", "root_name_source": host, "is_spam": False,
           "is_content": False, "link_type": "text", "is_dofollow": True, "domain_rating_source": 20}
    row.update(extra)
    return row


def raw_document() -> dict[str, Any]:
    client = [donor("a", root_name_source="www.donor-a.example", url_from="https://www.donor-a.example/post"),
              donor("b"), donor("c"), donor("j", is_lost=True)]
    return {"run_id": "r", "client": {"domain": CLIENT, "donors": client},
            "competitors": [{"domain": RIVAL, "donors": [donor("k")]}]}


def node(category: str, basis: list[str], *, verdict: str = "admitted:whole", preorder: int = 5) -> dict[str, Any]:
    return {"node_id": f"dom1:{SHA}:{preorder}", "preorder": preorder, "link_key": "https://client.example/x",
            "reading": category,
            "basis": basis, "verdict": verdict, "scope": verdict.partition(":")[2] or None}


def row(rid: str, subject: str, domain: str, outcome: str = "read_whole", nodes: Any = (), **extra: Any) -> dict:
    return {"id": rid, "subject": subject, "donor_domain": domain, "outcome": outcome, "dom_complete": True,
            "capture_sha256": SHA, "nodes": list(nodes), **extra}


def result(rows: list[dict[str, Any]]) -> SimpleNamespace:
    """A synthetic result bound as contract 11.6 requires: the offered snapshots of raw_document(), each row at its
    donor's planner candidate (j, donor_index, rank) and each node's link on the row's own subject."""
    from linkscope.pipeline.donor_read_hook import canonical_rows
    from linkscope.pagereads.reading_context import context_sha256, reading_context
    from linkscope.pipeline.donor_read_plan import POLICY, eligible_order, policy_sha256, sample_sha256

    raw = raw_document()
    subjects = [(CLIENT, raw["client"]["donors"]), (RIVAL, raw["competitors"][0]["donors"])]
    order = {domain: {c.donor_domain: c for c in eligible_order(domain, j, donors)[0]}
             for j, (domain, donors) in enumerate(subjects)}
    bound = []
    for item in rows:
        chosen = order[item["subject"]][item["donor_domain"]]
        nodes = [{**n, "link_key": f"https://{item['subject']}/x"} for n in item["nodes"]]
        context = reading_context(chosen.url_from, None, item["subject"], None, [])  # no final_key, no charset, no url_to
        bound.append({**item, "j": chosen.j, "donor_index": chosen.index, "rank": chosen.rank, "nodes": nodes,
                      "final_key": None, "charset": None,
                      "context_sha256": context_sha256(item["capture_sha256"], context)})
    return SimpleNamespace(status="complete", rows=bound, subjects={CLIENT: {"eligible": 3}},
                           snapshots=[(domain, tuple(canonical_rows(donors))) for domain, donors in subjects],
                           policy_id=POLICY["policy_id"], policy_sha256=policy_sha256(),
                           sample_sha256=sample_sha256(subjects), totals={"requests": 4, "bytes": 10}, S=1.0, stop_at=91.0, R=30)


COMMENT = ["location:comment"]


def tokens(rid: str, basis: list[str], preorder: int = 5) -> list[str]:
    return [*basis, "page_read:whole_dom", "page_tree:dom", "page_source:live_read", "page_link:dom",
            f"page_row:{rid}", f"page_node:dom1:{SHA}:{preorder}", f"page_capture:{SHA}"]


# ---- 8.1 the admitted mapping ------------------------------------------------------------------------------------

def test_only_whole_dom_admitted_nodes_enter_the_mapping_keyed_as_classify_resolves() -> None:
    rows = [
        row("r001", CLIENT, "www.donor-a.example", nodes=[node("crowd", COMMENT)]),
        row("r002", CLIENT, "donor-b.example", "read_partial", nodes=[node("crowd", COMMENT)]),
        row("r003", CLIENT, "donor-c.example", nodes=[node("crowd", ["location:editorial"])]),  # crowd w/o comment
        row("r004", CLIENT, "donor-j.example", nodes=[node("crowd", COMMENT)]),  # not built by classify
        row("r005", RIVAL, "donor-k.example", nodes=[node("articles", ["location:editorial"], preorder=7)]),
    ]
    mapping, dropped = record.admitted_page_evidence(result(rows), raw_document())
    assert mapping == {
        (CLIENT, "donor-a.example"): [{"category": "crowd", "scope": "whole", "evidence": tokens("r001", COMMENT)}],
        (RIVAL, "donor-k.example"): [{"category": "articles", "scope": "whole",
                                      "evidence": tokens("r005", ["location:editorial"], 7)}],
    }
    assert dropped == 1


@pytest.mark.parametrize("nodes, extra", [
    ([node("crowd", COMMENT, verdict="admitted:partial")], {}),
    ([node("unknown", COMMENT, verdict="unknown_reading")], {}),
    ([node("crowd", COMMENT), node("articles", ["location:editorial"], preorder=9)], {}),  # conflicting
    ([node("crowd", COMMENT)], {"dom_complete": False}),
    ([node("other", COMMENT)], {}),
])
def test_not_admitted_rows_give_no_items(nodes: list[dict[str, Any]], extra: dict[str, Any]) -> None:
    mapping, dropped = record.admitted_page_evidence(
        result([row("r001", CLIENT, "donor-b.example", nodes=nodes, **extra)]), raw_document())
    assert mapping == {} and dropped == 0


# ---- 8.3 / 5.5 the record --------------------------------------------------------------------------------------

def test_the_record_carries_identity_rows_effects_and_no_page_bytes() -> None:
    from linkscope.pipeline.donor_read_plan import policy_sha256

    rows = [row("r001", CLIENT, "donor-b.example", body=b"<html>secret</html>")]
    baseline = {"donors": [{"subject_domain": CLIENT, "donor_domain": "donor-b.example", "primary_category": "other"},
                           {"subject_domain": CLIENT, "donor_domain": "donor-c.example", "primary_category": "other"}]}
    new = {"donors": [{"subject_domain": CLIENT, "donor_domain": "donor-b.example", "primary_category": "crowd",
                       "needs_human_review": True},
                      {"subject_domain": CLIENT, "donor_domain": "donor-c.example", "primary_category": "other"}]}
    raw_bytes = b'{"x": 1}'
    document = record.build_document(result(rows), run_id="run-1", started_unix=17.5, raw_bytes=raw_bytes,
                                     baseline=baseline, classified=new)
    assert document["status"] == "complete" and document["policy_sha256"] == policy_sha256()
    assert document["raw_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
    assert document["run_id"] == "run-1" and document["started_unix"] == 17.5
    assert document["window"] == {"S": 1.0, "stop_at": 91.0, "R": 30}
    assert document["effects"] == [{"subject_domain": CLIENT, "donor_domain": "donor-b.example",
                                     "baseline_primary": "other", "new_primary": "crowd",
                                     "needs_human_review": True}]
    text = json.dumps(document)
    assert "secret" not in text and "lost" not in text.lower()


def test_a_discarded_record_has_no_rows_no_subjects_and_no_effects() -> None:
    document = record.build_document(result([row("r001", CLIENT, "donor-b.example")]), run_id="r",
                                     started_unix=1.0, raw_bytes=b"{}", baseline=None, classified=None,
                                     discarded="snapshot_mismatch")
    assert document["status"] == "discarded:snapshot_mismatch"
    assert document["rows"] == [] and document["subjects"] == {} and document["effects"] == []


# ---- 6.3 the final match ---------------------------------------------------------------------------------------

def _tap(raw: dict[str, Any]) -> hook.ArrivalTap:
    session = SimpleNamespace(bind_wave=lambda domains, abort: (lambda *a: None), discard=lambda reason: None)
    tap = hook.ArrivalTap(session)
    offer = hook.bind(tap, [CLIENT, RIVAL], None)
    for subject in [raw["client"], *raw["competitors"]]:
        offer(subject["domain"], subject["donors"])
    return tap


def test_final_match_accepts_the_offered_raw_and_names_each_mismatch() -> None:
    raw = raw_document()
    data = json.dumps(raw).encode()
    assert record.final_match(_tap(raw), raw, data) is None
    changed = json.loads(data)
    changed["client"]["donors"][0]["x"] = 1
    assert record.final_match(_tap(raw), changed, json.dumps(changed).encode()) == "snapshot_mismatch"
    assert record.final_match(_tap(raw), raw, json.dumps(changed).encode()) == "raw_mismatch"
    partial = _tap(raw)
    del partial.arrivals[1]
    assert record.final_match(partial, raw, data) == "missing_arrival"
    assert record.final_match(_tap(raw), raw, b"not json") == "raw_unreadable"


# ---- 3.2 the hook ----------------------------------------------------------------------------------------------

def test_an_offer_failure_discards_once_through_the_tap() -> None:
    reasons: list[str] = []

    def failing(*args: Any) -> None:
        raise ValueError("boom")

    session = SimpleNamespace(bind_wave=lambda domains, abort: failing, discard=reasons.append)
    tap = hook.ArrivalTap(session)
    offer = hook.bind(tap, [CLIENT], None)
    offer(CLIENT, [donor("a")])
    assert tap.discarded == hook.OFFER_FAILED and reasons == [hook.OFFER_FAILED]
    assert tap.arrivals[0][1] == [json.dumps(donor("a"), sort_keys=True, ensure_ascii=False)]


def test_a_listener_without_discard_never_raises_into_collection() -> None:
    offer = hook.bind(SimpleNamespace(bind_wave=lambda d, a: (lambda *x: 1 / 0)), [CLIENT], None)
    offer(CLIENT, [])  # swallowed


# ---- 7.2 CLI ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("flags", [["--donor-reads=donor-read-v1"], ["--donor-reads-policy-sha256=" + "0" * 64]])
def test_cli_refuses_a_policy_without_its_fingerprint_before_any_source(
    tmp_path: Path, flags: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    code = pipeline_main([f"--domain={CLIENT}", "--competitors=a.example,b.example,c.example",
                          f"--outdir={tmp_path / 'out'}", "--geo=west", "--vertical=white", "--source=ahrefs",
                          *flags])
    capsys.readouterr()
    assert code == 1 and not (tmp_path / "out").exists()


# ---- 7.1 launch spec ---------------------------------------------------------------------------------------------

def _live(**changes: Any) -> dict[str, Any]:
    value = dict(domain=CLIENT, geo="tier1", vertical="standard", source="ahrefs", output="deterministic",
                 competitors=["a.example", "b.example", "c.example"], country_code="US",
                 backlink_sample_limit=100, top_pages_limit=25, organic_keywords_limit=25)
    value.update(changes)
    return value


def test_the_spec_records_only_an_explicit_opt_out_and_rejects_a_non_bool() -> None:
    assert "donor_reads" not in spec.normalize(_live())
    assert "donor_reads" not in spec.normalize(_live(donor_reads=True))
    assert spec.normalize(_live(donor_reads=False))["donor_reads"] is False
    with pytest.raises(LaunchError):
        spec.normalize(_live(donor_reads="yes"))


def test_discovery_preflight_has_no_donor_reads_and_keeps_the_notice(tmp_path: Path) -> None:
    run = spec.save(_live(competitors=[]), tmp_path / "run")
    scope = runtime.preflight(spec.load(run), run, [])
    assert "donor_reads" not in scope and "No site fetches" in scope["notice"]
    args = runtime.pipeline_arguments(spec.load(run), run, [], tmp_path / "out")
    assert not any(item.startswith("--donor-reads") for item in args)
