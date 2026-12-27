# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 v2, section 8 (classification effects and donor-reads.json v1)
and the section 9 bullet "Classification".

Written from the contract text before the code exists. Pages are read for real (linkscope.pagereads.dom_reading through
DonorReadSession, fake transport, fake clock, one-thread executor); the admitted mapping goes through
run_classify(admitted_page_evidence=...), and classify(page_evidence=...) is pinned with a hand-built 8.1 item too.

Assumptions beyond the contract's names (listed in the report), besides donor_read_session_fakes' docstring:
- linkscope.pipeline.donor_reads_record.admitted_page_evidence(result, raw) -> (mapping, dropped) is the 8.1 mapping
  {(subject_domain, donor_domain): [item, ...]} built from a DonorReadResult for the raw document classify consumes,
  and the number of keys dropped because the baseline classify does not build their donor;
- linkscope.pipeline.donor_reads_record.build_document(result, *, run_id, started_unix, raw_bytes, baseline,
  classified, discarded=None) -> the donor-reads.json v1 document (a dict); with discarded="<reason>" it is the
  discarded document;
- in that document, "status", "rows" (each row's values include its rNNN id, subject, donor domain and outcome),
  "subjects" (per subject: "eligible", "selected", "attempted", "outcomes" {outcome: count} and "not_selected"
  {reason: count}; a list in j order or a mapping keyed by domain) and "effects" (one entry per changed donor that
  names the donor, the baseline and the new primary) are keys; every other 8.3 field is found by its value;
- a result row's "donor_domain" is the raw root_name_source or classify's resolution of it.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    Page,
    comment,
    field,
    html,
    plan,
    record_module,
    rows,
    run_wave,
    strings,
)

pytest.importorskip("html5lib")  # the content-evidence group; no import node names it (the 2.5 guard)

CLIENT, RIVAL = "client.example", "rival.example"
PRODUCED = "2026-10-04T00:00:00+00:00"
RUN_ID = "ldr-falsifier"
MARKER = "QZXJ-PAGE-BYTES-MARKER"
FILLER = "<p>" + "Words about the city and its history. " * 8 + "</p>"
ARTICLE_LD = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Article"}</script>'
PROFILE_LD = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "ProfilePage"}</script>'
ROW_ID = re.compile(r"^r\d{3}$")


def link(subject: str, path: str = "/services") -> str:
    return f"https://{subject}{path}"


def page(body: str, head: str = "") -> bytes:
    return html(body + f"<p>{MARKER}</p>", head=head)


BODIES = {
    "a": page(comment(link(CLIENT))),  # whole DOM, comment -> crowd (node preorder 5)
    "b": page(comment(link(CLIENT)) + f'<p><a href="https://{CLIENT}/?q=1">q</a></p>'),  # partial
    "c": page("<p>nothing about anyone</p>"),  # no subject link
    "d": html(f'<div class="entry-content">{FILLER}<p>see <a href="{link(CLIENT)}">them</a> here.</p>{FILLER}'
              f'<p>{MARKER}</p></div>', head=ARTICLE_LD),  # whole DOM, articles (preorder 7)
    "e": page(f'<div class="profile"><p>Our profile <a href="{link(CLIENT)}">site</a></p></div>', head=PROFILE_LD),
    "f": page(f'<div class="comment sidebar"><p>see <a href="{link(CLIENT)}">them</a></p></div>'),  # unknown
    "g": page(comment(link(CLIENT)), head=f'<base href="https://www.{CLIENT}/x/">'),  # non_admissible
    "j": page(comment(link(CLIENT))),  # whole, but the baseline does not build this donor
    "k": page(comment(link(RIVAL, "/x"))),  # the rival's whole comment
    "l": page(comment(link(CLIENT))),  # a client link on a rival's donor: no subject link for the rival
}
PREORDER = {"a": 5, "d": 7, "e": 6, "k": 5}
EXPECTED = {"a": ("crowd", ["location:comment"]), "d": ("articles", ["location:editorial", "page:corroborated"]),
            "e": ("submits", ["location:profile", "page:corroborated"]), "k": ("crowd", ["location:comment"])}


def raw_donor(name: str, **extra: Any) -> dict[str, Any]:
    host = f"donor-{name}.example"
    row = {"url_from": f"https://{host}/post", "root_name_source": host, "is_content": False, "link_type": "text",
           "is_dofollow": True, "is_spam": False, "domain_rating_source": 20}
    row.update(extra)
    return row


