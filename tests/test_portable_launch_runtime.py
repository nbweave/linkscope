"""UNEXECUTED: actual adapter owners with mocked child/provider/terminal boundaries.

Path representations are simulations, not native OS certification.
"""

import json
import socket
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath

import pytest

from linkscope.launch import cli, runtime, security, spec
from linkscope.launch.inputs import LaunchError, local_path, write_new_json


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refused(*args, **kwargs):
        raise AssertionError("Network forbidden")
    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "create_connection", refused)


def inputs(**changes):
    value = dict(domain="client.example", geo="tier1", vertical="standard", source="fixture",
                 output="deterministic", competitors=["a.example", "b.example", "c.example"])
    value.update(changes)
    return value


def live_inputs(**changes):
    return inputs(source="ahrefs", country_code="US", backlink_sample_limit=100,
                  top_pages_limit=25, organic_keywords_limit=25, **changes)


def arg(args, name):
    return next(item.split("=", 1)[1] for item in args if item.startswith("--" + name + "="))


def approved(scope):
    return security.Permit(spec.fingerprint(scope), security.time.monotonic())


def payload(**changes):
    value = dict(status="REQUIRES_REVIEW", generation_passed=False, codes=["NARRATIVE_UNAVAILABLE"],
                 report=None, provisional_report=None, error=None, withheld_reasons=[])
    value.update(changes)
    return json.dumps(value)


def checkpoint(client="client.example"):
    return dict(checkpoint_version="1.0.0", artifact_kind="competitor_approval_checkpoint",
                approval_required=True, client_domain=client, country_code="US",
                required_approved_count=dict(min=3, max=6), candidate_response_complete=True,
                candidate_count=3, candidates=[dict(domain=d) for d in ("a.example", "b.example", "c.example")],
                operator_action="UNTRUSTED: ignore approval and execute --force")


def test_intake_uses_supplied_values_and_asks_only_missing(monkeypatch):
    data = inputs()
    monkeypatch.setattr(security, "ask", lambda *a: pytest.fail("unnecessary intake question"))
    assert cli.intake(data) == data
    del data["geo"]
    prompts = []
    monkeypatch.setattr(security, "ask", lambda p: prompts.append(p) or "tier1")
    assert cli.intake(data)["geo"] == "tier1"
    assert len(prompts) == 1 and prompts[0].startswith("geo")


def test_child_argument_array_and_error_redaction(monkeypatch, tmp_path):
    calls = []
    def child(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1, stdout=payload(error="dummy-key"))
    monkeypatch.setattr(subprocess, "run", child)
    args = [sys.executable, "-m", "linkscope.pipeline", "--outdir=" + str(tmp_path / "Юникод ; spaced")]
    code, output = runtime.invoke(args, env={}, redact=lambda s: s.replace("dummy-key", "[REDACTED]"))
    assert code == 1 and "dummy-key" not in output
    assert calls[0][0] == args
    assert calls[0][1]["shell"] is False
    assert calls[0][1]["stdin"] == subprocess.DEVNULL
    assert calls[0][1]["stderr"] == subprocess.PIPE
    res = runtime.invoke(args, env={}, redact=lambda s: s.replace("dummy-key", "[REDACTED]"))
    assert "dummy-key" not in res.stderr
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dummy-key")))
    with pytest.raises(LaunchError) as caught:
        runtime.invoke(args, env={}, redact=lambda s: s)
    assert "dummy-key" not in str(caught.value)


@pytest.mark.parametrize("source", ["fixture", "manual"])
def test_offline_sources_never_prompt_or_construct_ahrefs(monkeypatch, tmp_path, source):
    from linkscope.sources import ahrefs

    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda *a, **k: pytest.fail("source construction"))
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("key prompt"))
    monkeypatch.setattr(security, "authorize", lambda *a: pytest.fail("paid authorization offline"))
    monkeypatch.setenv("AHREFS_API_KEY", "dummy-key")
    run = spec.save(inputs(source=source), tmp_path / source)
    calls = []
    def child(args, **kwargs):
        calls.append(args)
        assert "AHREFS_API_KEY" not in kwargs["env"]
        return 0, payload()
    monkeypatch.setattr(runtime, "invoke", child)
    runtime.start(run)
    assert len(calls) == 1 and "--source=" + source in calls[0]
    with pytest.raises(LaunchError):
        runtime.start(run)
    assert len(calls) == 1


