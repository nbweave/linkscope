"""UNEXECUTED authoring-session regression source; no live credentials or requests."""

import getpass
import json
import os
import socket
import warnings

import pytest

from linkscope.launch import security, spec
from linkscope.launch.inputs import LaunchError


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refused(*args, **kwargs):
        raise AssertionError("Network forbidden in portable launch tests")
    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "create_connection", refused)


def example(**changes):
    data = dict(domain="example.com", geo="tier1", vertical="standard", source="fixture",
                output="deterministic", competitors=["a.example", "b.example", "c.example"])
    data.update(changes)
    return data


def test_secret_free_round_trip_and_reuse_in_new_directory(tmp_path):
    first = spec.save(example(), tmp_path / "first")
    value = spec.load(first)
    second = spec.save(value, tmp_path / "second")
    assert spec.load(second) == value
    assert "AHREFS_API_KEY" not in json.dumps(value)
    assert "approved" not in json.dumps(value)
    with pytest.raises(LaunchError):
        spec.save(value, first)


@pytest.mark.parametrize("field", ["AHREFS_API_KEY", "password", "approved", "extra_args", "force"])
def test_no_secret_or_authority_or_cli_escape_fields(field):
    with pytest.raises(LaunchError) as caught:
        spec.normalize(example(**{field: "private-value"}))
    assert "private-value" not in str(caught.value)


@pytest.mark.parametrize("changes", [
    {"geo": ["west", "ru"]}, {"geo": "auto"}, {"vertical": "BAD VERTICAL!"},
    {"version": True}, {"horizon": 0}, {"horizon": 121},
    {"competitors": []},
    {"competitors": ["a.example", "a.example", "c.example"]},
    {"competitors": ["example.com", "b.example", "c.example"]},
    {"output": "host", "client_budget": 500}, {"source": "ahrefs"}, {"backlink_sample_limit": 101},
    {"country_code": "US --force"}, {"exact_nonspam_row_budget": -1},
])
def test_validation_before_launch(changes):
    with pytest.raises(LaunchError):
        spec.normalize(example(**changes))


@pytest.mark.parametrize("source", ["fixture", "manual"])
def test_offline_launches_require_explicit_competitors(source):
    data = example(source=source, competitors=[])
    with pytest.raises(LaunchError, match="Offline launches need 3-6 explicit rivals. Blank-list provider discovery is a separately authorized Ahrefs action."):
        spec.normalize(data)


def test_ahrefs_permits_blank_competitors_for_discovery():
    data = example(
        source="ahrefs",
        competitors=[],
        country_code="US",
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
    )
    normalized = spec.normalize(data)
    assert normalized["competitors"] == []
    assert normalized["source"] == "ahrefs"


@pytest.mark.parametrize("source", ["fixture", "manual", "ahrefs"])
def test_saved_rebuild_requires_original_competitor_identity(tmp_path, source):
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    data = example(source=source, saved_from=str(old_dir), competitors=[])
    if source == "ahrefs":
        data.update(country_code="US", backlink_sample_limit=100, top_pages_limit=25, organic_keywords_limit=25)
    with pytest.raises(LaunchError, match="Saved rebuild needs the original explicit competitor identity."):
        spec.normalize(data)


def test_tld_never_supplies_market():
    data = example(domain="example.ru")
    del data["geo"]
    with pytest.raises(LaunchError, match="Missing essentials: geo"):
        spec.normalize(data)


def test_proposal_is_data_not_operator_authority():
    data = example(context={"geo": {"status": "proposed", "reason": "TLD is only a hint.", "evidence": ["Operator context pending."]}})
    value = spec.normalize(data)
    assert value["context"]["geo"]["status"] == "proposed"
    assert "permit" not in value


def test_non_tty_never_calls_getpass(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: False)
    monkeypatch.setattr(getpass, "getpass", lambda *a: pytest.fail("getpass reached"))
    with pytest.raises(LaunchError):
        security.hidden_key()


def test_getpass_warning_blocks_echo_fallback(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    def fallback(*args):
        warnings.warn("echo fallback", getpass.GetPassWarning)
        pytest.fail("echoed input must never be read")
    monkeypatch.setattr(getpass, "getpass", fallback)
    with pytest.raises(LaunchError, match="no echoed fallback"):
        security.hidden_key()


def test_offline_environment_never_prompts_or_inherits_secrets(monkeypatch):
    monkeypatch.setenv("AHREFS_API_KEY", "dummy-not-live")
    monkeypatch.setenv("UNRELATED_TOKEN", "dummy-other")
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("offline key prompt"))
    with security.child_environment() as (env, redact):
        assert "AHREFS_API_KEY" not in env and "UNRELATED_TOKEN" not in env
        assert redact("offline") == "offline"
    assert env == {}
    assert os.environ["AHREFS_API_KEY"] == "dummy-not-live"


def test_authority_precedes_existing_key_and_cannot_be_reused(monkeypatch):
    monkeypatch.setenv("AHREFS_API_KEY", "dummy-not-live")
    scope = {"action": "discovery", "subjects": ["example.com"]}
    with pytest.raises(LaunchError):
        with security.child_environment(live=True, scope=scope):
            pytest.fail("missing authority accepted")
    permit = security.Permit(spec.fingerprint(scope), security.time.monotonic())
    with security.child_environment(live=True, permit=permit, scope=scope) as (env, redact):
        assert env["AHREFS_API_KEY"] == "dummy-not-live"
        assert redact("error dummy-not-live") == "error [REDACTED]"
    assert env == {}
    with pytest.raises(LaunchError):
        with security.child_environment(live=True, permit=permit, scope=scope):
            pytest.fail("reused authority accepted")


def test_scope_drift_and_expired_permit_refused():
    scope = {"action": "discovery"}
    for permit, changed in (
        (security.Permit(spec.fingerprint(scope), security.time.monotonic()), {"action": "collection"}),
        (security.Permit(spec.fingerprint(scope), security.time.monotonic() - 301), scope),
    ):
        with pytest.raises(LaunchError):
            permit.consume(changed)


def test_interrupt_cleans_child_environment_and_preserves_parent(monkeypatch):
    monkeypatch.setenv("AHREFS_API_KEY", "dummy-not-live")
    scope = {"action": "collection"}
    permit = security.Permit(spec.fingerprint(scope), security.time.monotonic())
    with pytest.raises(KeyboardInterrupt):
        with security.child_environment(live=True, permit=permit, scope=scope) as (env, _):
            raise KeyboardInterrupt
    assert env == {}
    assert os.environ["AHREFS_API_KEY"] == "dummy-not-live"


def test_eof_and_declined_authority(monkeypatch):
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: (_ for _ in ()).throw(EOFError()))
    with pytest.raises(LaunchError, match="nothing was authorized"):
        security.authorize({"action": "discovery"})
    monkeypatch.setattr("builtins.input", lambda *a: "no")
    with pytest.raises(LaunchError, match="not authorized"):
        security.authorize({"action": "discovery"})