def raw_document(client: list[dict[str, Any]], rival: list[dict[str, Any]]) -> dict[str, Any]:
    return {"run_id": RUN_ID, "client": {"domain": CLIENT, "donors": client},
            "competitors": [{"domain": RIVAL, "donors": rival}]}


def full_raw() -> dict[str, Any]:
    client = [raw_donor("a", url_from="https://www.donor-a.example/post", root_name_source="www.donor-a.example"),
              *(raw_donor(n) for n in "bcdefgh"), raw_donor("i", is_spam=True), raw_donor("j", is_lost=True)]
    return raw_document(client, [raw_donor("k"), raw_donor("l")])


def not_admitted_raw() -> dict[str, Any]:
    return raw_document([*(raw_donor(n) for n in "bcfgh"), raw_donor("i", is_spam=True)], [raw_donor("l")])


def book_for(raw: Mapping[str, Any]) -> Book:
    book = Book(FakeClock())
    book.passthrough = True
    for subject in [raw["client"], *raw["competitors"]]:
        for donor in subject["donors"]:
            name = donor["root_name_source"].split("donor-")[1].split(".")[0]
            if name == "h":
                book.pages[donor["url_from"]] = Page(answer={"outcome": "http_status", "status": 404})
            elif name in BODIES:
                book.pages[donor["url_from"]] = Page(body=BODIES[name])
    return book


def read_wave(raw: Mapping[str, Any]) -> tuple[Any, Book]:
    book = book_for(raw)
    subjects = [(raw["client"]["domain"], raw["client"]["donors"]),
                *((c["domain"], c["donors"]) for c in raw["competitors"])]
    result, _run = run_wave(book, subjects)
    return result, book


def classify_to(tmp: Path, raw: Mapping[str, Any], name: str, monkeypatch: pytest.MonkeyPatch,
                **extra: Any) -> tuple[bytes, dict[str, Any]]:
    from linkscope.modules import classify as classify_module
    from linkscope.pipeline.diagnostics import DiagnosticCollector
    from linkscope.pipeline.logging import RunLog
    from linkscope.pipeline.settings import parse_pipeline_settings
    from linkscope.pipeline.steps import run_classify

    monkeypatch.setattr(classify_module, "_now", lambda: PRODUCED)
    dest = tmp / f"{name}.json"
    document = run_classify(raw=raw, cfg=parse_pipeline_settings({"geo": "tier1", "vertical": "standard"}), dest=dest,
                            run_id=RUN_ID, log=RunLog(RUN_ID), collector=DiagnosticCollector(), **extra)
    return dest.read_bytes(), document


def donors_by_key(document: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(d["subject_domain"], d["donor_domain"]): d for d in document["donors"]}


def row_for(result: Any, name: str) -> Any:
    found = [r for r in rows(result) if str(field(r, "donor_domain")).endswith(f"donor-{name}.example")]
    assert len(found) == 1, (name, found)
    return found[0]


def expected_item(result: Any, name: str) -> dict[str, Any]:
    body = BODIES[name]
    capture = hashlib.sha256(body).hexdigest()
    category, basis = EXPECTED[name]
    row_id = field(row_for(result, name), "id")
    assert ROW_ID.match(row_id), row_id
    return {"category": category, "scope": "whole",
            "evidence": [*basis, "page_read:whole_dom", "page_tree:dom", "page_source:live_read", "page_link:dom",
                         f"page_row:{row_id}", f"page_node:dom1:{capture}:{PREORDER[name]}",
                         f"page_capture:{capture}"]}


SHARES = {"OTHER_SHARE_ABOVE_THRESHOLD": "other_share", "LOW_CLASSIFICATION_COVERAGE": "coverage"}