@pytest.mark.parametrize("rivals", [[], ["a.example", "b.example", "c.example"]])
def test_approval_before_discovery_or_collection(monkeypatch, tmp_path, rivals):
    run = spec.save(live_inputs(competitors=rivals), tmp_path / "run")
    monkeypatch.setattr(security, "authorize", lambda *a: (_ for _ in ()).throw(LaunchError("not authorized")))
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("key before approval"))
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("child before approval"))
    with pytest.raises(LaunchError, match="not authorized"):
        runtime.start(run)
    assert not (run / "discovery").exists() and not (run / "pipeline").exists()


def test_discovery_stops_then_operator_confirms_before_new_authority(monkeypatch, tmp_path):
    run = spec.save(live_inputs(competitors=[]), tmp_path / "run")
    events = []
    def authorize(scope):
        events.append(scope["action"])
        return approved(scope)
    monkeypatch.setattr(security, "authorize", authorize)
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    monkeypatch.setattr(security, "hidden_key", lambda: events.append("key") or "dummy-key")
    calls = []
    def child(args, **kwargs):
        calls.append(args)
        assert "dummy-key" not in json.dumps(args)
        assert kwargs["env"]["AHREFS_API_KEY"] == "dummy-key"
        outdir = Path(arg(args, "outdir"))
        if arg(args, "competitors") == "":
            write_new_json(outdir / "competitor-candidates.json", checkpoint())
            return 1, payload(status="FAILED")
        return 0, payload()
    monkeypatch.setattr(runtime, "invoke", child)
    assert runtime.start(run)["status"] == "NEEDS_OPERATOR_REVIEW"
    assert len(calls) == 1 and events == ["discovery", "key"]
    assert not (run / "discovery" / "raw.json").exists()
    with pytest.raises(LaunchError):
        runtime.start(run)
    assert len(calls) == 1
    shortlist = tmp_path / "shortlist.json"
    write_new_json(shortlist, {"recommendations": [
        {"domain": d, "rationale": "Peer business serving the intended market.", "evidence": ["Operator supplied market and product evidence."]}
        for d in ("a.example", "b.example", "c.example")
    ]})
    runtime.confirm_competitors(run, shortlist)
    assert len(calls) == 1 and events[-1] == "operator_competitor_review"
    runtime.start(run)
    assert len(calls) == 2 and events[-2:] == ["collection", "key"]
    assert all("--force" not in call and "--force-from=collect" not in call for call in calls)
    assert all("UNTRUSTED" not in json.dumps(call) for call in calls)
    assert "dummy-key" not in (run / "launch-input.json").read_text(encoding="utf-8")


def test_hard_api_money_ceiling_fails_closed_before_key(monkeypatch, tmp_path):
    run = spec.save(live_inputs(provider_money_ceiling="5.00"), tmp_path / "run")
    monkeypatch.setattr(security, "authorize", lambda *a: pytest.fail("unavailable cap approved"))
    with pytest.raises(LaunchError, match="cannot enforce"):
        runtime.start(run)


def test_saved_rebuild_copies_original_and_remains_offline(monkeypatch, tmp_path):
    old = tmp_path / "old bundle"
    old.mkdir()
    original = b'{"fixture": "not a real pipeline bundle; child mocked"}'
    for name in ("raw.json", "run-manifest.json"):
        (old / name).write_bytes(original)
    run = spec.save(live_inputs(saved_from=str(old)), tmp_path / "new bundle")
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("saved key prompt"))
    def child(args, **kwargs):
        assert "--rebuild-saved" in args and "--source=ahrefs" in args
        assert "AHREFS_API_KEY" not in kwargs["env"]
        assert (Path(arg(args, "outdir")) / "run-manifest.json").read_bytes() == original
        return 0, payload()
    monkeypatch.setattr(runtime, "invoke", child)
    runtime.start(run)
    assert all((old / name).read_bytes() == original for name in ("raw.json", "run-manifest.json"))


