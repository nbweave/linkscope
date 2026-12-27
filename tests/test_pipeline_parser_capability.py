"""Contained parser capability must be admitted before any source construction."""

from __future__ import annotations

import pytest

from linkscope.pagereads import evidence
from linkscope.pipeline import _admission, runner
from linkscope.pipeline.status import ResultStatus
from tests.donor_read_fakes import CLIENT, POLICY_ID, RIVALS, pipeline_settings


@pytest.mark.parametrize("backend,resource", [("posix-resource", True), ("windows-job", False)])
def test_usable_containment_with_html_is_admitted(monkeypatch, backend, resource):
    monkeypatch.setattr(_admission, "_module_findable", lambda name: name == "html5lib" or resource)
    monkeypatch.setattr(evidence, "parser_backend_capability", lambda: {"available": True, "backend": backend})
    assert _admission._parser_dependency_refusal() is None


@pytest.mark.parametrize("capability", [
    None, [], {}, {"available": True}, {"available": 1, "backend": "windows-job"},
    {"available": "true", "backend": "windows-job"},
    {"available": False, "backend": "windows-job", "reason": "cleanup unconfirmed"},
    {"available": True, "backend": "unbounded"},
])
def test_unsupported_or_ambiguous_containment_refuses_before_source(monkeypatch, tmp_path, capability):
    monkeypatch.setattr(_admission, "_module_findable", lambda _name: True)
    monkeypatch.setattr(evidence, "parser_backend_capability", lambda: capability)
    calls = []

    def forbidden_source(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("source constructed before parser admission")

    monkeypatch.setattr(runner, "resolve_source", forbidden_source)
    result = runner.run_pipeline(CLIENT, list(RIVALS), pipeline_settings(POLICY_ID),
                                 source="ahrefs", outdir=tmp_path, stop_after="collect")
    assert result.status is ResultStatus.FAILED
    assert calls == []
    assert not (tmp_path / "raw.json").exists()


def test_missing_html_refuses_without_even_probing_backend(monkeypatch):
    monkeypatch.setattr(_admission, "_module_findable", lambda name: name != "html5lib")
    monkeypatch.setattr(evidence, "parser_backend_capability", lambda: pytest.fail("backend probed without HTML"))
    assert _admission._parser_dependency_refusal() is not None


def test_posix_requires_its_limits_module(monkeypatch):
    monkeypatch.setattr(_admission, "_module_findable", lambda name: name == "html5lib")
    monkeypatch.setattr(evidence, "parser_backend_capability", lambda: {"available": True, "backend": "posix-resource"})
    assert _admission._parser_dependency_refusal() is not None


def test_capability_failure_uses_fixed_refusal(monkeypatch):
    monkeypatch.setattr(_admission, "_module_findable", lambda _name: True)

    def fail():
        raise RuntimeError("private probe details")

    monkeypatch.setattr(evidence, "parser_backend_capability", fail)
    refusal = _admission._parser_dependency_refusal()
    assert refusal is not None and "private probe details" not in refusal
