"""Portable wrapper regression source. Execution in authoring session: UNEXECUTED.

All runtime/provider seams added by this lane are mocked; no paid fixtures.
"""

import json
import sys
from decimal import Decimal

import pytest

from linkscope.launch.inputs import (
    LaunchError,
    domain,
    integer,
    money,
    new_directory,
    read_json,
    tariff_targets,
    write_new_json,
)


@pytest.mark.parametrize("raw, expected", [
    ("HTTPS://WWW.Example.COM/", "example.com"),
    ("пример.рф", "xn--e1afmkfd.xn--p1ai"),
    ("rival.example.", "rival.example"),
])
def test_domain_normalization(raw, expected):
    assert domain(raw) == expected


@pytest.mark.parametrize("raw", [
    "--force", "example.com --force", "a.example\nb.example", "127.0.0.1",
    "https://user:secret@example.com/", "https://example.com/?key=secret",
    "example.com:443", "example.com/path", "a..example", "-a.example",
    "file://example.com", "a.example\\evil", "localhost",
])
def test_unsafe_domains_are_rejected_without_echo(raw):
    with pytest.raises(LaunchError) as caught:
        domain(raw)
    assert raw not in str(caught.value)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("raw", [True, "NaN", "Infinity", -1, 0, "1.001", "1e999"])
def test_money_bounds(raw):
    with pytest.raises(LaunchError):
        money(raw)


def test_exact_targets_are_money_not_invented_quantities():
    assert money(Decimal("1.20")) == "1.20"
    assert tariff_targets(dict(starter=1, standard=2, growth=3, scale=4))["scale"] == "4.00"
    for bad in ({"minimum": 1}, dict(starter=2, standard=1, growth=3, scale=4)):
        with pytest.raises(LaunchError):
            tariff_targets(bad)


def test_boolean_is_not_integer():
    with pytest.raises(LaunchError):
        integer(True, 0, 10)


def test_unicode_spaced_paths_and_exclusive_creation(tmp_path):
    run = new_directory(tmp_path / "Проект с пробелами")
    record = run / "launch-input.json"
    write_new_json(record, {"version": 1, "domain": "example.com"})
    assert read_json(record) == {"version": 1, "domain": "example.com"}
    before = record.read_bytes()
    with pytest.raises(LaunchError):
        write_new_json(record, {})
    with pytest.raises(LaunchError):
        new_directory(run)
    assert record.read_bytes() == before


@pytest.mark.parametrize("payload", ['{"x":1,"x":2}', '{"x":NaN}', '['])
def test_strict_json(tmp_path, payload):
    path = tmp_path / "input.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(LaunchError):
        read_json(path)


def test_json_size_boundary(tmp_path):
    path = tmp_path / "input.json"
    path.write_text('"' + "x" * 100 + '"', encoding="utf-8")
    with pytest.raises(LaunchError):
        read_json(path, max_bytes=32)


@pytest.mark.parametrize("currency", [None, False, True, 0, [], {}, "", "EURO"])
def test_invalid_explicit_currency_is_not_defaulted(currency):
    from linkscope.launch import spec

    value = dict(domain="example.com", geo="tier1", vertical="standard", source="fixture",
                 output="deterministic", competitors=["a.example", "b.example", "c.example"])
    assert spec.normalize(value)["currency"] == "USD"
    with pytest.raises(LaunchError, match="Currency must be"):
        spec.normalize({**value, "currency": currency})


def test_intake_rejects_unvalidated_currency_before_print_or_money_prompt(monkeypatch, capsys):
    from linkscope.launch import cli, security

    value = dict(domain="example.com", geo="tier1", vertical="standard", source="fixture",
                 output="host", competitors=["a.example", "b.example", "c.example"],
                 currency="dummy-key")
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("prompt before validation"))
    with pytest.raises(LaunchError) as caught:
        cli.intake(value)
    captured = capsys.readouterr()
    assert "dummy-key" not in captured.out + captured.err + str(caught.value)


def test_case_normalized_source_still_asks_for_its_missing_scope(monkeypatch):
    from linkscope.launch import cli, security

    value = dict(domain="example.com", geo="TIER1", vertical="Standard", source="AHREFS",
                 output="DETERMINISTIC", competitors=[])
    answers = iter(["US", "100", "25", "25"])
    prompts = []
    monkeypatch.setattr(security, "ask", lambda prompt: prompts.append(prompt) or next(answers))
    result = cli.intake(value)
    assert result["source"] == "ahrefs" and result["geo"] == "tier1"
    assert result["country_code"] == "US"
    assert result["backlink_sample_limit"] == 100
    assert result["top_pages_limit"] == result["organic_keywords_limit"] == 25
    assert len(prompts) == 4 and prompts[0].startswith("Intended market")


