"""A named fixture run refuses a client whose pages the recorded cases do not hold.

The recorded offline cases serve client.example pages, queries and anchors for
any target. A cold usability run for remont-spb.example produced a bound
workbook whose plan sheets were mostly client.example rows. A fixture run chosen
by name or by default now refuses such a client before any run output is
written, on every route: fresh, resume, force-from, rebuild-saved, launcher
saved_from and finish. Programmatic callers that inject a source object own that
choice, and manual raw data is per target, so neither is checked here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from linkscope.launch import runtime, spec
from linkscope.launch.inputs import LaunchError
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import RECORDED_CLIENT_HOST, FixtureSource, recorded_client_refusal

ROOT = Path(__file__).resolve().parents[1]
RIVALS = ["a.example", "b.example", "c.example"]
REFUSAL = "holds recorded data for client.example only"
STAGE_FILES = ("raw.json", "classified.json", "analysis.json", "tariffs.json",
               "forecast.json", "plan.json", "report.xlsx")


def test_a_named_fixture_run_for_another_client_is_refused_before_collection(tmp_path: Path) -> None:
    result = run_pipeline("remont-spb.example", RIVALS, {"geo": "tier2", "vertical": "standard", "currency": "EUR"},
                          outdir=tmp_path / "run", source="fixture")
    assert result.status is ResultStatus.FAILED
    assert REFUSAL in (result.error or "") and "remont-spb.example" in (result.error or "")
    assert result.provisional_report_path is None and result.report_path is None
    for name in STAGE_FILES + ("run-manifest.json", "run-start.json"):
        assert not (tmp_path / "run" / name).exists(), name


def test_the_default_source_is_checked_as_the_fixture(tmp_path: Path) -> None:
    result = run_pipeline("remont-spb.example", RIVALS, {"geo": "emerging", "vertical": "standard"},
                          outdir=tmp_path / "run")
    assert result.status is ResultStatus.FAILED and REFUSAL in (result.error or "")
    assert not (tmp_path / "run" / "run-manifest.json").exists()


def _foreign_bundle(tmp_path: Path) -> Path:
    # An injected source object is the caller's choice, which builds the bundle
    # that a named route must then refuse to render.
    outdir = tmp_path / "bundle"
    built = run_pipeline("remont-spb.example", RIVALS, {"geo": "emerging", "vertical": "standard"},
                         outdir=outdir, source=FixtureSource())
    assert built.status is not ResultStatus.FAILED and (outdir / "raw.json").exists()
    return outdir


def _digest(outdir: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(outdir.iterdir()) if p.is_file()}


@pytest.mark.parametrize("route", [{}, {"force_from": "classify"}, {"force_from": "report"},
                                   {"rebuild_saved": True}])
def test_an_existing_foreign_bundle_is_not_rendered_by_a_named_route(
    route: dict, tmp_path: Path
) -> None:
    outdir = _foreign_bundle(tmp_path)
    before = _digest(outdir)
    result = run_pipeline("remont-spb.example", RIVALS, {"geo": "emerging", "vertical": "standard"},
                          outdir=outdir, source="fixture", **route)
    assert result.status is ResultStatus.FAILED and REFUSAL in (result.error or "")
    after = _digest(outdir)
    assert {k: v for k, v in after.items() if k != "run.json"} == {
        k: v for k, v in before.items() if k != "run.json"}


def test_the_recorded_client_keeps_its_fixture_run(tmp_path: Path) -> None:
    result = run_pipeline(RECORDED_CLIENT_HOST, ["rival-a.example", "rival-b.example", "rival-c.example"],
                          {"geo": "tier1", "vertical": "standard"}, outdir=tmp_path / "run", source="fixture")
    assert result.status is not ResultStatus.FAILED
    assert result.provisional_report_path is not None


@pytest.mark.parametrize("domain", ["client.example", "WWW.Client.Example", "https://client.example/"])
def test_the_recorded_host_is_recognised_after_normalisation(domain: str) -> None:
    assert recorded_client_refusal(domain) is None


@pytest.mark.parametrize("domain", ["remont-spb.example", "client.example.ru", "sub.client.example", ""])
def test_any_other_client_gets_the_refusal(domain: str) -> None:
    message = recorded_client_refusal(domain)
    assert message is not None and REFUSAL in message


def test_the_cli_returns_the_refusal_and_writes_no_stage_output(tmp_path: Path) -> None:
    outdir = tmp_path / "cli"
    proc = subprocess.run(
        [sys.executable, "-m", "linkscope.pipeline", "--domain", "remont-spb.example",
         "--competitors", ",".join(RIVALS), "--geo", "emerging", "--vertical", "standard",
         "--source", "fixture", "--outdir", str(outdir)],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode != 0
    document = json.loads(proc.stdout.splitlines()[0])
    assert document["status"] == "FAILED" and REFUSAL in document["error"]
    assert document["ran"] == [] and not (outdir / "raw.json").exists()


def test_the_cli_refuses_a_saved_rebuild_of_a_foreign_bundle(tmp_path: Path) -> None:
    outdir = _foreign_bundle(tmp_path)
    before = _digest(outdir)
    proc = subprocess.run(
        [sys.executable, "-m", "linkscope.pipeline", "--rebuild-saved", "--domain", "remont-spb.example",
         "--competitors", ",".join(RIVALS), "--geo", "emerging", "--vertical", "standard",
         "--source", "fixture", "--outdir", str(outdir)],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode != 0
    assert REFUSAL in json.loads(proc.stdout.splitlines()[0])["error"]
    after = _digest(outdir)
    assert {k: v for k, v in after.items() if k != "run.json"} == {
        k: v for k, v in before.items() if k != "run.json"}


def _launch_inputs(domain: str) -> dict:
    return dict(domain=domain, geo="emerging", vertical="standard", source="fixture", output="deterministic",
                competitors=RIVALS)


def test_the_launcher_refuses_before_starting_a_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = spec.save(_launch_inputs("remont-spb.example"), tmp_path / "run")
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("child started"))
    with pytest.raises(LaunchError, match=REFUSAL):
        runtime.start(run)
    assert not (run / "pipeline").exists()


def test_the_launcher_still_starts_the_recorded_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = spec.save(_launch_inputs(RECORDED_CLIENT_HOST), tmp_path / "run")
    calls: list[list[str]] = []

    def child(args: list[str], **_kwargs: object) -> tuple[int, str]:
        calls.append(args)
        return 1, json.dumps({"status": "FAILED", "generation_passed": False, "codes": [],
                              "report": None, "provisional_report": None, "delivery_level": "demo",
                              "withheld_reasons": ["RUN_FAILED"], "client_approved": False})

    monkeypatch.setattr(runtime, "invoke", child)
    try:
        runtime.start(run)
    except LaunchError:
        pass
    assert len(calls) == 1 and "--source=fixture" in calls[0]


def test_the_launcher_refuses_a_saved_rebuild_before_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _foreign_bundle(tmp_path)
    run = spec.save(dict(_launch_inputs("remont-spb.example"), saved_from=str(bundle)), tmp_path / "run")
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("child started"))
    monkeypatch.setattr(runtime, "copy_saved", lambda *a, **k: pytest.fail("bundle copied"))
    with pytest.raises(LaunchError, match=REFUSAL):
        runtime.start(run)
    assert not (run / "pipeline").exists()


def test_the_launcher_refuses_finish_before_any_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = {"starter": "20000", "standard": "40000", "growth": "60000", "scale": "80000"}
    run = spec.save(dict(_launch_inputs("remont-spb.example"), output="host", tariff_targets=targets),
                    tmp_path / "run")
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("child started"))
    with pytest.raises(LaunchError, match=REFUSAL):
        runtime.finish(run)


def test_the_manual_source_is_per_target_and_not_checked_here(tmp_path: Path) -> None:
    result = run_pipeline("remont-spb.example", RIVALS, {"geo": "emerging", "vertical": "standard"},
                          outdir=tmp_path / "run", source="manual")
    assert REFUSAL not in (result.error or "")


def test_an_injected_source_object_is_not_checked_by_the_named_selection(tmp_path: Path) -> None:
    # Scope boundary only: a caller that passes a source object owns that choice.
    result = run_pipeline("other.example", RIVALS, {"geo": "tier1", "vertical": "standard"},
                          outdir=tmp_path / "run", source=FixtureSource())
    assert REFUSAL not in (result.error or "")