def same_frame(base: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    """Everything but the donors and the diagnostics equal; every diagnostic but the shares of primaries (which may
    change with a primary) equal; each share keeps its denominator, the number of donors."""
    keep = ("donors", "diagnostics")
    assert {k: v for k, v in new.items() if k not in keep} == {k: v for k, v in base.items() if k not in keep}
    assert [d for d in new["diagnostics"] if d.get("code") not in SHARES] == \
        [d for d in base["diagnostics"] if d.get("code") not in SHARES]
    total = len(base["donors"])
    assert len(new["donors"]) == total
    for document in (base, new):
        for item in document["diagnostics"]:
            if item.get("code") in SHARES:
                found = re.search(rf"{SHARES[item['code']]}=([0-9.]+)", item["detail"])
                share = float(found.group(1)) if found else 0.0
                assert abs(share * total - round(share * total)) < 1e-3, (item, total)


def contiguous(evidence: list[str], tokens: list[str]) -> bool:
    return any(evidence[i:i + len(tokens)] == tokens for i in range(len(evidence) - len(tokens) + 1))


@pytest.fixture(scope="module")
def full_wave() -> tuple[Any, Book, dict[str, Any]]:
    raw = full_raw()
    result, book = read_wave(raw)
    return result, book, raw


# ======================================================================================================================
# 8.1 through classify(page_evidence=...) alone: one hand-built item
# ======================================================================================================================


def test_a_whole_dom_comment_item_changes_the_primary_with_review_and_the_exact_tokens() -> None:
    from linkscope.modules.classify import classify

    donor = raw_donor("a")
    base = classify([donor], subject_domain=CLIENT, run_id=RUN_ID, produced_at=PRODUCED)
    sha = "ab" * 32
    item = {"category": "crowd", "scope": "whole",
            "evidence": ["location:comment", "page_read:whole_dom", "page_tree:dom", "page_source:live_read",
                         "page_link:dom", "page_row:r001", f"page_node:dom1:{sha}:5", f"page_capture:{sha}"]}
    after = classify([donor], subject_domain=CLIENT, run_id=RUN_ID, produced_at=PRODUCED,
                     page_evidence={(CLIENT, "donor-a.example"): [item]})
    before_row, after_row = base["donors"][0], after["donors"][0]
    assert before_row["primary_category"] != "crowd"
    assert after_row["primary_category"] == "crowd" and after_row["needs_human_review"] is True
    assert after_row["confidence"] == pytest.approx(0.6)
    assert contiguous(after_row["evidence"], ["page_evidence:whole", *item["evidence"]])
    for key in ("subject_domain", "donor_domain", "is_spam", "placement", "is_sitewide", "pbn_score"):
        assert after_row[key] == before_row[key]
    same_frame(base, after)


# ======================================================================================================================
# 8.1 and 8.2 through the session, the mapping and run_classify
# ======================================================================================================================


def test_the_admitted_mapping_holds_only_whole_dom_readings(full_wave: Any) -> None:
    result, _book, raw = full_wave
    admitted, dropped = record_module().admitted_page_evidence(result, raw)
    assert set(admitted) == {(CLIENT, "donor-a.example"), (CLIENT, "donor-d.example"),
                             (CLIENT, "donor-e.example"), (RIVAL, "donor-k.example")}
    for name, key in (("a", (CLIENT, "donor-a.example")), ("d", (CLIENT, "donor-d.example")),
                      ("e", (CLIENT, "donor-e.example")), ("k", (RIVAL, "donor-k.example"))):
        assert [dict(i) for i in admitted[key]] == [expected_item(result, name)], name
    assert dropped == 1  # donor j: read whole, but classify builds no row for it


def test_whole_dom_readings_change_the_primary_and_nothing_else(full_wave: Any, tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    result, _book, raw = full_wave
    admitted, _dropped = record_module().admitted_page_evidence(result, raw)
    _base_bytes, base = classify_to(tmp_path, raw, "baseline", monkeypatch)
    _new_bytes, new = classify_to(tmp_path, raw, "with-reads", monkeypatch, admitted_page_evidence=admitted)
    before, after = donors_by_key(base), donors_by_key(new)
    assert list(before) == list(after)  # the donor set and order
    changed = {(CLIENT, "donor-a.example"): "crowd", (CLIENT, "donor-d.example"): "articles",
               (CLIENT, "donor-e.example"): "submits", (RIVAL, "donor-k.example"): "crowd"}
    for key, row in after.items():
        assert row["is_spam"] == before[key]["is_spam"]
        if key in changed:
            assert before[key]["primary_category"] != changed[key]
            assert row["primary_category"] == changed[key] and row["needs_human_review"] is True
            assert contiguous(row["evidence"], ["page_evidence:whole", *admitted[key][0]["evidence"]])
        else:
            assert row == before[key], key
    same_frame(base, new)


def test_every_not_admitted_case_leaves_classified_json_byte_identical(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    raw = not_admitted_raw()
    result, _book = read_wave(raw)
    by_name = {name: field(row_for(result, name), "outcome") for name in "bcfgh"}
    assert by_name["b"] == "read_partial" and by_name["c"] == "read_no_subject_link"
    assert by_name["f"] == "read_whole"  # an unknown reading on a whole page: still nothing admitted
    assert by_name["g"] == "non_admissible:base_on_subject" and by_name["h"].startswith("unavailable:")
    assert field(row_for(result, "l"), "outcome") == "read_no_subject_link"
    admitted, dropped = record_module().admitted_page_evidence(result, raw)
    assert admitted == {} and dropped == 0
    base_bytes, _base = classify_to(tmp_path, raw, "baseline", monkeypatch)
    none_bytes, _none = classify_to(tmp_path, raw, "none", monkeypatch, admitted_page_evidence=None)
    empty_bytes, _empty = classify_to(tmp_path, raw, "empty", monkeypatch, admitted_page_evidence=admitted)
    assert none_bytes == base_bytes and empty_bytes == base_bytes


def test_a_donor_resolved_as_classify_resolves_it(full_wave: Any) -> None:
    result, _book, raw = full_wave
    admitted, _dropped = record_module().admitted_page_evidence(result, raw)
    assert (CLIENT, "donor-a.example") in admitted and (CLIENT, "www.donor-a.example") not in admitted


def test_no_output_says_lost(full_wave: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, _book, raw = full_wave
    admitted, _dropped = record_module().admitted_page_evidence(result, raw)
    _bytes, base = classify_to(tmp_path, raw, "baseline", monkeypatch)
    _bytes, new = classify_to(tmp_path, raw, "new", monkeypatch, admitted_page_evidence=admitted)
    document = record_module().build_document(result, run_id=RUN_ID, started_unix=1_790_000_000.0,
                                              raw_bytes=json.dumps(raw).encode(), baseline=base, classified=new)
    outcomes_out = [str(field(r, "outcome")) for r in rows(result)]
    texts = [*outcomes_out, *strings(admitted), *strings(document)]
    assert not [t for t in texts if "lost" in t.lower()]
    new_text = json.dumps(new["donors"]).lower()
    assert new_text.count("lost") == json.dumps(base["donors"]).lower().count("lost")


# ======================================================================================================================
# 8.3 donor-reads.json v1
# ======================================================================================================================


def _values(value: Any) -> list[Any]:
    if isinstance(value, Mapping):
        return [v for item in value.values() for v in _values(item)]
    if isinstance(value, (list, tuple)):
        return [v for item in value for v in _values(item)]
    return [value]


def _subjects(document: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    subjects = document["subjects"]
    if isinstance(subjects, Mapping):
        return dict(subjects)
    return {next(v for v in s.values() if v in (CLIENT, RIVAL)): s for s in subjects}


@pytest.fixture(scope="module")
def record(full_wave: Any, tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], Any, bytes]:
    result, _book, raw = full_wave
    raw_bytes = json.dumps(raw, ensure_ascii=False).encode("utf-8")
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp = tmp_path_factory.mktemp("record")
        admitted, _dropped = record_module().admitted_page_evidence(result, raw)
        _b, base = classify_to(tmp, raw, "baseline", monkeypatch)
        _b, new = classify_to(tmp, raw, "new", monkeypatch, admitted_page_evidence=admitted)
    document = record_module().build_document(result, run_id=RUN_ID, started_unix=1_790_000_000.0,
                                              raw_bytes=raw_bytes, baseline=base, classified=new)
    return document, result, raw_bytes


def test_the_record_has_the_required_fields(record: Any) -> None:
    document, result, raw_bytes = record
    values = _values(document)
    assert document["status"] == "complete"
    for required in ("donor-read-v1", plan().policy_sha256(), RUN_ID, 1_790_000_000.0,
                     hashlib.sha256(raw_bytes).hexdigest(), field(result, "sample_sha256")):
        assert required in values, required
    assert json.loads(json.dumps(document)) == document  # plain JSON
    rows_out = document["rows"]
    assert len(rows_out) == len(rows(result)) > 0
    for row in rows_out:
        row_values = _values(row)
        assert any(isinstance(v, str) and ROW_ID.match(v) for v in row_values), row
        assert any(v in (CLIENT, RIVAL) for v in row_values), row
        assert any(isinstance(v, str) and ":" not in v and v.startswith(("donor-", "www.donor-")) for v in row_values)
        assert any(v == field(r, "outcome") for r in rows(result) for v in row_values)


def test_per_subject_counts_partition_the_subjects_raw_rows(record: Any, full_wave: Any) -> None:
    document, _result, _raw_bytes = record
    raw = full_wave[2]
    sizes = {CLIENT: len(raw["client"]["donors"]), RIVAL: len(raw["competitors"][0]["donors"])}
    subjects = _subjects(document)
    assert set(subjects) == {CLIENT, RIVAL}
    for domain, stats in subjects.items():
        not_selected = dict(stats["not_selected"])
        assert stats["selected"] + sum(not_selected.values()) == sizes[domain], (domain, stats)
        assert sum(dict(stats["outcomes"]).values()) == stats["selected"]
        assert stats["eligible"] == stats["selected"] + not_selected.get("over_quota", 0)
        assert stats["attempted"] <= stats["selected"]
    assert {k: v for k, v in dict(subjects[CLIENT]["not_selected"]).items() if v} == {"spam_or_unknown": 1}


def test_the_effects_name_each_changed_donor(record: Any) -> None:
    document, _result, _raw_bytes = record
    effects = document["effects"]
    assert len(effects) == 4
    named = [_values(e) for e in effects]
    assert any("donor-a.example" in v and "crowd" in v for v in named)
    assert any("donor-d.example" in v and "articles" in v for v in named)


def test_no_page_bytes_are_kept(record: Any) -> None:
    document, result, _raw_bytes = record
    assert MARKER not in json.dumps(document, ensure_ascii=False)
    assert not [t for t in strings(result) if MARKER in t]


def test_a_discarded_record_has_its_reason_the_raw_sha_and_no_rows(full_wave: Any) -> None:
    result, _book, raw = full_wave
    raw_bytes = json.dumps(raw).encode("utf-8")
    document = record_module().build_document(result, run_id=RUN_ID, started_unix=1_790_000_000.0,
                                              raw_bytes=raw_bytes, baseline=None, classified=None,
                                              discarded="raw_mismatch")
    assert document["status"] == "discarded:raw_mismatch"
    assert list(document["rows"]) == []
    assert hashlib.sha256(raw_bytes).hexdigest() in _values(document)
    assert not document.get("effects")


# ======================================================================================================================
# Integration gap (coordinator): the record's window comes from the real result; a row without dom_complete admits
# nothing
# ======================================================================================================================


def _window_wave(reserve: float, dispatch_at: float) -> tuple[Any, Mapping[str, Any]]:
    from tests.donor_read_session_fakes import close, join, new_session, offer, start_and_bind

    raw = raw_document([raw_donor("a")], [raw_donor("k")])
    book = book_for(raw)
    run = new_session(book, [CLIENT, RIVAL], reserve_s=reserve)
    start_and_bind(run)
    book.clock.set(run.deadline.started_at + dispatch_at)
    offer(run, 0, raw["client"]["donors"])
    offer(run, 1, raw["competitors"][0]["donors"])
    result = join(run)
    close(run)
    assert book.entered, "the session dispatched no row"
    return result, raw


@pytest.mark.parametrize(("reserve", "dispatch_at", "stop_at"), [(200.0, 20.0, 100.0), (30.0, 20.0, 110.0)])
def test_the_record_window_is_the_sessions_first_dispatch_stop_at_and_reserve(reserve: float, dispatch_at: float,
                                                                            stop_at: float) -> None:
    result, raw = _window_wave(reserve, dispatch_at)
    assert field(result, "window_start_s") == pytest.approx(dispatch_at)
    assert field(result, "stop_at_s") == pytest.approx(stop_at)  # min(S + 90, deadline_at - R), from the run start
    document = record_module().build_document(result, run_id=RUN_ID, started_unix=1_790_000_000.0,
                                              raw_bytes=json.dumps(raw).encode(), baseline=None, classified=None)
    window = document["window"]
    assert window["S"] == pytest.approx(dispatch_at) and window["S"] == field(result, "window_start_s")
    assert window["stop_at"] == pytest.approx(stop_at) and window["stop_at"] == field(result, "stop_at_s")
    assert window["R"] == reserve


def test_a_read_whole_row_without_dom_complete_admits_nothing() -> None:
    import dataclasses

    result, raw = _window_wave(30.0, 0.0)
    whole = [dict(r) for r in rows(result) if field(r, "outcome") == "read_whole"]
    assert whole, rows(result)
    # the real result (its snapshots and planner order) with only its rows replaced (11.6 validates against them)
    admitted, _dropped = record_module().admitted_page_evidence(dataclasses.replace(result, rows=whole), raw)
    assert admitted, "control: the same rows with dom_complete admit"
    stripped = [{k: v for k, v in r.items() if k != "dom_complete"} for r in whole]
    assert record_module().admitted_page_evidence(dataclasses.replace(result, rows=stripped), raw) == ({}, 0)
