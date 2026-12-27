# -*- coding: utf-8 -*-
"""Host authoring timing receipts: measurement only, limits unchanged.

prepare writes a write-once start record when a host handoff's identity is first
created. Every validate call appends a receipt with the hash and mtime of the
exact bytes it validated, before any rewrite. The summary gives first
composition, per-call gaps, validated attempts, rechecks and validation time,
and says unmeasured instead of guessing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import threading
import time

import pytest

from linkscope.launch import runtime, spec
from linkscope.launch.inputs import write_new_json
from linkscope.narrative import timing
from linkscope.narrative.cli import main as narrative_main
from linkscope.narrative.errors import NarrativeDeadlineExceeded
from linkscope.narrative.protocol import generate_handoff, prepare_handoff, validate_handoff
from linkscope.narrative.providers import FakeNarrativeProvider
from tests.test_narrative_protocol import _Clock, _write_legacy_start, _write_stages

READY = 1005.0


def _prepared(tmp_path: Path, provider: str = "host", *, legacy_clock: bool = False) -> tuple[Path, dict]:
    outdir = tmp_path / "out"
    handoff = tmp_path / "handoff"
    _write_stages(outdir)
    if legacy_clock:
        _write_legacy_start(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider=provider, run_started_unix=1000.0,
                    clock=_Clock(READY))
    return handoff, json.loads((handoff / "identity.json").read_text(encoding="utf-8"))


def _good(handoff: Path, identity: dict) -> dict:
    packet = json.loads((handoff / "evidence.json").read_text(encoding="utf-8"))
    return FakeNarrativeProvider().generate(packet, identity)


def _write(handoff: Path, document: dict, mtime: float) -> None:
    path = handoff / "response.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _validate(handoff: Path, at: float) -> bool:
    try:
        validate_handoff(handoff, clock=_Clock(at))
    except Exception:  # noqa: BLE001 - outcome only
        return False
    return True


def _summary(handoff: Path, identity: dict) -> dict:
    return timing.authoring_summary(handoff, identity)


def test_prepare_writes_a_start_record_once_bound_to_the_identity(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    record = json.loads((handoff / timing.AUTHORING_START_NAME).read_text(encoding="utf-8"))
    assert record["handoff_ready_unix"] == READY and record["clock"] == "wall"
    for name in ("run_id", "invocation_id", "evidence_sha256", "prompt_sha256"):
        assert record[name] == identity[name]
    prepare_handoff(tmp_path / "out", handoff, run_id="test", provider="host", run_started_unix=1000.0,
                    clock=_Clock(1200.0))
    assert json.loads((handoff / timing.AUTHORING_START_NAME).read_text())["handoff_ready_unix"] == READY


def test_an_older_handoff_never_gets_a_late_start(tmp_path: Path) -> None:
    handoff, _ = _prepared(tmp_path)
    (handoff / timing.AUTHORING_START_NAME).unlink()  # as for a handoff made before receipts existed
    prepare_handoff(tmp_path / "out", handoff, run_id="test", provider="host", run_started_unix=1000.0,
                    clock=_Clock(1200.0))
    assert not (handoff / timing.AUTHORING_START_NAME).exists()


def test_a_fake_handoff_gets_no_start_record(tmp_path: Path) -> None:
    handoff, _ = _prepared(tmp_path, provider="fake")
    assert not (handoff / timing.AUTHORING_START_NAME).exists()


def test_concurrent_start_writers_cannot_rewrite_the_record(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    before = (handoff / timing.AUTHORING_START_NAME).read_bytes()
    results: list[bool] = []
    threads = [threading.Thread(target=lambda n=n: results.append(
        timing.record_authoring_start(handoff, identity, now=2000.0 + n))) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [False] * 8
    assert (handoff / timing.AUTHORING_START_NAME).read_bytes() == before
    assert not list(handoff.glob(".authoring-start.*"))


def test_every_outcome_leaves_a_receipt_and_rechecks_are_counted(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, {"schema_version": "2.1.0"}, READY + 20)
    assert _validate(handoff, READY + 21) is False
    _write(handoff, _good(handoff, identity), READY + 40)
    assert _validate(handoff, READY + 41) is True
    assert _validate(handoff, READY + 90) is True  # the finish step's recheck
    receipts, unreadable = timing.read_receipts(handoff)
    assert [r["ok"] for r in receipts] == [False, True, True] and unreadable == 0
    assert receipts[0]["reasons"][0] == "NarrativeValidationError"
    summary = _summary(handoff, identity)
    assert (summary["validated_attempts"], summary["rechecks"], summary["accepted"]) == (2, 1, True)
    assert summary["first_composition_seconds"] == 20.0 and summary["authoring_seconds"] == 40.0
    assert summary["call_seconds"] == [20.0, 19.0] and summary["within_allowance"] == "true"


def test_one_call_over_the_per_call_limit_is_false(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY + 50)
    assert _validate(handoff, READY + 51)
    summary = _summary(handoff, identity)
    assert summary["authoring_seconds"] == 50.0 and summary["validated_attempts"] == 1
    assert summary["within_allowance"] == "false"


def test_authoring_over_the_total_allowance_is_false(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, {"a": 1}, READY + 20)
    _validate(handoff, READY + 21)
    _write(handoff, _good(handoff, identity), READY + 70)
    assert _validate(handoff, READY + 71)
    assert _summary(handoff, identity)["within_allowance"] == "false"


def test_three_validated_attempts_are_false(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    for n, doc in enumerate(({"a": 1}, {"b": 2}, None), start=1):
        _write(handoff, doc if doc is not None else _good(handoff, identity), READY + 5 * n)
        _validate(handoff, READY + 5 * n + 1)
    summary = _summary(handoff, identity)
    assert summary["validated_attempts"] == 3 and summary["within_allowance"] == "false"


def test_returning_to_an_earlier_response_is_a_new_attempt(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    good = _good(handoff, identity)
    _write(handoff, good, READY + 10)
    assert _validate(handoff, READY + 11)
    _write(handoff, {"b": 2}, READY + 20)
    assert not _validate(handoff, READY + 21)
    _write(handoff, good, READY + 30)
    assert _validate(handoff, READY + 31)
    summary = _summary(handoff, identity)
    assert (summary["validated_attempts"], summary["distinct_responses"]) == (3, 2)
    assert summary["authoring_seconds"] == 30.0 and summary["within_allowance"] == "false"


def test_a_later_rejected_submission_is_not_reported_as_accepted(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY + 10)
    assert _validate(handoff, READY + 11)
    _write(handoff, {"b": 2}, READY + 20)
    assert not _validate(handoff, READY + 21)
    summary = _summary(handoff, identity)
    assert summary["accepted"] is False and summary["within_allowance"] == "unmeasured"


def test_a_validation_without_a_response_is_not_an_attempt(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    assert not _validate(handoff, READY + 5)  # no response.json yet
    _write(handoff, _good(handoff, identity), READY + 20)
    assert _validate(handoff, READY + 21)
    summary = _summary(handoff, identity)
    assert summary["receipts_without_response"] == 1 and summary["validated_attempts"] == 1
    assert summary["first_composition_seconds"] == 20.0 and summary["within_allowance"] == "true"


def test_a_negative_gap_is_unmeasured_never_compliant(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY - 10)
    assert _validate(handoff, READY + 1)
    summary = _summary(handoff, identity)
    assert summary["within_allowance"] == "unmeasured" and summary["authoring_seconds"] is None


@pytest.mark.parametrize("damage", ["remove", "other_identity", "no_ready_time"])
def test_a_missing_foreign_or_damaged_start_record_is_unmeasured(tmp_path: Path, damage: str) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY + 10)
    assert _validate(handoff, READY + 11)
    path = handoff / timing.AUTHORING_START_NAME
    if damage == "remove":
        path.unlink()
    else:
        record = json.loads(path.read_text())
        if damage == "other_identity":
            record["invocation_id"] = "other"
        else:
            del record["handoff_ready_unix"]
        path.unlink()
        path.write_text(json.dumps(record))
    summary = _summary(handoff, identity)
    assert summary["within_allowance"] == "unmeasured" and "reason" in summary


def test_the_real_report_rewrite_does_not_change_the_measurement(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY + 30)
    assert _validate(handoff, READY + 31)
    before = _summary(handoff, identity)
    copy = tmp_path / "copy.json"
    shutil.copyfile(handoff / "response.json", copy)
    time.sleep(0.01)
    generate_handoff(handoff, provider="host", response_path=copy, clock=_Clock(READY + 60))
    assert (handoff / "response.json").stat().st_mtime > READY + 30  # it was rewritten
    assert _summary(handoff, identity) == before


def test_validate_checks_the_same_bytes_the_receipt_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handoff, identity = _prepared(tmp_path)
    good = json.dumps(_good(handoff, identity), ensure_ascii=False).encode("utf-8")
    _write(handoff, {"broken": True}, READY + 30)  # what a later rewrite would leave on disk
    monkeypatch.setattr(timing, "observe_response", lambda *_a: (good, "sha-of-good", READY + 20))
    assert _validate(handoff, READY + 31) is True
    (receipt,), _ = timing.read_receipts(handoff)
    assert receipt["response_sha256"] == "sha-of-good" and receipt["ok"] is True


def test_a_receipt_write_failure_never_changes_the_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    handoff, identity = _prepared(tmp_path)
    (handoff / timing.RECEIPTS_NAME).mkdir()  # appending now fails with an OSError
    _write(handoff, _good(handoff, identity), READY + 30)
    assert _validate(handoff, READY + 31) is True
    assert "timing receipt not recorded" in capsys.readouterr().err
    assert _summary(handoff, identity)["within_allowance"] == "unmeasured"


def test_an_unexpected_error_still_leaves_a_receipt(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    (handoff / "usage.json").write_text(json.dumps({"attempts": "x"}), encoding="utf-8")
    _write(handoff, _good(handoff, identity), READY + 30)
    with pytest.raises(ValueError):
        validate_handoff(handoff, clock=_Clock(READY + 31))
    (receipt,), _ = timing.read_receipts(handoff)
    assert receipt["ok"] is False and receipt["reasons"][0] == "ValueError"


def test_a_partial_last_line_is_counted_but_not_trusted(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY + 20)
    assert _validate(handoff, READY + 21)
    with open(handoff / timing.RECEIPTS_NAME, "ab") as stream:
        stream.write(b'{"version": 1, "ok": tr')
    summary = _summary(handoff, identity)
    assert summary["unreadable_receipt_lines"] == 1 and summary["receipts"] == 1
    assert summary["within_allowance"] == "unmeasured" and "lost or is unreadable" in summary["reason"]


def test_a_lost_receipt_makes_later_receipts_unmeasured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handoff, identity = _prepared(tmp_path)
    real_open = os.open

    def failing_open(path, flags, *args):  # noqa: ANN001, ANN202 - os.open shape
        if Path(path).name == timing.RECEIPTS_NAME:
            raise OSError(28, "No space left on device")
        return real_open(path, flags, *args)

    _write(handoff, {"broken": True}, READY + 5)
    monkeypatch.setattr(timing.os, "open", failing_open)
    assert not _validate(handoff, READY + 6)
    monkeypatch.setattr(timing.os, "open", real_open)
    assert (handoff / timing.LOST_NAME).exists()
    _write(handoff, _good(handoff, identity), READY + 20)
    assert _validate(handoff, READY + 21)
    summary = _summary(handoff, identity)
    assert summary["receipts"] == 1 and summary["receipts_lost"] is True
    assert summary["within_allowance"] == "unmeasured"


def test_the_response_hash_and_mtime_come_from_one_open_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, {"first": True}, READY + 10)
    monkeypatch.setattr(Path, "stat", lambda *_a, **_k: pytest.fail("separate stat by path"))
    data, sha, mtime = timing.observe_response(handoff, "response.json")
    assert json.loads(data) == {"first": True} and mtime == READY + 10 and sha is not None


def test_damaged_receipt_fields_are_unmeasured_not_a_crash(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)
    line = {"version": 1, "run_id": identity["run_id"], "invocation_id": identity["invocation_id"],
            "received_unix": None, "finished_unix": "x", "response_sha256": "a" * 64,
            "response_mtime_unix": None, "ok": True, "reasons": []}
    (handoff / timing.RECEIPTS_NAME).write_text(json.dumps(line) + "\n", encoding="utf-8")
    summary = _summary(handoff, identity)
    assert summary["within_allowance"] == "unmeasured"


def test_concurrent_receipts_stay_whole(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path)

    def burst(offset: float) -> None:
        for i in range(50):
            timing.append_receipt(handoff, identity, received_unix=READY + offset + i,
                                  finished_unix=READY + offset + i, response_sha256="x" * 64,
                                  response_mtime_unix=READY + offset, ok=False, reasons=["r" * 300])

    threads = [threading.Thread(target=burst, args=(k * 100.0,)) for k in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    receipts, unreadable = timing.read_receipts(handoff)
    assert len(receipts) == 200 and unreadable == 0


def test_a_deadline_refusal_is_recorded_and_still_refuses(tmp_path: Path) -> None:
    handoff, identity = _prepared(tmp_path, legacy_clock=True)
    _write(handoff, _good(handoff, identity), READY + 10)
    with pytest.raises(NarrativeDeadlineExceeded):
        validate_handoff(handoff, clock=_Clock(1000.0 + 301))
    (receipt,), _ = timing.read_receipts(handoff)
    assert receipt["ok"] is False and receipt["reasons"][0] == "NarrativeDeadlineExceeded"


def test_the_cli_prints_the_summary_and_changes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    handoff, identity = _prepared(tmp_path)
    _write(handoff, _good(handoff, identity), READY + 20)
    assert _validate(handoff, READY + 21)
    listing = sorted(p.name for p in handoff.iterdir())
    assert narrative_main(["timing", "--handoff", str(handoff)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["authoring_seconds"] == 20.0 and printed["within_allowance"] == "true"
    assert sorted(p.name for p in handoff.iterdir()) == listing


def test_finish_writes_host_timing_into_its_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    targets = dict(starter="500", standard="550", growth="600", scale="638.50")
    run = spec.save(dict(domain="client.example", geo="tier1", vertical="standard", source="fixture",
                         output="host", competitors=["a.example", "b.example", "c.example"],
                         tariff_targets=targets), tmp_path / "host")
    clock = dict(version="1.0.0", invocation_id="a" * 32, started_unix=time.time(),
                 deadline_unix=time.time() + 200)
    payload = json.dumps({"status": "SUCCESS_WITH_WARNINGS", "generation_passed": True, "codes": [],
                          "report": None, "provisional_report": None, "delivery_level": "demo",
                          "withheld_reasons": ["DEMO_ONLY"], "client_approved": False})

    def child(args: list[str], **_kwargs: object) -> tuple[int, str]:
        joined = " ".join(args)
        if "--stop-after=plan" in args:
            outdir = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--outdir=")))
            write_new_json(outdir / "run-start.json", clock)
            return 0, payload
        handoff_arg = next((a.split("=", 1)[1] for a in args if a.startswith("--handoff=")), None)
        if " prepare " in f" {joined} ":
            handoff = Path(handoff_arg)
            handoff.mkdir()
            write_new_json(handoff / "identity.json", identity)
            timing.record_authoring_start(handoff, identity, now=ready)
            return 0, "{}"
        if " validate " in f" {joined} ":
            # The real validate's receipt, taken from the response the host wrote.
            handoff = Path(handoff_arg)
            _, sha, mtime = timing.observe_response(handoff, "response.json")
            timing.append_receipt(handoff, identity, received_unix=mtime + 1, finished_unix=mtime + 1.2,
                                  response_sha256=sha, response_mtime_unix=mtime, ok=True, reasons=[])
            return 0, "{}"
        return 0, payload

    ready = time.time() - 100
    identity = {"invocation_id": "a" * 32, "run_id": "host", "evidence_sha256": "e" * 64,
                "prompt_sha256": "p" * 64}
    monkeypatch.setattr(runtime, "invoke", child)
    assert runtime.start(run)["status"] == "AWAITING_HOST_RESPONSE"
    _write(run / "pipeline" / ".narrative-handoff", {"host": "text"}, ready + 42)
    runtime.finish(run)
    saved = json.loads((run / "finish-result.json").read_text(encoding="utf-8"))
    host_timing = saved["host_timing"]
    assert host_timing["authoring_seconds"] == pytest.approx(42.0, abs=0.01)
    assert host_timing["within_allowance"] == "false"  # one 42 s call is over the 25 s per call
    assert host_timing["validated_attempts"] == 1 and host_timing["finish_seconds"] >= 0.0
