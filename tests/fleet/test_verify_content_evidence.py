# -*- coding: utf-8 -*-
"""The verification sequence counts a loopback run only when every fetch test ran."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.verify_content_evidence import loopback_complete, loopback_counts


def _junit(path: Path, **counts: int) -> Path:
    attrs = " ".join(f'{k}="{v}"' for k, v in {"tests": 5, "failures": 0, "errors": 0, "skipped": 0, **counts}.items())
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest" {attrs}/></testsuites>')
    return path


def test_a_complete_loopback_run_counts(tmp_path: Path) -> None:
    assert loopback_complete(loopback_counts(_junit(tmp_path / "ok.xml")))


@pytest.mark.parametrize("counts", [{"skipped": 1}, {"failures": 1}, {"errors": 1}, {"tests": 0}])
def test_a_skip_failure_error_or_empty_run_never_counts(tmp_path: Path, counts: dict[str, int]) -> None:
    assert not loopback_complete(loopback_counts(_junit(tmp_path / "bad.xml", **counts)))


def test_counts_are_summed_over_every_suite(tmp_path: Path) -> None:
    path = tmp_path / "two.xml"
    path.write_text('<testsuites><testsuite tests="3" failures="0" errors="0" skipped="0"/>'
                    '<testsuite tests="2" failures="0" errors="0" skipped="1"/></testsuites>')
    assert loopback_counts(path) == {"tests": 5, "failures": 0, "errors": 0, "skipped": 1}


class _Run:
    def __init__(self, code: int) -> None:
        self.returncode = code
        self.stdout = ""


def _fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, gate: int = 0, suite: int = 0,
          collected: int = 5, **counts: int) -> list[list[str]]:
    import tools.verify_content_evidence as vce

    calls: list[list[str]] = []
    report = tmp_path / "loopback.xml"
    monkeypatch.setattr(vce, "dependencies_present", lambda: True)
    monkeypatch.setattr(vce, "REPORT", report)
    monkeypatch.setattr(vce, "collected", lambda _python: collected)

    def run(cmd: list[str], **_kwargs: object) -> _Run:
        calls.append(cmd)
        if cmd[1] == "tools/verify.py":
            return _Run(gate)
        _junit(report, **counts)
        return _Run(suite)

    monkeypatch.setattr(vce.subprocess, "run", run)
    return calls


def test_the_sequence_passes_only_when_both_steps_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tools.verify_content_evidence import main

    _fake(monkeypatch, tmp_path)
    assert main([]) == 0


@pytest.mark.parametrize(("kwargs", "code"), [({"gate": 3}, 3), ({"skipped": 1}, 1), ({"collected": 6}, 1),
                                              ({"suite": 1}, 1)])
def test_a_failed_gate_a_skip_or_a_short_run_fails_the_sequence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                                 kwargs: dict, code: int) -> None:
    from tools.verify_content_evidence import main

    _fake(monkeypatch, tmp_path, **kwargs)
    assert main([]) == code


def test_skipping_the_gate_is_reported_as_incomplete(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tools.verify_content_evidence import main

    calls = _fake(monkeypatch, tmp_path)
    assert main(["--skip-gate"]) == 2
    assert all(cmd[1] != "tools/verify.py" for cmd in calls)


def test_step_two_ignores_inherited_pytest_options(monkeypatch: pytest.MonkeyPatch) -> None:
    import tools.verify_content_evidence as vce

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k robots")
    assert "PYTEST_ADDOPTS" not in vce._clean_env()


def test_a_missing_dependency_group_stops_the_sequence_with_the_setup_step(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import tools.verify_content_evidence as vce

    calls = _fake(monkeypatch, tmp_path)
    monkeypatch.setattr(vce, "dependencies_present", lambda: False)
    assert vce.main([]) == 3 and calls == []
    assert "uv sync --frozen --group content-evidence" in capsys.readouterr().out
