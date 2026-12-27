"""UNEXECUTED regression sources. Foreign OS path checks are simulations only."""

import getpass
import json
import socket
import time
import warnings
from pathlib import Path

import pytest

from linkscope.launch import runtime, security, spec
from linkscope.launch.inputs import LaunchError, local_path, path_syntax, read_json, text


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refused(*args, **kwargs):
        raise AssertionError("Network forbidden")
    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "create_connection", refused)


def inputs(**changes):
    value = dict(domain="example.com", geo="tier1", vertical="standard", source="fixture",
                 output="deterministic", competitors=["a.example", "b.example", "c.example"])
    value.update(changes)
    return value


@pytest.mark.parametrize("raw", ["C:relative", "\\rooted", "C:/run:stream", "C:/CON.txt",
                                    "C:/LPT¹", "C:/trailing.", "//server/share/run",
                                    "\\\\?\\C:\\run"])
def test_windows_path_syntax_refusal_simulation(raw):
    """SIMULATION ONLY: exercise the actual pure syntax guard, not native I/O."""
    with pytest.raises(LaunchError):
        path_syntax(raw, windows=True)


@pytest.mark.parametrize("raw", ["C:/Проект с пробелами/run", "relative/Юникод run", "../new run"])
def test_windows_path_syntax_acceptance_simulation(raw):
    path_syntax(raw, windows=True)


@pytest.mark.parametrize(
    "raw",
    [
        # Bidi overrides, embeddings, isolates and marks (Cf)
        "a\u202eb",  # RLO: Right-to-Left Override
        "a\u202db",  # LRO: Left-to-Right Override
        "a\u202ab",  # LRE: Left-to-Right Embedding
        "a\u202bb",  # RLE: Right-to-Left Embedding
        "a\u202cb",  # PDF: Pop Directional Formatting
        "a\u2066b",  # LRI: Left-to-Right Isolate
        "a\u2067b",  # RLI: Right-to-Left Isolate
        "a\u2068b",  # FSI: First Strong Isolate
        "a\u2069b",  # PDI: Pop Directional Isolate
        "a\u200eb",  # LRM: Left-to-Right Mark
        "a\u200fb",  # RLM: Right-to-Left Mark
        "a\u061cb",  # ALM: Arabic Letter Mark
        # Invisible formatting (Cf)
        "a\u200bb",  # Zero-width space
        "a\u200cb",  # Zero-width non-joiner
        "a\u200db",  # Zero-width joiner
        "a\ufeffb",  # Zero-width no-break space / BOM
        # Control characters (Cc)
        "a\u0085b",  # Next Line (NEL)
        "a\x00b",    # Null byte
        "a\x1bb",    # Escape
        "a\x7fb",    # Delete
        "a\r\nb",    # CR LF within text
        # Surrogates (Cs)
        "a\ud800b",
    ],
)
def test_invisible_or_control_text_refused(raw):
    with pytest.raises(LaunchError):
        text(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "Обоснование контекста проверки",
        "Подтверждающие улики: выписка из реестра",
        "Проверка безопасности запуска",
        "Кириллический текст без управляющих символов",
    ],
)
def test_russian_text_accepted(raw):
    assert text(raw) == raw


def test_regular_file_check_precedes_read(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("nonregular input opened"))
    with pytest.raises(LaunchError, match="regular"):
        read_json(tmp_path / "input")


@pytest.mark.parametrize("method", ["is_symlink", "is_junction"])
def test_link_checks_precede_dot_normalization_simulation(monkeypatch, tmp_path, method):
    """SIMULATION ONLY: no OS junction privilege or symlink creation required."""
    monkeypatch.setattr(Path, method, lambda self: self.name == "redirect")
    with pytest.raises(LaunchError):
        local_path(tmp_path / "redirect" / ".." / "new run")


