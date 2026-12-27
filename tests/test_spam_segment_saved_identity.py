"""A saved output from other code is refused by --rebuild-saved before stage execution.

Contract: docs/agent-runs/SPAM-SEGMENT-REPORTING-20261005/contract.md, 7.2,
second bullet. Proven here: a code mismatch is refused before any stage runs;
the stage artifacts, manifest, binding, run-start record and lock bytes, and
the file set, are unchanged; run.json is replaced with the FAILED invocation
summary. Not claimed: that no file is written or that run.json is unchanged.
The code identity is the manifest's ``code_sha256``; it is made
to differ by wrapping the manifest's own tree hasher, never by editing a file.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from linkscope.pipeline import manifest as manifest_module
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import RECORDED_CLIENT_HOST

RIVALS = ["rival-a.example", "rival-b.example", "rival-c.example"]
SETTINGS = {"geo": "tier1", "vertical": "standard"}
MISMATCH = "run manifest mismatch (code); use a new outdir or --force"


def _run(outdir: Path, **route: object):
    return run_pipeline(RECORDED_CLIENT_HOST, RIVALS, dict(SETTINGS), outdir=outdir,
                        source="fixture", **route)


def _fingerprint(outdir: Path) -> dict[str, str]:
    return {str(p.relative_to(outdir)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(outdir.rglob("*")) if p.is_file()}


def _other_code(monkeypatch: pytest.MonkeyPatch) -> None:
    real = manifest_module._tree_hash

    def tree_hash(roots, *, suffixes, exclude_parts=None):
        value = real(roots, suffixes=suffixes, exclude_parts=exclude_parts)
        if exclude_parts and "tests" in exclude_parts:  # the code_sha256 call only
            return hashlib.sha256(("other code:" + value).encode()).hexdigest()
        return value

    monkeypatch.setattr(manifest_module, "_tree_hash", tree_hash)


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    outdir = tmp_path / "saved"
    built = _run(outdir)
    assert built.status is not ResultStatus.FAILED and (outdir / "raw.json").exists()
    assert (outdir / "run-manifest.json").exists()
    return outdir


def test_a_saved_output_from_other_code_is_refused_before_stage_execution(
    saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _fingerprint(saved)
    _other_code(monkeypatch)
    result = _run(saved, rebuild_saved=True)
    assert result.status is ResultStatus.FAILED
    assert MISMATCH in (result.error or "")
    after = _fingerprint(saved)
    # The refusal happens before stage execution, but it replaces run.json with
    # the FAILED invocation summary, so run.json is excluded from the byte check
    # and its FAILED status is asserted. Every stage artifact, the manifest, the
    # binding, the run-start record and the lock files stay byte-identical, and
    # no file appears or disappears.
    assert after.keys() == before.keys()
    assert {k: v for k, v in after.items() if k != "run.json"} == {
        k: v for k, v in before.items() if k != "run.json"}
    assert json.loads((saved / "run.json").read_text(encoding="utf-8"))["status"] == "FAILED"


def test_a_saved_output_from_unchanged_code_is_admitted(saved: Path) -> None:
    result = _run(saved, rebuild_saved=True)
    assert result.status is not ResultStatus.FAILED
    assert "mismatch" not in (result.error or "")
    assert result.provisional_report_path is not None
