"""UNEXECUTED source: snapshot owner and canonical CLI compatibility, not OS certification."""

from contextlib import contextmanager

import pytest

from linkscope.launch import runtime, spec
from linkscope.launch.inputs import LaunchError


def bundle(tmp_path):
    source, target = tmp_path / "saved bundle", tmp_path / "new bundle"
    source.mkdir()
    target.mkdir()
    for name in ("raw.json", "run-manifest.json"):
        (source / name).write_text('{"test": "child is mocked"}', encoding="utf-8")
    (source / runtime.WRITER_CLAIM_NAME).touch()
    return source, target


def test_persistent_marker_is_not_busy_and_copy_holds_claim(monkeypatch, tmp_path):
    source, target = bundle(tmp_path)
    events = []
    @contextmanager
    def claim(path):
        assert path == source
        events.append("held")
        try:
            yield
        finally:
            events.append("released")
    monkeypatch.setattr(runtime, "claim_outdir_writer", claim)
    original_copy = runtime.shutil.copyfileobj
    def copy(incoming, outgoing):
        assert events == ["held"]
        original_copy(incoming, outgoing)
    monkeypatch.setattr(runtime.shutil, "copyfileobj", copy)
    runtime.copy_saved(source, target)
    assert events == ["held", "released"]
    assert (source / runtime.WRITER_CLAIM_NAME).exists()
    assert not (target / runtime.WRITER_CLAIM_NAME).exists()
    for name in ("raw.json", "run-manifest.json"):
        assert (source / name).read_bytes() == (target / name).read_bytes()


def test_busy_snapshot_has_no_copy_or_retry(monkeypatch, tmp_path):
    source, target = bundle(tmp_path)
    calls = []
    def busy(path):
        calls.append(path)
        raise runtime.OutdirBusyError("diagnostic must not escape")
    monkeypatch.setattr(runtime, "claim_outdir_writer", busy)
    with pytest.raises(LaunchError) as caught:
        runtime.copy_saved(source, target)
    assert "diagnostic must not escape" not in str(caught.value)
    assert calls == [source]
    assert list(target.iterdir()) == []


