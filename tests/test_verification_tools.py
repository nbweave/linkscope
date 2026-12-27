"""The development gate must fail closed and never disguise partial verification."""

from __future__ import annotations

import socket

import pytest
from tools import offline_tests, verify


@pytest.mark.parametrize("event", sorted(offline_tests._NETWORK_EVENTS))
def test_network_guard_blocks_each_connection_or_name_resolution_event(event):
    original_socket_type = socket.socket
    with pytest.raises(RuntimeError, match="Offline test guard blocked"):
        offline_tests._deny_network(event, ())
    assert socket.socket is original_socket_type
    offline_tests._deny_network("compile", ())


def test_offline_runner_installs_guard_before_pytest(monkeypatch):
    import pytest as pytest_module

    order = []
    monkeypatch.setattr(offline_tests.sys, "addaudithook", lambda hook: order.append(hook))

    def run(args):
        assert order == [offline_tests._deny_network]
        assert args == ["-q", "one_test.py"]
        return 5

    monkeypatch.setattr(pytest_module, "main", run)
    assert offline_tests.main(["-q", "one_test.py"]) == 5


@pytest.mark.parametrize("failed_gate", range(3))
def test_static_gate_failure_stops_before_tests(monkeypatch, failed_gate):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return 7 if len(calls) == failed_gate + 1 else 0

    monkeypatch.setattr(verify, "_run", run)
    assert verify.main([]) == 7
    assert len(calls) == failed_gate + 1


def test_quick_gate_never_claims_or_runs_tests(monkeypatch):
    calls = []
    monkeypatch.setattr(verify, "_run", lambda command, **kwargs: calls.append(command) or 0)
    assert verify.main(["--quick"]) == 0
    assert len(calls) == 3
    assert all("coverage" not in command for command in calls)


@pytest.mark.parametrize("failed_step", [3, 4, 5, 6, None])
def test_full_gate_propagates_test_coverage_or_export_failures(monkeypatch, tmp_path, failed_step):
    calls = []
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    def run(command, **kwargs):
        calls.append(command)
        return 9 if len(calls) - 1 == failed_step else 0

    monkeypatch.setattr(verify, "_run", run)
    assert verify.main([]) == (0 if failed_step is None else 9)
    assert len(calls) == (5 if failed_step == 4 else 7)
    assert "tools/offline_tests.py" in calls[3]
    assert not list((tmp_path / "artifacts/verification").glob("coverage-*"))
