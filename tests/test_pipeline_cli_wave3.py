"""CLI event and wire contracts, without constructing a live transport."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
from itertools import product
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from linkscope.pipeline import __main__ as cli
from linkscope.modules import pagecheck, rdap, structure


FLAGS = ("--check-pages", "--fetch-structure", "--fetch-rdap")
NAMES = ("page", "structure", "rdap")
BASE_ARGS = [
    "--domain", "client.example", "--outdir", "out", "--geo", "emerging",
    "--vertical", "standard", "--source", "fixture",
]


def run_case(monkeypatch, flags=(True, True, True), *, fail_open=None,
             fail_close=None, fail_run=None, extra=(), status="SUCCESS"):
    events = []
    observed = {}
    stdout, stderr = StringIO(), StringIO()

    def constructor(name):
        def acquire():
            events.append(("open", name))
            if name == fail_open:
                raise cli.PipelineError("open-" + name)

            def close():
                events.append(("close", name, stdout.getvalue(), stderr.getvalue()))
                if name == fail_close:
                    raise RuntimeError("close-" + name)

            return SimpleNamespace(name=name, close=close)
        return acquire

    for module, attribute, name in (
        (pagecheck, "HttpxPageTransport", "page"),
        (structure, "HttpxStructureTransport", "structure"),
        (rdap, "HttpxRdapTransport", "rdap"),
    ):
        monkeypatch.setattr(module, attribute, constructor(name))

    def run(*args, **kwargs):
        events.append(("run",))
        observed.update(args=args, kwargs=kwargs)
        if fail_run == "pipeline":
            raise cli.PipelineError("launch")
        if fail_run == "value":
            raise ValueError("launch")
        return SimpleNamespace(
            run_id="case", status=cli.ResultStatus(status), generation_passed=False,
            ran=("collect",), skipped=("plan",), codes=lambda: {"Z", "A"},
            error=None, report_path=None, provisional_report_path=Path("out/report.xlsx"),
            delivery_level="demo", withheld_reasons=("provisional",),
        )

    monkeypatch.setattr(cli, "run_pipeline", run)
    argv = BASE_ARGS + [flag for flag, enabled in zip(FLAGS, flags, strict=True) if enabled]
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            outcome = ("return", cli.main(argv + list(extra)))
        except BaseException as exc:
            outcome = ("raise", type(exc).__name__, str(exc))
    return outcome, events, observed, stdout.getvalue(), stderr.getvalue()


@pytest.mark.parametrize("flags", list(product((False, True), repeat=3)))
def test_transport_acquisition_and_forward_cleanup(monkeypatch, flags):
    outcome, events, observed, out, err = run_case(monkeypatch, flags)
    names = [name for name, enabled in zip(NAMES, flags, strict=True) if enabled]
    assert outcome == ("return", 0)
    assert events == (
        [("open", name) for name in names] + [("run",)]
        + [("close", name, "", "") for name in names]
    )
    kwargs = observed["kwargs"]
    assert (kwargs["page_transport"] is not None) == flags[0]
    assert ("structure_transport" in kwargs["settings"]) == flags[1]
    assert ("rdap_transport" in kwargs["settings"]) == flags[2]
    assert observed["args"] == ("client.example", None)
    assert err == ""
    payload = json.loads(out)
    assert list(payload) == [
        "run_id", "status", "generation_passed", "ran", "skipped", "codes",
        "error", "report", "provisional_report", "delivery_level", "withheld_reasons",
    ]
    assert payload["codes"] == ["A", "Z"]
    assert payload["report"] is None
    assert payload["provisional_report"] == "out/report.xlsx"


@pytest.mark.parametrize("name", NAMES)
def test_partial_acquisition_closes_only_predecessors_after_error_output(monkeypatch, name):
    outcome, events, observed, out, err = run_case(monkeypatch, fail_open=name)
    index = NAMES.index(name)
    assert outcome == ("return", 1)
    assert observed == {}
    assert events[:index + 1] == [("open", item) for item in NAMES[:index + 1]]
    assert events[index + 1:] == [
        ("close", item, cli.FAILED_OPERATOR_MESSAGE + "\n", "open-" + name + "\n")
        for item in NAMES[:index]
    ]
    assert out == cli.FAILED_OPERATOR_MESSAGE + "\n"
    assert err == "open-" + name + "\n"


@pytest.mark.parametrize("fail_run", [None, "pipeline", "value"])
@pytest.mark.parametrize("name", NAMES)
def test_closer_failure_stops_forward_cleanup_and_keeps_exception_precedence(
    monkeypatch, fail_run, name
):
    outcome, events, _, out, err = run_case(
        monkeypatch, fail_close=name, fail_run=fail_run
    )
    assert outcome == ("raise", "RuntimeError", "close-" + name)
    closed = [event[1] for event in events if event[0] == "close"]
    assert closed == list(NAMES[:NAMES.index(name) + 1])
    assert out == (cli.FAILED_OPERATOR_MESSAGE + "\n" if fail_run == "pipeline" else "")
    assert err == ("launch\n" if fail_run == "pipeline" else "")


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--client-budget", "bad", "--k", "worse"], "invalid number: bad"),
        (["--k", "bad", "--page-checks", "absent"], "invalid number: bad"),
    ],
)
def test_argument_conversion_fails_after_acquisition_before_runner(monkeypatch, extra, message):
    outcome, events, observed, out, err = run_case(monkeypatch, extra=extra)
    assert outcome == ("raise", "SystemExit", message)
    assert observed == {}
    assert [event[:2] for event in events] == (
        [("open", name) for name in NAMES] + [("close", name) for name in NAMES]
    )
    assert out == err == ""


@pytest.mark.parametrize("status", ["SUCCESS", "SUCCESS_WITH_WARNINGS", "REQUIRES_REVIEW", "FAILED"])
def test_status_output_is_after_cleanup(monkeypatch, status):
    outcome, events, _, out, err = run_case(monkeypatch, status=status)
    assert outcome == ("return", int(status == "FAILED"))
    assert all(event[2:] == ("", "") for event in events if event[0] == "close")
    lines = out.splitlines()
    assert json.loads(lines[0])["status"] == status
    assert lines[1:] == ([cli.FAILED_OPERATOR_MESSAGE] if status == "FAILED" else [])
    assert err == ""


def test_explicit_controls_and_zero_department_use_are_forwarded(monkeypatch, tmp_path):
    checks = tmp_path / "checks.json"
    checks.write_text('[{"url":"https://client.example/"}]', encoding="utf-8")
    extra = [
        "--competitors", " a.example, b.example ,c.example", "--client-budget", "1.25",
        "--k", "2.5", "--dept-daily-use", "0", "--page-checks", str(checks),
        "--country-code", "RU", "--region", "Moscow", "--language-code", "ru",
        "--priority-pages", "u,v", "--anchor-wishes", "x,y", "--excluded-link-types", "pbn",
        "--backlink-sample-limit", "100", "--top-pages-limit", "25",
        "--organic-keywords-limit", "25", "--exact-nonspam-row-budget", "123",
        "--force-from", "plan", "--stop-after", "report", "--no-monotonicity",
    ]
    outcome, _, observed, _, _ = run_case(monkeypatch, extra=extra)
    assert outcome == ("return", 0)
    assert observed["args"] == ("client.example", ["a.example", "b.example", "c.example"])
    kwargs = observed["kwargs"]
    assert kwargs["client_budget"] == Decimal("1.25")
    assert kwargs["k"] == Decimal("2.5")
    assert kwargs["settings"]["dept_daily_use"] == 0
    assert kwargs["page_checks"] == [{"url": "https://client.example/"}]
    assert kwargs["priority_pages"] == ["u", "v"]
    assert kwargs["anchor_wishes"] == ["x", "y"]
    assert kwargs["excluded_link_types"] == ["pbn"]
    assert kwargs["exact_nonspam_row_budget"] == 123
    assert kwargs["force_from"] == "plan"
    assert kwargs["stop_after"] == "report"
    assert kwargs["monotonicity"] is False