@pytest.mark.parametrize("changed_file", ["launch-input.json", "tariff-targets.json"])
def test_files_changed_during_hidden_input_cannot_start_a_child(monkeypatch, tmp_path, capsys, changed_file):
    from linkscope.launch import runtime, security, spec

    value = dict(domain="example.com", geo="tier1", vertical="standard", source="ahrefs",
                 output="host", competitors=["a.example", "b.example", "c.example"],
                 country_code="US", backlink_sample_limit=100, top_pages_limit=25,
                 organic_keywords_limit=25, tariff_targets=dict(starter=1, standard=2, growth=3, scale=4))
    run = spec.save(value, tmp_path / "changed during prompt")
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    monkeypatch.setattr(security, "authorize", lambda scope: security.Permit(
        spec.fingerprint(scope), security.time.monotonic()))
    def hidden_input():
        path = run / changed_file
        payload = read_json(path)
        if changed_file == "launch-input.json":
            payload["currency"] = "EUR"
        else:
            payload = dict(starter="10.00", standard="20.00", growth="30.00", scale="40.00")
        path.write_text(json.dumps(payload), encoding="utf-8")
        return "dummy-key"
    monkeypatch.setattr(security, "hidden_key", hidden_input)
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("changed inputs admitted"))
    with pytest.raises(LaunchError) as caught:
        runtime.start(run)
    assert not (run / "pipeline").exists()
    assert not (run / "pipeline-attempt.json").exists()
    assert "AHREFS_API_KEY" not in security.os.environ
    captured = capsys.readouterr()
    assert "dummy-key" not in str(caught.value) + captured.out + captured.err


def test_stream_reconfiguration_utf8_backslashreplace(monkeypatch):
    from linkscope.launch import cli

    class MockStream:
        def __init__(self):
            self.reconfigured = None

        def reconfigure(self, **kwargs):
            self.reconfigured = kwargs

        def write(self, s):
            pass

        def flush(self):
            pass

    mock_stdout = MockStream()
    mock_stderr = MockStream()
    monkeypatch.setattr(sys, "stdout", mock_stdout)
    monkeypatch.setattr(sys, "stderr", mock_stderr)

    code = cli.main(["prepare", "--invalid-argument"])
    assert code == 2
    assert mock_stdout.reconfigured == {"encoding": "utf-8", "errors": "backslashreplace"}
    assert mock_stderr.reconfigured == {"encoding": "utf-8", "errors": "backslashreplace"}


def test_stream_reconfiguration_handles_missing_reconfigure(monkeypatch):
    import io
    from linkscope.launch import cli

    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())

    code = cli.main(["prepare", "--invalid-argument"])
    assert code == 2


def test_prepare_default_outdir_outside_repo_in_home(monkeypatch, tmp_path):
    from pathlib import Path
    from linkscope.launch import cli

    fake_home = tmp_path / "userhome"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    input_file = tmp_path / "valid-input.json"
    input_file.write_text(json.dumps({
        "version": 1,
        "domain": "example.com",
        "geo": "tier1",
        "vertical": "standard",
        "source": "fixture",
        "output": "deterministic",
        "competitors": ["a.example", "b.example", "c.example"],
    }), encoding="utf-8")

    code = cli.main(["prepare", "--input", str(input_file)])
    assert code == 0

    runs_dir = fake_home.resolve() / ".linkscope" / "runs"
    assert runs_dir.exists()
    runs = list(runs_dir.iterdir())
    assert len(runs) == 1
    assert runs[0].name.startswith("run-")
    assert (runs[0] / "launch-input.json").exists()


def test_prepare_preserves_explicit_outdir(tmp_path):
    from linkscope.launch import cli

    input_file = tmp_path / "valid-input.json"
    input_file.write_text(json.dumps({
        "version": 1,
        "domain": "example.com",
        "geo": "tier1",
        "vertical": "standard",
        "source": "fixture",
        "output": "deterministic",
        "competitors": ["a.example", "b.example", "c.example"],
    }), encoding="utf-8")

    custom_out = tmp_path / "explicit_run"
    code = cli.main(["prepare", "--input", str(input_file), "--outdir", str(custom_out)])
    assert code == 0
    assert (custom_out / "launch-input.json").exists()


def test_prepare_explicit_outdir_non_overwrite(tmp_path):
    from linkscope.launch import cli

    input_file = tmp_path / "valid-input.json"
    input_file.write_text(json.dumps({
        "version": 1,
        "domain": "example.com",
        "geo": "tier1",
        "vertical": "standard",
        "source": "fixture",
        "output": "deterministic",
        "competitors": ["a.example", "b.example", "c.example"],
    }), encoding="utf-8")

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    (existing_dir / "conflict.txt").write_text("conflict")

    code = cli.main(["prepare", "--input", str(input_file), "--outdir", str(existing_dir)])
    assert code == 2


def test_intake_decomposed_prompts_and_helpers(monkeypatch):
    from linkscope.launch import cli, security

    answers = iter([
        "example.com",  # domain
        "tier1",        # geo
        "standard",     # vertical
        "fixture",      # source
        "a.example, b.example, c.example", # competitors
    ])
    prompts = []
    monkeypatch.setattr(security, "ask", lambda p: prompts.append(p) or next(answers))

    result = cli.intake({"output": "deterministic"})
    assert result["domain"] == "example.com"
    assert result["geo"] == "tier1"
    assert result["vertical"] == "standard"
    assert result["source"] == "fixture"
    assert result["output"] == "deterministic"
    assert result["competitors"] == ["a.example", "b.example", "c.example"]
    assert len(prompts) == 5


def test_intake_rejects_unknown_launch_fields():
    from linkscope.launch import cli

    with pytest.raises(LaunchError, match="Use only documented nonsecret launch fields."):
        cli.intake({"unknown_field": "val"})
