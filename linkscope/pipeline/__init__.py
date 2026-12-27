# -*- coding: utf-8 -*-
"""Statuses, diagnostics, stage graph.

run_pipeline is imported from linkscope.pipeline.runner, not from here:
otherwise analysis -> pipeline -> runner -> analysis is a cycle.
Stage bodies: steps.py. Shared helpers: support.py.
"""

from linkscope.pipeline.diagnostics import Diagnostic, DiagnosticCollector, map_status
from linkscope.pipeline.logging import RunLog, new_run_id
from linkscope.pipeline.stages import (
    STAGE_ORDER,
    STAGE_OUTPUT,
    PipelineError,
)
from linkscope.pipeline.status import (
    REQUIRED_RAISE_SITES,
    DiagnosticCode,
    ResultStatus,
)

__all__ = [
    "Diagnostic",
    "DiagnosticCode",
    "DiagnosticCollector",
    "PipelineError",
    "REQUIRED_RAISE_SITES",
    "ResultStatus",
    "RunLog",
    "STAGE_ORDER",
    "STAGE_OUTPUT",
    "map_status",
    "new_run_id",
]
