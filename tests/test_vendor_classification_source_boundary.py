"""Real producer-to-pipeline regressions for truthful snippet truncation.

All source responses are the existing finite ContextTransport fixtures. These
tests neither repair nor mutate accepted source wrappers. The invalid control
passes a deliberately corrupted copy to the public pure consumer API only.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from linkscope.pipeline import runner
from linkscope.pipeline import vendor_classification as consumer
from linkscope.pipeline import _vendor_classification_context as context_owner
from linkscope.pipeline.status import ResultStatus
from linkscope.sources import vendor_link_context as producer
from tests import test_vendor_context_collection as fixtures
from tests import test_vendor_classification_continuation as clock_helpers
from tests.offline_ahrefs import block_sockets


def _owner_root():
    root = Path(runner.__file__).resolve().parents[2]
    for module, relative in (
        (producer, "linkscope/sources/vendor_link_context.py"),
        (context_owner, "linkscope/pipeline/_vendor_classification_context.py"),
        (consumer, "linkscope/pipeline/vendor_classification.py"),
        (fixtures, "tests/test_vendor_context_collection.py"),
        (clock_helpers, "tests/test_vendor_classification_continuation.py"),
    ):
        assert Path(module.__file__).resolve() == root / relative, "Mixed production/test owner roots"
    return root


def _code_snapshot(root):
    paths = {
        path for path in (root / "linkscope").rglob("*.py")
        if "tests" not in path.relative_to(root / "linkscope").parts and path.is_file()
    }
    paths.update(path for path in (root / "design" / "schemas").rglob("*.json") if path.is_file())
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(paths)}


@pytest.fixture(autouse=True)
def _guarded_read_only_candidate():
    root = _owner_root()
    before = _code_snapshot(root)
    with block_sockets():
        yield
    assert _code_snapshot(root) == before, "Producer or candidate production code/schema changed"


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _run_prefix(tmp_path, monkeypatch, original):
    clock_helpers.freeze_clock(monkeypatch)
    instance = fixtures.source(row_changes={"snippet_left": original})
    observed = []
    original_scope = instance._capture_classification_context

    @contextmanager
    def observing_scope(*, run_id):
        with original_scope(run_id=run_id) as capture:
            try:
                yield capture
            finally:
                # Observe the real API's deep-copied receipts. Do not rewrite
                # their snippets or replace source/collector/consumer logic.
                observed.extend(capture.snapshot())

    monkeypatch.setattr(instance, "_capture_classification_context", observing_scope)
    result = runner.run_pipeline(
        fixtures.CLIENT, list(fixtures.RIVALS), fixtures.settings(), outdir=tmp_path,
        source=instance, run_id=fixtures.RUN_ID, classification_mode="host", stop_after="classify",
    )
    calls = [params for path, params in instance._transport.calls
             if path == fixtures.PATHS["all-backlinks"] and "root_name_source" in params.get("select", "")]
    assert len(calls) == 4 and {call["target"] for call in calls} == set(fixtures.SUBJECTS)
    assert all(tuple(call["select"].split(",")) == fixtures.profile().fields for call in calls)
    assert len(observed) == 4 and {record["subject"] for record in observed} == set(fixtures.SUBJECTS)
    assert all(record["outcome"] == "rows" and record["received_rows"] == len(record["rows"]) == 5
               for record in observed), "The real producer must accept every finite fixture row"
    assert sum(row["fields"]["is_spam"] for record in observed for row in record["rows"]) == 4
    return instance, result, observed


def _source_sides(receipts):
    return [row["context"]["sides"]["left"] for receipt in receipts for row in receipt["rows"]]


def _assert_prefix_and_handoff_preserve_source(tmp_path, result, receipts, expected_side):
    assert result.status is not ResultStatus.FAILED, (
        "Producer accepted all20 truthful source wrappers, but pipeline rejected them: " + str(result.error)
    )
    assert result.ran == ("collect", "classify")
    context = fixtures.read(tmp_path / "vendor-context.json")
    actual = {receipt["subject"]: _canonical(receipt) for receipt in context["receipts"]}
    supplied = {receipt["subject"]: _canonical(receipt) for receipt in receipts}
    assert actual == supplied, "Pipeline must retain the accepted wrappers and their bindings exactly"
    handoff = tmp_path / "boundary-handoff"
    consumer.prepare_handoff(tmp_path, handoff)
    packet = fixtures.read(handoff / "packet.json")
    rows = [row for donor in packet["donors"] for row in donor["rows"]]
    assert packet["received_rows"] == packet["unique_donors"] == len(packet["donors"]) == len(rows) == 20
    assert sum(row["fields"]["is_spam"] for row in rows) == 4
    assert all(row["context"]["sides"]["left"] == expected_side for row in rows)
    assert not (tmp_path / "analysis.json").exists() and not (tmp_path / "report.xlsx").exists()


@pytest.mark.parametrize("prefix,boundary", [("x", " "), ("Ж", "\u2003")], ids=["ascii-space", "unicode-code-point-space"])
def test_truthful_truncation_boundary_whitespace_passes_real_pipeline_without_repair(tmp_path, monkeypatch, prefix, boundary):
    original = prefix * 499 + boundary + "tail"
    expected = {"field": "snippet_left", "status": "present", "text": prefix * 499 + boundary,
                "chars": 500, "truncated": True}
    instance, result, receipts = _run_prefix(tmp_path, monkeypatch, original)
    sides = _source_sides(receipts)
    assert len(sides) == 20 and all(side == expected for side in sides)
    assert len(expected["text"]) == 500 and expected["text"] != expected["text"].strip()
    if prefix == "Ж":
        assert len(expected["text"].encode("utf-8")) > 500, "The bound counts code points, not bytes"
    calls_before_handoff = deepcopy(instance._transport.calls)
    _assert_prefix_and_handoff_preserve_source(tmp_path, result, receipts, expected)
    assert instance._transport.calls == calls_before_handoff, "No source read during handoff preparation"


def test_full_in_bounds_normalized_source_control_reaches_pipeline_and_handoff(tmp_path, monkeypatch):
    original = "  Synthetic service discussion.  "
    text = original.strip()
    expected = {"field": "snippet_left", "status": "present", "text": text,
                "chars": len(text), "truncated": False}
    instance, result, receipts = _run_prefix(tmp_path, monkeypatch, original)
    assert all(side == expected for side in _source_sides(receipts))
    calls_before_handoff = deepcopy(instance._transport.calls)
    _assert_prefix_and_handoff_preserve_source(tmp_path, result, receipts, expected)
    assert instance._transport.calls == calls_before_handoff


def test_truly_non_normalized_untruncated_wrapper_remains_rejected_without_mutation(tmp_path, monkeypatch):
    original = "Synthetic service discussion."
    instance, result, receipts = _run_prefix(tmp_path, monkeypatch, original)
    expected = {"field": "snippet_left", "status": "present", "text": original,
                "chars": len(original), "truncated": False}
    assert all(side == expected for side in _source_sides(receipts))
    _assert_prefix_and_handoff_preserve_source(tmp_path, result, receipts, expected)
    accepted_before = _canonical(receipts)
    corrupt = deepcopy(receipts)
    bad_side = corrupt[0]["rows"][0]["context"]["sides"]["left"]
    bad_side["text"] = " " + bad_side["text"]
    bad_side["chars"] = len(bad_side["text"])
    assert bad_side["truncated"] is False
    corrupt_before = _canonical(corrupt)
    raw_bytes = (tmp_path / "raw.json").read_bytes()
    manifest = fixtures.read(tmp_path / "run-manifest.json")
    calls_before = deepcopy(instance._transport.calls)
    with pytest.raises(ValueError):
        consumer.build_context_record(
            raw_bytes, corrupt, collection_run_id=fixtures.RUN_ID,
            manifest_fingerprint=manifest["fingerprint"], profile_sha256=fixtures.profile().sha256,
        )
    assert _canonical(receipts) == accepted_before and _canonical(corrupt) == corrupt_before
    assert (tmp_path / "raw.json").read_bytes() == raw_bytes and instance._transport.calls == calls_before