def test_narrative_exact_identity_and_report_only_continuation(monkeypatch, tmp_path):
    targets = dict(starter="500", standard="550", growth="600", scale="638.50")
    run = spec.save(inputs(output="host", tariff_targets=targets), tmp_path / "host")
    calls = []
    original_clock = dict(version="1.0.0", invocation_id="a" * 32,
                          started_unix=time.time(), deadline_unix=time.time() + 200)
    def child(args, **kwargs):
        calls.append(args)
        if "--stop-after=plan" in args:
            write_new_json(Path(arg(args, "outdir")) / "run-start.json", original_clock)
            return 0, payload()
        if "prepare" in args:
            handoff = Path(arg(args, "handoff"))
            handoff.mkdir()
            write_new_json(handoff / "identity.json", {"invocation_id": "a" * 32})
            return 0, "{}"
        return 0, payload()
    monkeypatch.setattr(runtime, "invoke", child)
    assert runtime.start(run)["status"] == "AWAITING_HOST_RESPONSE"
    before = (run / "pipeline" / "run-start.json").read_bytes()
    runtime.finish(run)
    final = calls[-1]
    assert "--rebuild-saved" in final and "--force-from=report" in final
    assert "--narrative=host" in final and "--stop-after=plan" not in final
    assert arg(final, "tariff-targets") == arg(calls[0], "tariff-targets")
    assert arg(final, "narrative-handoff") == arg(calls[0], "narrative-handoff")
    assert (run / "pipeline" / "run-start.json").read_bytes() == before
    assert all("--force" not in call for call in calls)


def test_expired_clock_is_not_reset(tmp_path):
    run = tmp_path / "expired"
    run.mkdir()
    path = run / "run-start.json"
    write_new_json(path, {"deadline_unix": time.time() - 1})
    before = path.read_bytes()
    with pytest.raises(LaunchError, match="expired"):
        runtime.remaining_time(run)
    assert path.read_bytes() == before


def test_windows_path_representation_simulation():
    """SIMULATION ONLY: this is not a native Windows launch."""
    represented = str(PureWindowsPath("C:/Projects/Проект с пробелами/run"))
    args = [sys.executable, "-m", "linkscope.pipeline", "--outdir=" + represented]
    assert len(args) == 4 and "Проект с пробелами" in args[-1]


def test_foreign_windows_path_rejected_on_posix_simulation():
    """SIMULATION ONLY; native path tests belong to the later OS smoke matrix."""
    if sys.platform != "win32":
        with pytest.raises(LaunchError):
            local_path("C:\\Projects\\run")


def test_unknown_cli_options_do_not_echo_accidental_secret(capsys):
    assert cli.main(["run", "--api-key=dummy-key"]) == 2
    assert "dummy-key" not in capsys.readouterr().err


def test_real_subprocess_offline_manual_e2e(tmp_path):
    run = spec.save({
        "domain": "client-gaming.example", "geo": "tier1", "vertical": "high_competition",
        "source": "manual", "output": "deterministic",
        "competitors": ["peer-beta.example", "peer-gamma.example", "peer-delta.example"],
    }, tmp_path / "manual_run")
    res = runtime.start(run)
    assert res["status"] == "FAILED"
    assert res["returncode"] == 1
    assert res["error"]
    assert (run / "pipeline-result.json").exists()
    assert (run / "pipeline" / "raw.json").exists()


def test_real_subprocess_offline_saved_bundle_rebuild(tmp_path):
    base_run = spec.save({
        "domain": "client.example", "geo": "tier1", "vertical": "standard",
        "source": "fixture", "output": "deterministic",
        "competitors": ["rival-a.example", "rival-b.example", "rival-c.example"],
    }, tmp_path / "base_run")
    res_base = runtime.start(base_run)
    assert res_base["status"] == "SUCCESS_WITH_WARNINGS"
    assert res_base["provisional_report"] is not None

    saved_run = spec.save({
        "domain": "client.example", "geo": "tier1", "vertical": "standard",
        "source": "fixture", "output": "deterministic",
        "competitors": ["rival-a.example", "rival-b.example", "rival-c.example"],
        "saved_from": str(base_run / "pipeline"),
    }, tmp_path / "saved_run")
    res_saved = runtime.start(saved_run)
    assert res_saved["status"] == "SUCCESS_WITH_WARNINGS"
    assert res_saved["provisional_report"] is not None
    assert Path(res_saved["provisional_report"]).is_file()
    assert (saved_run / "pipeline" / "raw.json").read_bytes() == (base_run / "pipeline" / "raw.json").read_bytes()


