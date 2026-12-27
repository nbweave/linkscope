"""Independent synthetic collection/identity tests for vendor-classification v1.

The contract, not an implementation, defines these cases. Missing feature or
source modules fail normally; baseline controls remain independently runnable.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from linkscope.modules.classify import resolve_donor_domain
from linkscope.pipeline import runner
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import AhrefsSource, HttpResponse, PATHS
from tests.donor_read_fakes import (
    DAY, POLICY_ID, RecordingTransport, SessionRecord, install_spy_session,
    settings_mapping,
)
from tests.donor_read_session_fakes import Book, FakeClock, Page, comment, html
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets

CLIENT = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")
SUBJECTS = (CLIENT, *RIVALS)
RUN_ID = "synthetic-vendor-host-test"
PROFILE_ID = "vendor-context-v1"
REFUSALS = (ValueError, RuntimeError, TimeoutError)
ABSENT = object()


def owner():
    return importlib.import_module("linkscope.pipeline.vendor_classification")


def profile():
    module = importlib.import_module("linkscope.sources.classification_profiles")
    return module.resolve_classification_profile(PROFILE_ID)


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path: Path, value: Any):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def digest(path: Path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def vendor_rows(subject: str):
    slug = subject.replace(".", "-")
    answer = []
    for kind, path, spam in (
        ("story", "/landing", False), ("talk", "/landing", False),
        ("card", "/unresolved-fixture", False), ("spam", "/landing", True),
        ("dom", "/landing", False),
    ):
        host = f"{kind}-{slug}.example"
        answer.append(dict(
            url_from=f"https://{host}{path}", root_name_source=host,
            is_content=False, link_type="text", is_dofollow=True,
            page_type_source=None, page_category_source=None, powered_by=[],
            is_spam=spam, domain_rating_source=20,
            url_to=f"https://{subject}/services",
            snippet_left="Synthetic editorial discussion about a service.",
            snippet_right="Synthetic reader question and published response.",
        ))
    return answer


class ContextTransport(RecordingTransport):
    """Real Ahrefs parsing/accounting over strictly synthetic provider answers."""

    def __init__(self, *, zero=False, row_changes=None):
        super().__init__()
        self.zero = zero
        self.row_changes = row_changes or {}

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        params = dict(params or {})
        fields = params.get("select", "").split(",")
        if path == PATHS["all-backlinks"] and "root_name_source" in fields:
            with self.lock:
                self.calls.append((path, dict(params)))
            self.log.add("paid", path=path, target=params.get("target"), exact=False)
            rows = [] if self.zero else vendor_rows(params["target"])
            for row in rows:
                for key, value in self.row_changes.items():
                    if value is ABSENT:
                        row.pop(key, None)
                    else:
                        row[key] = value
            return HttpResponse(status_code=200, body={
                "backlinks": [{key: value for key, value in row.items() if key in fields} for row in rows],
            })
        return super().request(method, path, params=params, headers=headers, timeout=timeout)


def source(*, context=True, zero=False, row_changes=None):
    kwargs = {"classification_profile": PROFILE_ID} if context else {}
    return AhrefsSource(
        transport=ContextTransport(zero=zero, row_changes=row_changes), api_key=DUMMY_API_KEY,
        exact_nonspam_row_budget=10, today=DAY, retries=0,
        sleep=lambda _seconds: None, clock=lambda: 0.0, report_budget=290.0,
        **kwargs,
    )


def settings(*, reads=False):
    value = settings_mapping(country_code="AE", preflight_unknown="refuse")
    value["exact_nonspam_row_budget"] = 10
    if reads:
        value["donor_reads"] = POLICY_ID
    return value


def install_dom(monkeypatch):
    """Use the real donor session and DOM reader, with only fetch/executor injected."""
    book = Book(FakeClock(), default_body=html("<p>Synthetic page with no target link.</p>"))
    book.passthrough = True
    for subject in SUBJECTS:
        for row in vendor_rows(subject):
            if row["root_name_source"].startswith("dom-"):
                book.pages[row["url_from"]] = Page(body=html(comment(row["url_to"])))
    record = SessionRecord()
    install_spy_session(monkeypatch, record, overrides=lambda _original: {
        "fetcher_factory": book.fetcher_factory, "executor_factory": book.executor_factory,
        # Keep the session on its supplied deadline's clock, not Book's fake epoch.
        "reader": book.reader,
    })
    return record, book


def prefix(outdir: Path, monkeypatch, *, reads=False, zero=False, row_changes=None):
    owner()  # The missing bridge is a genuine red, outside refusal assertions.
    instance = source(zero=zero, row_changes=row_changes)
    dom = install_dom(monkeypatch) if reads else None
    result = runner.run_pipeline(
        CLIENT, list(RIVALS), settings(reads=reads), outdir=outdir,
        source=instance, run_id=RUN_ID, classification_mode="host", stop_after="classify",
    )
    assert result.status is not ResultStatus.FAILED, result.error
    assert result.ran == ("collect", "classify")
    assert (outdir / "vendor-context.json").is_file()
    assert not (outdir / "analysis.json").exists()
    return instance, result, dom


def ready(outdir: Path, monkeypatch, *, reads=False, zero=False, row_changes=None):
    instance, result, dom = prefix(outdir, monkeypatch, reads=reads, zero=zero, row_changes=row_changes)
    handoff = outdir / ".classification-test-handoff"
    owner().prepare_handoff(outdir, handoff)
    for name in ("identity.json", "packet.json", "prompt.xml", "response.schema.json"):
        assert (handoff / name).is_file(), name
    return instance, result, dom, handoff


def response(handoff: Path, *, predictions=None):
    identity, packet = read(handoff / "identity.json"), read(handoff / "packet.json")
    result = {key: identity[key] for key in (
        "invocation_id", "raw_sha256", "context_sha256", "baseline_sha256",
        "packet_sha256", "prompt_sha256", "schema_sha256",
    )}
    result["contract"] = dict(packet["contract"])
    result["results"] = []
    for donor in packet["donors"]:
        category = "other" if predictions is None else predictions(donor)
        row = donor["rows"][0]
        result["results"].append(dict(
            donor_id=donor["donor_id"], category=category, confidence="medium",
            reason="Synthetic inferential assessment, without DOM or accuracy claims.",
            evidence_refs=[dict(row_id=row["row_id"], field="url_from", value=row["fields"]["url_from"])],
        ))
        if packet["contract"]["version"] == 2:
            result["results"][-1]["network_refs"] = []
    return result


def complete(handoff: Path, *, predictions=None):
    write(handoff / "response.json", response(handoff, predictions=predictions))


def rows_by_key(document):
    return {(row["subject_domain"], row["donor_domain"]): row for row in document["donors"]}


def walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


@pytest.fixture(autouse=True)
def offline():
    with block_sockets():
        yield


def test_legacy_positive_control_classify_boundary_has_no_context_or_workbook(tmp_path):
    result = runner.run_pipeline(CLIENT, list(RIVALS), settings(), outdir=tmp_path,
                                 source=source(context=False), stop_after="classify")
    assert result.status is not ResultStatus.FAILED, result.error
    assert result.ran == ("collect", "classify")
    assert not (tmp_path / "vendor-context.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert all(row["method"] == "rule" for row in read(tmp_path / "classified.json")["donors"])


def test_positive_old_dom_control_reads_real_comment_before_classify(tmp_path, monkeypatch):
    record, book = install_dom(monkeypatch)
    result = runner.run_pipeline(CLIENT, list(RIVALS), settings(reads=True), outdir=tmp_path,
                                 source=source(context=False), stop_after="classify")
    assert result.status is not ResultStatus.FAILED, result.error
    assert record.calls("start") and record.calls("join") and record.calls("close")
    assert book.reader_calls > 0
    assert any(row["donor_domain"].startswith("dom-") and row["primary_category"] == "crowd"
               for row in read(tmp_path / "classified.json")["donors"])


def test_receipt_sidecar_is_published_before_host_and_raw_stays_ten_fields(tmp_path, monkeypatch):
    instance, _, _ = prefix(tmp_path, monkeypatch)
    raw = read(tmp_path / "raw.json")
    keys = {(subject["domain"], resolve_donor_domain(row)) for subject in [raw["client"], *raw["competitors"]]
            for row in subject["donors"]}
    assert len(keys) == 20
    assert all(not {"url_to", "snippet_left", "snippet_right"} & set(row)
               for subject in [raw["client"], *raw["competitors"]] for row in subject["donors"])
    calls = [params for path, params in instance._transport.calls
             if path == PATHS["all-backlinks"] and "root_name_source" in params.get("select", "")]
    assert len(calls) == 4 and {call["target"] for call in calls} == set(SUBJECTS)
    assert all(tuple(call["select"].split(",")) == profile().fields for call in calls)
    assert all("anchor" not in call["select"].split(",") for call in calls)
    context = read(tmp_path / "vendor-context.json")
    assert digest(tmp_path / "raw.json") in list(walk(context))
    assert not (tmp_path / "response.json").exists()


def test_classify_stop_preserves_dom_join_reconcile_and_freezes_actual_baseline(tmp_path, monkeypatch):
    _, _, dom, handoff = ready(tmp_path, monkeypatch, reads=True)
    record, book = dom
    assert record.calls("start") and record.calls("join") and record.calls("close")
    assert book.reader_calls > 0
    assert (tmp_path / "classification-baseline.json").read_bytes() == (tmp_path / "classified.json").read_bytes()
    assert any(row["primary_category"] == "crowd" and row["donor_domain"].startswith("dom-")
               for row in read(tmp_path / "classification-baseline.json")["donors"])
    assert not (tmp_path / ".narrative-handoff").exists()
    assert not (tmp_path / "report.xlsx").exists()
    packet = read(handoff / "packet.json")
    assert [(row["subject_domain"], row["received_rows"]) for row in packet["subjects"]] == [
        (subject, 5) for subject in SUBJECTS
    ]


def test_packet_is_closed_subject_qualified_complete_and_blind(tmp_path, monkeypatch):
    _, _, _, handoff = ready(tmp_path, monkeypatch)
    packet = read(handoff / "packet.json")
    assert set(packet) == {"contract", "country", "taxonomy", "profile_id", "received_rows",
                           "unique_donors", "availability", "subjects", "donors",
                           "evidence_policy", "network_families"}
    assert packet["contract"] == {"id": "vendor-classification", "version": 2}
    assert packet["evidence_policy"]["id"] == "vendor-host-evidence-v3"
    assert packet["evidence_policy"]["version"] == 3
    assert packet["network_families"] == [], "generic synthetic editorial text is not network evidence"
    assert (packet["country"].lower(), packet["taxonomy"], packet["profile_id"]) == ("ae", "b501", PROFILE_ID)
    assert packet["received_rows"] == packet["unique_donors"] == len(packet["donors"]) == 20
    assert len({row["donor_id"] for row in packet["donors"]}) == 20
    row_ids = [row["row_id"] for donor in packet["donors"] for row in donor["rows"]]
    assert len(row_ids) == len(set(row_ids)) == 20
    assert all(set(donor) == {"donor_id", "subject_domain", "donor_domain", "source_row_ids", "rows"}
               and donor["source_row_ids"] == [row["row_id"] for row in donor["rows"]]
               for donor in packet["donors"])
    assert not any(isinstance(item, dict) and {"primary_category", "baseline_category"} & set(item)
                   for item in walk(packet))


@pytest.mark.parametrize("artifact", ["raw.json", "vendor-context.json", "classified.json", "run-start.json"])
def test_prepare_refuses_changed_existing_basis_and_never_replaces_it(tmp_path, monkeypatch, artifact):
    _, _, _, handoff = ready(tmp_path, monkeypatch)
    (tmp_path / artifact).write_bytes((tmp_path / artifact).read_bytes() + b" ")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    prepare = owner().prepare_handoff
    with pytest.raises(REFUSALS):
        prepare(tmp_path, handoff)
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_original_ten_and_context_missingness_are_explicit_not_reconstructed(tmp_path, monkeypatch):
    _, _, _, handoff = ready(tmp_path, monkeypatch)
    packet = read(handoff / "packet.json")
    availability = json.dumps(packet["availability"]).lower()
    assert "null" in availability and "missing" in availability and "anchor" in availability
    assert all(row["context"]["evidence_class"] == "vendor_record_context"
               and row["context"]["not_verified"] == ["current_href", "dom_placement"]
               for donor in packet["donors"] for row in donor["rows"])


def test_zero_received_profile_has_explicit_receipts_and_zero_packet(tmp_path, monkeypatch):
    _, _, _, handoff = ready(tmp_path, monkeypatch, zero=True)
    packet = read(handoff / "packet.json")
    assert packet["received_rows"] == packet["unique_donors"] == 0
    assert packet["donors"] == [] and len(packet["subjects"]) == 4
    assert all(subject["received_rows"] == 0 for subject in packet["subjects"])


def test_requested_host_profile_conflict_refuses_before_any_metric_or_preflight(tmp_path, monkeypatch):
    owner()
    instance = source(context=False)
    def forbidden(*_args, **_kwargs):
        pytest.fail("conflicting injected profile reached paid work")
    monkeypatch.setattr(instance, "domain_rating", forbidden)
    monkeypatch.setattr(instance, "limits_and_usage", forbidden)
    monkeypatch.setattr(instance, "preflight", forbidden)
    result = runner.run_pipeline(CLIENT, list(RIVALS), settings(), outdir=tmp_path,
                                 source=instance, classification_mode="host", stop_after="classify")
    assert result.status is ResultStatus.FAILED
    assert not (tmp_path / "raw.json").exists()


def test_missing_collected_context_cannot_be_repaired_with_another_read(tmp_path, monkeypatch):
    instance, _, _ = prefix(tmp_path, monkeypatch)
    (tmp_path / "vendor-context.json").unlink()
    monkeypatch.setattr(instance, "classification_backlinks", lambda *_a, **_k: pytest.fail("context refill"))
    prepare = owner().prepare_handoff
    with pytest.raises(REFUSALS):
        prepare(tmp_path, tmp_path / "handoff")
    assert not (tmp_path / "handoff").exists()


def test_off_mode_positive_control_full_report_keeps_rule_categories(tmp_path):
    result = runner.run_pipeline(CLIENT, list(RIVALS), settings(), outdir=tmp_path,
                                 source=source(context=False))
    assert result.status is not ResultStatus.FAILED, result.error
    assert result.provisional_report_path == tmp_path / "report.xlsx"
    assert result.report_path is None
    assert all(row["method"] == "rule" for row in read(tmp_path / "classified.json")["donors"])


def builder_inputs(tmp_path):
    feature = owner()
    instance = source()
    with instance._capture_classification_context(run_id=RUN_ID) as capture:
        for subject in SUBJECTS:
            instance.classification_backlinks(subject, limit=100)
        receipts = capture.snapshot()
    legacy = tmp_path / "legacy-prefix"
    result = runner.run_pipeline(CLIENT, list(RIVALS), settings(), outdir=legacy,
                                 source=source(context=False), run_id=RUN_ID, stop_after="classify")
    assert result.status is not ResultStatus.FAILED, result.error
    return feature, (legacy / "raw.json").read_bytes(), receipts, {
        "collection_run_id": RUN_ID,
        "manifest_fingerprint": read(legacy / "run-manifest.json")["fingerprint"],
        "profile_sha256": profile().sha256,
    }


def test_build_context_record_binds_real_raw_bytes_and_receipts_without_writing(tmp_path):
    feature, raw_bytes, receipts, basis = builder_inputs(tmp_path)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    record = feature.build_context_record(raw_bytes, receipts, **basis)
    assert hashlib.sha256(raw_bytes).hexdigest() in list(walk(record))
    assert basis["profile_sha256"] in list(walk(record))
    assert RUN_ID in list(walk(record))
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


@pytest.mark.parametrize("alteration", [
    "missing_subject", "duplicate_subject", "foreign_subject", "wrong_run", "wrong_profile",
    "wrong_count", "count_bool", "negative_count", "refused", "foreign_context_subject",
    "foreign_context_fingerprint", "foreign_context_time", "wrong_source_url", "wrong_target_identity",
    "wrong_side_chars", "wrong_side_status", "missing_source_row", "unprojectable_root", "credential_uri",
])
def test_stored_receipts_cannot_lose_splice_or_normalize_away_bad_rows(tmp_path, alteration):
    feature, raw_bytes, receipts, basis = builder_inputs(tmp_path)
    changed = deepcopy(receipts)
    first, row = changed[0], changed[0]["rows"][0]
    if alteration == "missing_subject":
        changed.pop()
    elif alteration == "duplicate_subject":
        changed.append(deepcopy(first))
    elif alteration == "foreign_subject":
        first["subject"] = "foreign.example"
    elif alteration == "wrong_run":
        first["run_id"] = "another-collection"
    elif alteration == "wrong_profile":
        first["profile_sha256"] = "0" * 64
    elif alteration == "wrong_count":
        first["received_rows"] += 1
    elif alteration == "count_bool":
        first["received_rows"] = True
    elif alteration == "negative_count":
        first["received_rows"] = -1
    elif alteration == "refused":
        first.update(outcome="refused", reason="wrong_type", rows=[])
    elif alteration == "foreign_context_subject":
        row["context"]["subject"] = "foreign.example"
    elif alteration == "foreign_context_fingerprint":
        row["context"]["source"]["request_fingerprint"] = "0" * 64
    elif alteration == "foreign_context_time":
        row["context"]["source"]["collected_at"] = "2025-01-01T00:00:00+00:00"
    elif alteration == "wrong_source_url":
        row["context"]["url_from"] = "https://invented.example/x"
    elif alteration == "wrong_target_identity":
        row["context"]["record_identity"]["url_to"] = "https://foreign.example/"
    elif alteration == "wrong_side_chars":
        row["context"]["sides"]["left"]["chars"] += 1
    elif alteration == "wrong_side_status":
        row["context"]["sides"]["left"]["status"] = "available"
    elif alteration == "missing_source_row":
        first["rows"].pop()
        first["received_rows"] -= 1
    elif alteration == "unprojectable_root":
        row["fields"]["root_name_source"] = None
        row["context"]["root_name_source"] = None
    else:
        uri = "https://synthetic-user:synthetic-password@example.invalid/"
        row["fields"]["url_from"] = uri
        row["context"]["url_from"] = uri
        row["context"]["record_identity"]["url_from"] = uri
    build = feature.build_context_record
    with pytest.raises(REFUSALS) as caught:
        build(raw_bytes, changed, **basis)
    assert "synthetic-password" not in str(caught.value)


def test_received_duplicates_remain_in_receipts_without_expanding_donor_denominator(tmp_path):
    feature, raw_bytes, receipts, basis = builder_inputs(tmp_path)
    changed = deepcopy(receipts)
    changed[0]["rows"].append(deepcopy(changed[0]["rows"][0]))
    changed[0]["received_rows"] += 1
    record = feature.build_context_record(raw_bytes, changed, **basis)
    assert any(isinstance(item, dict) and item.get("received_rows") == 6 for item in walk(record))
    assert sum(len(subject["donors"]) for subject in
               [json.loads(raw_bytes)["client"], *json.loads(raw_bytes)["competitors"]]) == 20


def test_same_counts_with_free_platform_donor_substitution_are_not_same_identity(tmp_path):
    feature, raw_bytes, receipts, basis = builder_inputs(tmp_path)
    from linkscope.sources.vendor_link_context import _kept_row

    document = json.loads(raw_bytes)
    first = receipts[0]
    first["rows"] = first["rows"][:2]
    first["received_rows"] = 2
    for label, row in zip(("one", "two"), first["rows"], strict=True):
        row["fields"]["url_from"] = f"https://{label}.blogspot.com/landing"
        row["fields"]["root_name_source"] = "blogspot.com"
        original = dict(row["fields"], url_to=f"https://{CLIENT}/services",
                        snippet_left="Synthetic supplied text", snippet_right="Another supplied text")
        row["context"] = _kept_row(original, CLIENT, {
            "endpoint": first["endpoint"], "collected_at": first["collected_at"],
            "request_fingerprint": first["request_fingerprint"],
        })["context"]
    document["client"]["donors"] = [deepcopy(row["fields"]) for row in first["rows"]]
    correct = json.dumps(document).encode()
    feature.build_context_record(correct, receipts, **basis)
    keys = {resolve_donor_domain(row) for row in document["client"]["donors"]}
    assert keys == {"one.blogspot.com", "two.blogspot.com"}
    document["client"]["donors"][1]["url_from"] = "https://three.blogspot.com/landing"
    build = feature.build_context_record
    with pytest.raises(REFUSALS):
        build(json.dumps(document).encode(), receipts, **basis)