def test_interrupted_snapshot_releases_claim(monkeypatch, tmp_path):
    source, target = bundle(tmp_path)
    released = []
    @contextmanager
    def claim(_path):
        try:
            yield
        finally:
            released.append(True)
    monkeypatch.setattr(runtime, "claim_outdir_writer", claim)
    def interrupted(*args):
        raise KeyboardInterrupt
    monkeypatch.setattr(runtime.shutil, "copyfileobj", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runtime.copy_saved(source, target)
    assert released == [True]
    assert (source / "raw.json").read_text(encoding="utf-8") == '{"test": "child is mocked"}'


def test_adapter_arguments_parse_with_actual_canonical_parser(tmp_path):
    from linkscope.pipeline.__main__ import build_parser

    value = spec.normalize(dict(
        domain="example.com", competitors=["a.example", "b.example", "c.example"],
        geo="tier1", vertical="standard", source="fixture", output="deterministic",
    ))
    args = runtime.pipeline_arguments(value, tmp_path, value["competitors"], tmp_path / "Юникод space")
    parsed = build_parser().parse_args(args[3:])
    assert parsed.domain == "example.com"
    assert parsed.source == "fixture"
    assert str(parsed.outdir) == str(tmp_path / "Юникод space")
    assert parsed.delivery_level == "demo"
    assert parsed.preflight_unknown == "warn"
    assert not parsed.force


def test_pipeline_arguments_preflight_unknown_semantics(tmp_path):
    from linkscope.pipeline.__main__ import build_parser

    # Live Ahrefs non-saved passes --preflight-unknown=refuse
    live_val = spec.normalize(dict(
        domain="example.com", competitors=["a.example", "b.example", "c.example"],
        geo="tier1", vertical="standard", source="ahrefs", output="deterministic",
        country_code="US", backlink_sample_limit=10, top_pages_limit=10, organic_keywords_limit=10,
    ))
    live_args = runtime.pipeline_arguments(live_val, tmp_path, live_val["competitors"], tmp_path / "out")
    parsed = build_parser().parse_args(live_args[3:])
    assert parsed.preflight_unknown == "refuse"
    assert "--preflight-unknown=refuse" in live_args

    # Offline manual source omits --preflight-unknown
    manual_val = spec.normalize(dict(
        domain="example.com", competitors=["a.example", "b.example", "c.example"],
        geo="tier1", vertical="standard", source="manual", output="deterministic",
    ))
    manual_args = runtime.pipeline_arguments(manual_val, tmp_path, manual_val["competitors"], tmp_path / "out")
    parsed = build_parser().parse_args(manual_args[3:])
    assert parsed.preflight_unknown == "warn"
    assert not any(a.startswith("--preflight-unknown=") for a in manual_args)

    # saved_from with valid policies in run-manifest.json
    saved_dir = tmp_path / "saved_source"
    saved_dir.mkdir()
    for policy in ("warn", "refuse", "skip"):
        manifest = {"input": {"settings": {"collect": {"preflight_unknown": policy}}}}
        (saved_dir / "run-manifest.json").write_text(runtime.json.dumps(manifest), encoding="utf-8")
        saved_val = spec.normalize(dict(
            domain="example.com", competitors=["a.example", "b.example", "c.example"],
            geo="tier1", vertical="standard", source="ahrefs", output="deterministic",
            country_code="US", backlink_sample_limit=10, top_pages_limit=10, organic_keywords_limit=10,
            saved_from=str(saved_dir),
        ))
        saved_args = runtime.pipeline_arguments(saved_val, tmp_path, saved_val["competitors"], tmp_path / "out")
        parsed = build_parser().parse_args(saved_args[3:])
        assert parsed.preflight_unknown == policy
        assert f"--preflight-unknown={policy}" in saved_args

    # saved_from without preflight_unknown in manifest omits flag
    (saved_dir / "run-manifest.json").write_text(runtime.json.dumps({"input": {"settings": {"collect": {}}}}), encoding="utf-8")
    saved_args_absent = runtime.pipeline_arguments(saved_val, tmp_path, saved_val["competitors"], tmp_path / "out")
    parsed = build_parser().parse_args(saved_args_absent[3:])
    assert parsed.preflight_unknown == "warn"
    assert not any(a.startswith("--preflight-unknown=") for a in saved_args_absent)

    # saved_from with unrecognized policy raises LaunchError
    (saved_dir / "run-manifest.json").write_text(runtime.json.dumps({"input": {"settings": {"collect": {"preflight_unknown": "invalid"}}}}), encoding="utf-8")
    with pytest.raises(LaunchError, match="Unrecognized saved preflight policy."):
        runtime.pipeline_arguments(saved_val, tmp_path, saved_val["competitors"], tmp_path / "out")


def test_snapshot_names_and_copy_saved_excludes_forbidden_artifacts(tmp_path):
    assert runtime.SNAPSHOT_NAMES == (
        "run-manifest.json", "raw.json", "classified.json", "analysis.json", "tariffs.json",
        "forecast.json", "plan.json",
    )
    for forbidden in ("run-start.json", "report.xlsx", "report-binding.json"):
        assert forbidden not in runtime.SNAPSHOT_NAMES

    source = tmp_path / "source_bundle"
    source.mkdir()
    target = tmp_path / "target_bundle"
    target.mkdir()

    for name in runtime.SNAPSHOT_NAMES:
        (source / name).write_text(f'{{"artifact": "{name}"}}', encoding="utf-8")
    # Add files that must never be copied
    (source / "run-start.json").write_text('{"started_unix": 100}', encoding="utf-8")
    (source / "report.xlsx").write_bytes(b"old-workbook-content")
    (source / "report-binding.json").write_text('{"binding": true}', encoding="utf-8")

    runtime.copy_saved(source, target)

    # Check allowed are copied
    for name in runtime.SNAPSHOT_NAMES:
        assert (target / name).read_text(encoding="utf-8") == f'{{"artifact": "{name}"}}'

    # Check forbidden are NOT copied
    for forbidden in ("run-start.json", "report.xlsx", "report-binding.json"):
        assert not (target / forbidden).exists()


def test_failed_saved_rebuild_leaves_no_workbook_or_clock_copy(tmp_path, monkeypatch):
    source = tmp_path / "saved_bundle_failed"
    source.mkdir()
    for name in ("raw.json", "run-manifest.json"):
        (source / name).write_text("{}", encoding="utf-8")
    (source / "report.xlsx").write_bytes(b"old-workbook")
    (source / "run-start.json").write_text('{"deadline_unix": 1000}', encoding="utf-8")
    (source / "report-binding.json").write_text('{"binding": "prior"}', encoding="utf-8")

    run_dir = tmp_path / "new_run"
    run = spec.save(dict(
        domain="client.example", geo="tier1", vertical="standard", source="fixture",
        output="deterministic", competitors=["a.example", "b.example", "c.example"],
        saved_from=str(source),
    ), run_dir)

    def failing_child(args, **kwargs):
        return runtime.InvokeResult(1, runtime.json.dumps({"status": "FAILED", "error": "child failure"}), "")

    monkeypatch.setattr(runtime, "invoke", failing_child)
    res = runtime.start(run)
    assert res["status"] == "FAILED"
    outdir = run / "pipeline"
    assert not (outdir / "report.xlsx").exists()
    assert not (outdir / "run-start.json").exists()
    assert not (outdir / "report-binding.json").exists()


def test_copy_saved_creates_lock_marker_if_absent(tmp_path):
    source = tmp_path / "source_no_lock"
    source.mkdir()
    target = tmp_path / "target_out"
    target.mkdir()
    for name in ("raw.json", "run-manifest.json"):
        (source / name).write_text("{}", encoding="utf-8")

    assert not (source / runtime.WRITER_CLAIM_NAME).exists()
    runtime.copy_saved(source, target)
    # claim_outdir_writer creates .outdir-writer.lock in source if absent
    assert (source / runtime.WRITER_CLAIM_NAME).exists()