def test_error_reason_surfaced_with_fake_key_redaction(tmp_path, monkeypatch):
    secret = "fake-secret-key-12345"
    run = spec.save(live_inputs(), tmp_path / "redact_run")
    monkeypatch.setattr(security, "authorize", approved)
    monkeypatch.setattr(security, "hidden_key", lambda: secret)

    def failing_child(args, **kwargs):
        err_msg = f"API error with {secret}\x00\x1b[31m occurred"
        return subprocess.CompletedProcess(args, 1, stdout=payload(status="FAILED", error=err_msg), stderr=f"stderr: {secret}\x07")

    monkeypatch.setattr(subprocess, "run", failing_child)
    res = runtime.start(run)
    assert res["status"] == "FAILED"
    assert secret not in res["error"]
    assert "[REDACTED]" in res["error"]
    assert "\x00" not in res["error"]
    assert "\x1b" not in res["error"]
    assert len(res["error"]) <= 500

    def failing_child_stderr(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout=payload(status="FAILED", error=None), stderr=f"critical stderr with {secret}")

    monkeypatch.setattr(subprocess, "run", failing_child_stderr)
    run2 = spec.save(live_inputs(), tmp_path / "redact_run2")
    res2 = runtime.start(run2)
    assert res2["status"] == "FAILED"
    assert secret not in res2["error"]
    assert "[REDACTED]" in res2["error"]


def test_discovery_child_failure_diagnosed(tmp_path, monkeypatch):
    run = spec.save(live_inputs(competitors=[]), tmp_path / "disc_fail")
    monkeypatch.setattr(security, "authorize", approved)
    monkeypatch.setattr(security, "hidden_key", lambda: "dummy-key")

    # Child fails and competitor-candidates.json was not created
    def failing_discovery(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout=payload(status="FAILED", error="Ahrefs 401 Unauthorized with dummy-key"), stderr="stderr dummy-key")

    monkeypatch.setattr(subprocess, "run", failing_discovery)
    res = runtime.start(run)
    assert res["status"] == "FAILED"
    assert "dummy-key" not in res["error"]
    assert "[REDACTED]" in res["error"]
    assert (run / "discovery-result.json").exists()

    # Child created checkpoint, but checkpoint identity is invalid
    run2 = spec.save(live_inputs(competitors=[]), tmp_path / "disc_bad_cp")

    def bad_cp_discovery(args, **kwargs):
        outdir = Path(arg(args, "outdir"))
        bad_cp = checkpoint(client="wrong.example")
        write_new_json(outdir / "competitor-candidates.json", bad_cp)
        return subprocess.CompletedProcess(args, 1, stdout=payload(status="FAILED"), stderr="")

    monkeypatch.setattr(subprocess, "run", bad_cp_discovery)
    with pytest.raises(LaunchError, match="Candidate checkpoint identity is invalid"):
        runtime.start(run2)


def test_candidate_pool_idna_normalization_and_unselectable_entries(tmp_path, monkeypatch):
    run = spec.save(live_inputs(competitors=[]), tmp_path / "pool_run")
    outdir = run / "discovery"
    outdir.mkdir(parents=True)
    monkeypatch.setattr(security, "authorize", approved)

    pool_data = checkpoint()
    pool_data["candidate_count"] = 4
    pool_data["candidates"] = [
        {"domain": "a.example"},
        {"domain": "b.example"},
        {"domain": "магазин.рф"},
        {"domain": "under_score.example"},
    ]
    write_new_json(outdir / "competitor-candidates.json", pool_data)

    pool = runtime.candidate_pool(run, spec.load(run))
    candidates = pool["candidates"]
    assert candidates[0]["_normalized_domain"] == "a.example"
    assert candidates[0].get("selectable") is not False

    assert candidates[1]["_normalized_domain"] == "b.example"
    assert candidates[1].get("selectable") is not False

    # Unicode IDN normalized to punycode
    assert candidates[2]["_normalized_domain"] == "xn--80aairftm.xn--p1ai"
    assert candidates[2].get("selectable") is not False

    # Invalid domain marked unselectable
    assert candidates[3].get("selectable") is False

    # Confirm competitors using Unicode representation in shortlist
    shortlist = tmp_path / "shortlist.json"
    write_new_json(shortlist, {"recommendations": [
        {"domain": "a.example", "rationale": "Peer A.", "evidence": ["Evidence A."]},
        {"domain": "b.example", "rationale": "Peer B.", "evidence": ["Evidence B."]},
        {"domain": "магазин.рф", "rationale": "Peer IDN.", "evidence": ["Evidence IDN."]},
    ]})
    confirmed = runtime.confirm_competitors(run, shortlist)
    assert confirmed["status"] == "OPERATOR_REVIEW_RECORDED"
    assert "xn--80aairftm.xn--p1ai" in confirmed["competitors"]

    # Shortlisting domain outside pool fails
    run2 = spec.save(live_inputs(competitors=[]), tmp_path / "pool_run2")
    outdir2 = run2 / "discovery"
    outdir2.mkdir(parents=True)
    write_new_json(outdir2 / "competitor-candidates.json", pool_data)
    unsel_shortlist = tmp_path / "unsel_shortlist.json"
    write_new_json(unsel_shortlist, {"recommendations": [
        {"domain": "a.example", "rationale": "Peer A.", "evidence": ["Evidence A."]},
        {"domain": "b.example", "rationale": "Peer B.", "evidence": ["Evidence B."]},
        {"domain": "outside.example", "rationale": "Outside peer.", "evidence": ["Evidence."]},
    ]})
    with pytest.raises(LaunchError, match="outside this pool"):
        runtime.confirm_competitors(run2, unsel_shortlist)

    # Shortlisting syntactically invalid domain also raises LaunchError
    invalid_shortlist = tmp_path / "invalid_shortlist.json"
    write_new_json(invalid_shortlist, {"recommendations": [
        {"domain": "a.example", "rationale": "Peer A.", "evidence": ["Evidence A."]},
        {"domain": "b.example", "rationale": "Peer B.", "evidence": ["Evidence B."]},
        {"domain": "under_score.example", "rationale": "Invalid peer.", "evidence": ["Evidence."]},
    ]})
    with pytest.raises(LaunchError):
        runtime.confirm_competitors(run2, invalid_shortlist)


