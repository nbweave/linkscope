"""Organic keywords through the pipeline: partial status stays visible, a bad body stops the run.

A malformed keywords body raises SourceResponseError in the source.
linkscope/collect/telemetry.py fetch turns a non-HTTP response error such as
SourceResponseError into CollectIncompleteError, the documented rule for
malformed bodies (typed refusals and collection errors pass through unchanged). The whole
collection then fails, so no raw.json and no report of any kind is written.
The vendor call itself succeeded and was charged, so its units stay in the
ledger and in the run log. A later run in the same directory collects afresh.
"""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl

from linkscope.pipeline.diagnostics import DiagnosticCollector
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline.support import ingest_diagnostics
from linkscope.reporting.warnings import sheet_warnings
from linkscope.sources.ahrefs import AhrefsSource
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, block_sockets
from tests.test_collect import AHREFS_DAY, RIVALS3
from tests.test_organic_keywords_strict import CLIENT, ROW, _collect

RIVALS = list(RIVALS3)


def make_source(transport: FakeTransport) -> AhrefsSource:
    return AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
    )


KEYWORDS_PATH = "/v3/site-explorer/organic-keywords"
OPTIONS = dict(
    geo="tier1",
    vertical="standard",
    country_code="US",
    stop_after="collect",
    settings={"preflight_unknown": "skip"},
)


def test_the_warning_sheet_shows_the_client_as_partial_when_an_earlier_note_wins(
    tmp_path: Path,
) -> None:
    # Five fixture donors against the default limit of 100: the short-sample
    # note is written first and keeps its detail; the keyword-only row still
    # adds the client to the same entry, and the sheet shows that entry.
    result, _ = _collect({"keywords": [ROW, {"keyword": "только ключ"}]}, tmp_path, sample_limit=100)
    entry = next(d for d in result.document["diagnostics"] if d["code"] == "API_PARTIAL_DATA")
    assert "classification unique donor sample" in entry["detail"]
    assert CLIENT in entry["subjects"]

    collector = DiagnosticCollector()
    ingest_diagnostics(collector, result.document["diagnostics"])
    sheet = sheet_warnings(openpyxl.Workbook(), [item.to_dict() for item in collector.collect()])
    rows = [row for row in sheet.iter_rows(min_row=4, values_only=True) if row[0]]
    partial = [row for row in rows if row[0] == "API_PARTIAL_DATA"]
    assert len(partial) == 1
    code, subject, description = partial[0]
    assert CLIENT in str(subject).split(",")
    assert description == "Часть исходных данных не получена. Уточните недостающие сведения."


def _run(outdir: Path, transport: FakeTransport):
    source = make_source(transport)
    with block_sockets():
        return run_pipeline(CLIENT, RIVALS, outdir=outdir, source=source, **OPTIONS), source


def test_a_malformed_keywords_body_stops_the_run_without_any_report(tmp_path: Path) -> None:
    outdir = tmp_path / "run"
    bad = FakeTransport.for_case("healthy")
    bad.override("GET", KEYWORDS_PATH, body={})
    result, source = _run(outdir, bad)

    assert result.status is ResultStatus.FAILED
    assert "organic_keywords" in (result.error or "")
    assert "SourceResponseError" in (result.error or "")
    assert not (outdir / "raw.json").exists()
    run = json.loads((outdir / "run.json").read_text(encoding="utf-8"))
    assert run["status"] == "FAILED"
    assert run["report"] is None and run["provisional_report"] is None
    assert not list(outdir.glob("*.xlsx"))

    # The body arrived with HTTP 200 and was charged; the ledger keeps it.
    keywords = [entry for entry in source.ledger if entry.endpoint == "organic-keywords"]
    assert len(keywords) == 1 and keywords[0].failed is False
    assert (keywords[0].measured_units or 0) > 0
    assert run["log"]["units_spent"] >= keywords[0].measured_units


def test_a_later_run_in_the_same_directory_collects_afresh(tmp_path: Path) -> None:
    outdir = tmp_path / "run"
    bad = FakeTransport.for_case("healthy")
    bad.override("GET", KEYWORDS_PATH, body={})
    _run(outdir, bad)

    result, _ = _run(outdir, FakeTransport.for_case("healthy"))
    assert result.status is not ResultStatus.FAILED
    raw = json.loads((outdir / "raw.json").read_text(encoding="utf-8"))
    assert len(raw["client"]["organic_keywords"]) == 5
