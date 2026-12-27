# -*- coding: utf-8 -*-
"""Use-time pairing of runner._RunRejected across the admission owner."""

from __future__ import annotations

from pathlib import Path

import pytest

import linkscope.pipeline.runner as runner_module
from linkscope.pipeline.diagnostics import FAILED_OPERATOR_MESSAGE, FailureSituation
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.status import ResultStatus


def test_run_rejected_rebind_after_admission_preparation_returns_failed_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replacement after _admission_calls() still becomes a failed PipelineResult."""
    original = runner_module._admission_calls
    rebound: list[type[BaseException]] = []

    def prepare_then_rebind():
        calls = original()

        class Replacement(Exception):
            pass

        monkeypatch.setattr(runner_module, "_RunRejected", Replacement)
        rebound.append(Replacement)
        return calls

    monkeypatch.setattr(runner_module, "_admission_calls", prepare_then_rebind)
    result = run_pipeline("   ", outdir=tmp_path)
    assert rebound
    assert runner_module._RunRejected is rebound[0]
    assert type(result) is PipelineResult
    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.EMPTY_URL
    assert result.error == "не заполнен URL сайта, выводить не из чего"
    assert result.generation_passed is False
    assert result.ran == ()
    assert result.skipped == ()
    assert result.report_path is None
    assert result.operator_message == FAILED_OPERATOR_MESSAGE