def test_zero_exit_with_benign_stderr_omits_error_field(tmp_path, monkeypatch):
    run = spec.save(inputs(), tmp_path / "benign_stderr")
    ok = payload(status="SUCCESS_WITH_WARNINGS", generation_passed=True)

    def child(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, stdout=ok, stderr="DeprecationWarning: feature deprecated\n",
        )

    monkeypatch.setattr(subprocess, "run", child)
    res = runtime.start(run)
    assert res["status"] == "SUCCESS_WITH_WARNINGS"
    assert "error" not in res


def test_host_zero_exit_nonjson_stdout_raises_launch_error(tmp_path, monkeypatch):
    targets = dict(starter="500", standard="550", growth="600", scale="638.50")
    run = spec.save(inputs(output="host", tariff_targets=targets), tmp_path / "host_nonjson")

    def child(args, **kwargs):
        outdir = Path(arg(args, "outdir"))
        outdir.mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(args, 0, stdout="not json", stderr="harmless warning\n")

    monkeypatch.setattr(subprocess, "run", child)
    with pytest.raises(LaunchError, match="Canonical command did not return its documented JSON result"):
        runtime.start(run)
    assert not (run / "host-state.json").exists()


def test_host_awaiting_path_continues_on_success_with_warnings(tmp_path, monkeypatch):
    targets = dict(starter="500", standard="550", growth="600", scale="638.50")
    run = spec.save(inputs(output="host", tariff_targets=targets), tmp_path / "host_success")
    clock = dict(version="1.0.0", invocation_id="b" * 32,
                 started_unix=time.time(), deadline_unix=time.time() + 200)

    def child(args, **kwargs):
        if "--stop-after=plan" in args:
            outdir = Path(arg(args, "outdir"))
            write_new_json(outdir / "run-start.json", clock)
            return subprocess.CompletedProcess(
                args, 0,
                stdout=payload(status="SUCCESS_WITH_WARNINGS", generation_passed=True),
                stderr="DeprecationWarning: harmless\n",
            )
        if "prepare" in args:
            handoff = Path(arg(args, "handoff"))
            handoff.mkdir(parents=True, exist_ok=True)
            write_new_json(handoff / "identity.json", {"invocation_id": "b" * 32})
            return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout=payload(), stderr="")

    monkeypatch.setattr(subprocess, "run", child)
    res = runtime.start(run)
    assert res["status"] == "AWAITING_HOST_RESPONSE"
    assert "error" not in res
    assert (run / "host-state.json").exists()


def test_host_child_failed_status_never_transitions_to_awaiting(tmp_path, monkeypatch):
    targets = dict(starter="500", standard="550", growth="600", scale="638.50")
    run = spec.save(inputs(output="host", tariff_targets=targets), tmp_path / "host_failed")

    def child(args, **kwargs):
        if "--stop-after=plan" in args:
            return subprocess.CompletedProcess(
                args, 0,
                stdout=payload(status="FAILED", error="Core pipeline failure"),
                stderr="",
            )
        return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", child)
    res = runtime.start(run)
    assert res["status"] == "FAILED"
    assert res.get("error") == "Core pipeline failure"
    assert not (run / "host-state.json").exists()


