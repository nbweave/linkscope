"""SEO intake defaults to host authoring; saved identities stay explicit."""

import json
import time
from pathlib import Path

import pytest

from linkscope.launch import cli, runtime, security, spec
from linkscope.launch.inputs import LaunchError, read_json, write_new_json


def _seed(**changes):
    value = dict(
        domain="client.example", geo="tier1", vertical="standard", source="fixture",
        competitors=["a.example", "b.example", "c.example"],
        tariff_targets=dict(starter="500", standard="550", growth="600", scale="638.50"),
    )
    value.update(changes)
    return value


def test_intake_defaults_to_host_without_output_question_or_input_mutation(monkeypatch):
    seed = _seed()
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("unnecessary question"))
    result = cli.intake(seed)
    assert result["output"] == "host"
    assert "output" not in seed


def test_default_host_omits_operator_targets_when_no_budget_was_supplied(monkeypatch, capsys):
    seed = _seed()
    del seed["tariff_targets"]
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("no-budget intake requested monetary targets"))
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("key during intake"))
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("work during intake"))
    result = cli.intake(seed)
    assert result["output"] == "host"
    assert "tariff_targets" not in result and "client_budget" not in result
    assert "tariff_targets" not in seed
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("mode", ["deterministic", "host", "fake"])
def test_explicit_output_is_preserved_in_intake_and_saved_identity(monkeypatch, tmp_path, mode):
    seed = _seed(output=mode)
    if mode == "deterministic":
        del seed["tariff_targets"]
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("explicit mode was replaced"))
    value = cli.intake(seed)
    run = spec.save(value, tmp_path / mode)
    assert spec.load(run)["output"] == mode
    assert read_json(run / "launch-input.json")["output"] == mode


@pytest.mark.parametrize("mode", [None, False, True, [], {}, "", " ", "automatic", "private-key"])
def test_invalid_explicit_output_never_uses_default(monkeypatch, mode):
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("invalid output prompted"))
    with pytest.raises(LaunchError) as caught:
        cli.intake(_seed(output=mode))
    assert "private-key" not in str(caught.value)


def test_default_is_persisted_but_missing_saved_output_is_not_repaired(monkeypatch, tmp_path):
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("unnecessary question"))
    run = spec.save(cli.intake(_seed()), tmp_path / "host")
    saved = read_json(run / "launch-input.json")
    assert saved["output"] == "host"
    del saved["output"]
    path = run / "launch-input.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(LaunchError, match="Missing essentials: output"):
        spec.load(run)
    assert path.read_bytes() == before


def test_default_host_stops_at_handoff_without_key_provider_or_finished_report(monkeypatch, tmp_path):
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("unnecessary question"))
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("offline key prompt"))
    monkeypatch.setattr(security, "authorize", lambda *a: pytest.fail("offline paid permission"))
    run = spec.save(cli.intake(_seed()), tmp_path / "host")
    calls = []

    def child(args, **kwargs):
        calls.append(args)
        assert "AHREFS_API_KEY" not in kwargs["env"]
        if "--stop-after=plan" in args:
            outdir = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--outdir=")))
            write_new_json(outdir / "run-start.json", dict(
                version="1.0.0", invocation_id="a" * 32,
                started_unix=time.time(), deadline_unix=time.time() + 200,
            ))
            return 0, '{"status":"REQUIRES_REVIEW","report":null,"provisional_report":null}'
        assert "prepare" in args and "--provider=host" in args
        handoff = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--handoff=")))
        handoff.mkdir()
        write_new_json(handoff / "identity.json", {"invocation_id": "a" * 32})
        return 0, "{}"

    monkeypatch.setattr(runtime, "invoke", child)
    result = runtime.start(run)
    assert result["status"] == "AWAITING_HOST_RESPONSE"
    assert result["report"] is None and result["provisional_report"] is None
    assert result["client_approved"] is False
    assert len(calls) == 2
    assert "--stop-after=plan" in calls[0]
    assert not (run / "pipeline" / "report.xlsx").exists()


def test_explicit_deterministic_still_runs_without_host_or_tariff_targets(monkeypatch, tmp_path):
    seed = _seed(output="deterministic")
    del seed["tariff_targets"]
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("unnecessary question"))
    run = spec.save(cli.intake(seed), tmp_path / "deterministic")
    calls = []

    def child(args, **kwargs):
        calls.append(args)
        assert "AHREFS_API_KEY" not in kwargs["env"]
        return 0, '{"status":"REQUIRES_REVIEW","report":null,"provisional_report":null}'

    monkeypatch.setattr(runtime, "invoke", child)
    result = runtime.start(run)
    assert result["status"] != "AWAITING_HOST_RESPONSE"
    assert len(calls) == 1
    assert "--stop-after=plan" not in calls[0]
    assert not (run / "host-state.json").exists()
