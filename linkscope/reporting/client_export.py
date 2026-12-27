"""Explicit offline client export, independent of delivery and resume readiness.

The source report is immutable. Its SHA-256 and complete cell destination map
travel inside the workbook's custom properties, so the six-sheet presentation
can be reconciled without changing the sealed nine-sheet internal artifact.
"""

from __future__ import annotations

import hashlib
from io import BytesIO
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl
from openpyxl.packaging.custom import StringProperty

from linkscope.reporting.client_projection import CLIENT_SHEETS, client_text, project
from linkscope.reporting.errors import ReportError
from linkscope.reporting.workbook import (
    _formula_count,
    _same_literal_values,
    _workbook_values,
    build_workbook_with_diagnostics,
    validate_saved_report_workbook,
)

FORMAT_ID = "client-six-sheet-v1"


def _validate_projection(path: Path, projection) -> None:
    expected = _workbook_values(projection.output)
    for data_only in (False, True):
        wb = openpyxl.load_workbook(path, data_only=data_only, keep_links=False)
        try:
            if tuple(wb.sheetnames) != CLIENT_SHEETS or _formula_count(wb):
                raise ReportError("client workbook sheet/formula contract changed")
            if not _same_literal_values(expected, _workbook_values(wb)):
                raise ReportError("client workbook literals changed during serialization")
            _validate_bindings(wb, projection)
            _validate_charts(wb, projection.output)
        finally:
            wb.close()


def _validate_bindings(wb, projection) -> None:
    for (sheet, coord), (target_sheet, target_coord) in projection.bindings.items():
        wanted = client_text(projection.source[sheet][coord].value)
        got = wb[target_sheet][target_coord].value
        if not _same_literal_values({("cell", "value"): wanted}, {("cell", "value"): got}):
            raise ReportError(f"client workbook lost {sheet}!{coord}")


def _validate_charts(actual, expected) -> None:
    from openpyxl.xml.functions import tostring
    for expected_ws in expected:
        charts = actual[expected_ws.title]._charts
        if len(charts) != len(expected_ws._charts):
            raise ReportError("client workbook chart lost during serialization")
        for wanted, got in zip(expected_ws._charts, charts, strict=True):
            if tostring(wanted.to_tree()) != tostring(got.to_tree()):
                raise ReportError("client workbook chart bindings changed")


def export_client_workbook(source: str | Path, path: str | Path) -> Path:
    """Project a validated canonical workbook into six visible client worksheets."""
    source, path = Path(source), Path(path)
    if source.resolve() == path.resolve():
        raise ReportError("client export must not overwrite its canonical source")
    snapshot = source.read_bytes()
    payload = render_client_snapshot(snapshot)
    return _save_payload(payload, path)


def render_client_snapshot(snapshot: bytes) -> bytes:
    """Validate and project exactly these canonical bytes, without reopening any path."""
    validate_saved_report_workbook(BytesIO(snapshot))
    source_hash = hashlib.sha256(snapshot).hexdigest()
    original = openpyxl.load_workbook(BytesIO(snapshot), keep_links=False)
    try:
        projection = project(original)
        projection.output.custom_doc_props.append(StringProperty(name="ReportFormat", value=FORMAT_ID))
        projection.output.custom_doc_props.append(StringProperty(name="SourceWorkbookSHA256", value=source_hash))
        mapping = [[sheet, coord, target_sheet, target_coord]
                   for (sheet, coord), (target_sheet, target_coord) in projection.bindings.items()]
        projection.output.custom_doc_props.append(StringProperty(
            name="CellProjectionMap", value=json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))))
        output = BytesIO()
        projection.output.save(output)
        payload = output.getvalue()
        _validate_projection(BytesIO(payload), projection)
        return payload
    finally:
        original.close()
        if "projection" in locals():
            projection.output.close()


def _save_payload(payload: bytes, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, temporary = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
    os.close(fd)
    candidate = Path(temporary)
    try:
        candidate.write_bytes(payload)
        os.chmod(candidate, mode)
        os.replace(candidate, path)
    finally:
        candidate.unlink(missing_ok=True)
    return path


def build_client_workbook(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any],
    path: str | Path,
    *,
    diagnostics: Sequence[Mapping[str, Any]] = (),
    settings: Mapping[str, Any] | None = None,
    narrative_blocks: Mapping[str, str] | None = None,
) -> Path:
    """Render current canonical documents through the unchanged internal builder."""
    with tempfile.TemporaryDirectory(prefix="report-export-") as temporary:
        canonical = Path(temporary) / "report.xlsx"
        build_workbook_with_diagnostics(analysis, tariffs, forecast, plan, canonical,
                                       diagnostics=diagnostics, settings=settings,
                                       narrative_blocks=narrative_blocks)
        return export_client_workbook(canonical, path)