def test_approval_expiring_during_hidden_input_never_yields_key(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    scope = {"action": "discovery"}
    permit = security.Permit(spec.fingerprint(scope), now[0])
    def delayed_key():
        now[0] = 401.0
        return "dummy-key"
    monkeypatch.setattr(security, "hidden_key", delayed_key)
    with pytest.raises(LaunchError, match="Fresh authorization"):
        with security.child_environment(live=True, permit=permit, scope=scope):
            pytest.fail("expired approval admitted")
    assert permit.used


def test_getpass_unexpected_failure_does_not_expose_secret(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    monkeypatch.setattr(getpass, "getpass", lambda *a: (_ for _ in ()).throw(ValueError("dummy-key")))
    with pytest.raises(LaunchError) as caught:
        security.hidden_key()
    assert "dummy-key" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_adapter_arguments_are_accepted_by_actual_canonical_parser(tmp_path):
    from linkscope.pipeline.__main__ import build_parser

    run = spec.save(inputs(output="host", tariff_targets=dict(starter=1, standard=2, growth=3, scale=4)),
                    tmp_path / "Проект с пробелами")
    value = spec.load(run)
    args = runtime.pipeline_arguments(value, run, value["competitors"], run / "pipeline")
    parsed = build_parser().parse_args(args[3:])
    assert parsed.domain == "example.com"
    assert parsed.competitors == "a.example,b.example,c.example"
    assert parsed.delivery_level == "demo" and parsed.preflight_unknown == "warn"
    assert not parsed.force and not parsed.check_pages and not parsed.fetch_structure and not parsed.fetch_rdap
    assert Path(parsed.tariff_targets) == run / "tariff-targets.json"


def test_changed_narrative_identity_blocks_every_child(monkeypatch, tmp_path):
    run = spec.save(inputs(domain="client.example", output="host",
                           tariff_targets=dict(starter=1, standard=2, growth=3, scale=4)), tmp_path / "host")
    outdir = run / "pipeline"
    handoff = outdir / ".narrative-handoff"
    handoff.mkdir(parents=True)
    clock = {"deadline_unix": time.time() + 200}
    (outdir / "run-start.json").write_text(json.dumps(clock), encoding="utf-8")
    (handoff / "identity.json").write_text('{"invocation_id":"changed"}', encoding="utf-8")
    value = spec.load(run)
    state = dict(version=1, launch_sha256=spec.fingerprint(value), competitors=value["competitors"],
                 clock_sha256=spec.fingerprint(clock), identity_sha256=spec.fingerprint({"invocation_id": "original"}))
    (run / "host-state.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(runtime, "offline_invoke", lambda *a, **k: pytest.fail("stale child started"))
    with pytest.raises(LaunchError, match="identity or original clock changed"):
        runtime.finish(run)


def test_non_tty_live_start_cannot_use_existing_key_as_authority(monkeypatch, tmp_path):
    run = spec.save(inputs(source="ahrefs", country_code="US", backlink_sample_limit=100,
                           top_pages_limit=25, organic_keywords_limit=25), tmp_path / "live")
    monkeypatch.setenv("AHREFS_API_KEY", "dummy-key")
    monkeypatch.setattr(security, "terminal_available", lambda: False)
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("unapproved child"))
    with pytest.raises(LaunchError, match="local interactive terminal"):
        runtime.start(run)
    assert not (run / "pipeline").exists()


def test_russian_context_and_evidence_in_authorization_display(monkeypatch, capsys):
    monkeypatch.setattr(security, "terminal_available", lambda: True)

    def answer_challenge(prompt: str) -> str:
        prefix = "Type AUTHORIZE "
        idx = prompt.find(prefix)
        assert idx != -1
        nonce = prompt[idx + len(prefix) :].rstrip(": ")
        return f"AUTHORIZE {nonce}"

    monkeypatch.setattr("builtins.input", answer_challenge)

    russian_reason = "Обоснование контекста: плановая верификация доменов"
    russian_evidence = "Подтверждающие улики: выписка из реестра и сертификат"
    russian_rationale = "Обоснование проверки: соответствие регламенту безопасности"
    scope = {
        "action": "operator_competitor_review",
        "paid_requests": 0,
        "domain": "example.com",
        "context_reason": russian_reason,
        "evidence": [russian_evidence],
        "review_rationale": russian_rationale,
    }
    permit = security.authorize(scope)
    assert permit is not None
    assert permit.digest == spec.fingerprint(scope)

    captured = capsys.readouterr()
    # Russian context reason, evidence, and review rationale print as readable UTF-8
    assert russian_reason in captured.out
    assert russian_evidence in captured.out
    assert russian_rationale in captured.out
    # \u escapes for Cyrillic are not used
    assert "\\u" not in captured.out
    assert r"\u04" not in captured.out


def test_authorization_challenge_declined_fails_closed(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "DECLINED")
    scope = {
        "action": "discovery",
        "context_reason": "Обоснование",
    }
    with pytest.raises(LaunchError, match="Action not authorized"):
        security.authorize(scope)


def test_nonce_challenge_precedes_credential_access(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    getpass_called = False

    def fake_getpass(prompt):
        nonlocal getpass_called
        getpass_called = True
        return "super-secret-key"

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)

    scope = {"action": "discovery"}
    # Decline the authorization prompt
    monkeypatch.setattr("builtins.input", lambda prompt: "DECLINED")
    with pytest.raises(LaunchError, match="Action not authorized"):
        security.authorize(scope)
    assert not getpass_called

    # Entering child_environment without valid permit fails before reading any key
    with pytest.raises(LaunchError, match="Live credential access requires fresh exact authorization"):
        with security.child_environment(live=True, permit=None, scope=scope):
            pass
    assert not getpass_called


def test_fake_key_redaction_and_containment(monkeypatch, capsys):
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    fake_key = "fake_ahrefs_test_key_12345"
    monkeypatch.setenv("AHREFS_API_KEY", fake_key)

    scope = {"action": "discovery", "subjects": ["example.com"]}
    permit = security.Permit(spec.fingerprint(scope), security.time.monotonic())

    with security.child_environment(live=True, permit=permit, scope=scope) as (env, redact):
        # Key is contained only in child env dictionary
        assert env.get("AHREFS_API_KEY") == fake_key
        # Redaction replaces raw key and JSON-escaped key
        raw_msg = f"Network error connecting with {fake_key}"
        json_msg = json.dumps({"token": fake_key, "status": "failed"})
        assert redact(raw_msg) == "Network error connecting with [REDACTED]"
        assert redact(json_msg) == json.dumps({"token": "[REDACTED]", "status": "failed"})
        # Key must not have been leaked to stdout/stderr
        captured = capsys.readouterr()
        assert fake_key not in captured.out
        assert fake_key not in captured.err

    # Env dictionary is cleared on exit
    assert env == {}


def test_non_tty_and_echo_fallback_rejection(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: False)
    with pytest.raises(LaunchError, match="A local interactive terminal is required"):
        security.ask("prompt: ")
    with pytest.raises(LaunchError, match="Secure local terminal input is unavailable"):
        security.hidden_key()

    monkeypatch.setattr(security, "terminal_available", lambda: True)

    def echoed_getpass(prompt):
        warnings.warn("Echo fallback", getpass.GetPassWarning)
        return "leaked-secret"

    monkeypatch.setattr(getpass, "getpass", echoed_getpass)
    with pytest.raises(LaunchError, match="no echoed fallback is permitted"):
        security.hidden_key()

