# -*- coding: utf-8 -*-
"""DR-04: one writer per output directory, and nothing the loser may touch."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from linkscope.pipeline import outdir_lock
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.outdir_lock import (
    WRITER_CLAIM_NAME,
    OutdirBusyError,
    claim_outdir_writer,
)
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

REPO_ROOT = Path(__file__).resolve().parents[2]
CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")

# The autouse fixture below only guards the pytest process. Child processes
# get the same discipline explicitly: no inherited key, and the socket block
# installed before anything that could reach a transport is imported.
CHILD_PREAMBLE = """
import sys
sys.path.insert(0, sys.argv[1])
from tests.offline_ahrefs import block_sockets
_blocked = block_sockets()
_blocked.__enter__()
"""


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("AHREFS_API_KEY", None)
    return env


def _spawn(script: str, *args: str, **kwargs: object) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", CHILD_PREAMBLE + textwrap.dedent(script),
         str(REPO_ROOT), *args],
        env=_child_env(),
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _settings() -> dict:
    return {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "monotonicity": True,
        "horizon": 12,
        "country_code": "US",
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "tariff_targets": {
            "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
        },
    }


def _run(outdir: Path, **kwargs: object) -> PipelineResult:
    return run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=outdir,
        source=FixtureSource(),
        **kwargs,  # type: ignore[arg-type]
    )


# --- the claim primitive -------------------------------------------------


def test_second_claim_on_the_same_directory_is_refused(tmp_path: Path) -> None:
    with claim_outdir_writer(tmp_path):
        with pytest.raises(OutdirBusyError, match="claimed by another run"):
            claim_outdir_writer(tmp_path)


def test_claim_is_released_on_normal_and_exceptional_exit(tmp_path: Path) -> None:
    with claim_outdir_writer(tmp_path):
        pass
    claim_outdir_writer(tmp_path).release()

    with pytest.raises(RuntimeError, match="injected"):
        with claim_outdir_writer(tmp_path):
            raise RuntimeError("injected body failure")

    # Both exits must have freed the directory for the next writer.
    claim_outdir_writer(tmp_path).release()


def test_release_is_idempotent(tmp_path: Path) -> None:
    claim = claim_outdir_writer(tmp_path)
    assert claim.held
    claim.release()
    assert not claim.held
    claim.release()
    claim_outdir_writer(tmp_path).release()


def test_claim_follows_directory_identity_not_path_spelling(tmp_path: Path) -> None:
    """A symlinked or dot-laden spelling reaches the same marker inode."""
    real = tmp_path / "outputs"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    spellings = (link, tmp_path / "outputs" / ".", tmp_path / "link" / "." / ".")

    with claim_outdir_writer(real):
        for spelling in spellings:
            with pytest.raises(OutdirBusyError):
                claim_outdir_writer(spelling)


def test_different_directories_are_independent(tmp_path: Path) -> None:
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    with claim_outdir_writer(first), claim_outdir_writer(second):
        pass


HOLDER_SCRIPT = """
    import time
    from pathlib import Path
    from linkscope.pipeline.outdir_lock import claim_outdir_writer
    claim_outdir_writer(Path(sys.argv[2]))
    Path(sys.argv[3]).write_text("held")
    time.sleep(60)
    """


def _hold_claim_in_another_process(outdir: Path, ready: Path) -> subprocess.Popen:
    """Start a child that takes the claim and keeps it until it is killed."""
    holder = _spawn(HOLDER_SCRIPT, str(outdir), str(ready))
    deadline = time.monotonic() + 30
    while not ready.exists() and time.monotonic() < deadline:
        if holder.poll() is not None:  # pragma: no cover - child died early
            raise AssertionError(f"holder exited early: {holder.returncode}")
        time.sleep(0.02)
    if not ready.exists():  # pragma: no cover - only on a stuck machine
        holder.kill()
        holder.wait(timeout=30)
        raise AssertionError("holder never took the claim")
    return holder


@pytest.mark.skipif(
    not hasattr(signal, "SIGKILL"), reason="SIGKILL is POSIX-only"
)
def test_abnormal_process_exit_does_not_brick_the_directory(tmp_path: Path) -> None:
    """SIGKILL is the worst case: the kernel, not the code, drops the lock."""
    outdir = tmp_path / "out"
    outdir.mkdir()
    holder = _hold_claim_in_another_process(outdir, tmp_path / "ready")
    try:
        with pytest.raises(OutdirBusyError):
            claim_outdir_writer(outdir)
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
    finally:
        if holder.poll() is None:  # pragma: no cover - only after an assert
            holder.kill()
            holder.wait(timeout=30)

    # No stale-lock heuristic, no manual cleanup: the directory is usable now.
    claim_outdir_writer(outdir).release()
    assert (outdir / WRITER_CLAIM_NAME).exists()


def test_a_terminated_holder_also_frees_the_directory(tmp_path: Path) -> None:
    """SIGTERM and a bare os._exit must free the claim just as SIGKILL does."""
    for index, script in enumerate(
        (
            """
            from pathlib import Path
            from linkscope.pipeline.outdir_lock import claim_outdir_writer
            claim_outdir_writer(Path(sys.argv[2]))
            Path(sys.argv[3]).write_text("held")
            import os
            os._exit(0)
            """,
            """
            import time
            from pathlib import Path
            from linkscope.pipeline.outdir_lock import claim_outdir_writer
            claim_outdir_writer(Path(sys.argv[2]))
            Path(sys.argv[3]).write_text("held")
            time.sleep(60)
            """,
        )
    ):
        outdir = tmp_path / f"out{index}"
        outdir.mkdir()
        ready = tmp_path / f"ready{index}"
        child = _spawn(script, str(outdir), str(ready))
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "child never took the claim"
        if index == 1:
            child.terminate()
        child.wait(timeout=30)
        claim_outdir_writer(outdir).release()


# --- the runner under contention ----------------------------------------


def _snapshot(directory: Path) -> dict[str, tuple[int, int, str]]:
    """Size, mtime and content digest of every file, not just its name."""
    return {
        path.name: (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def test_contended_run_fails_and_writes_nothing(tmp_path: Path) -> None:
    """The loser must fail before cleanup and before manifest mutation."""
    write_json_atomic(tmp_path / "run.json", {"run_id": "winner", "status": "SUCCESS"})
    write_json_atomic(tmp_path / "run-manifest.json", {"fingerprint": "winner"})
    write_json_atomic(tmp_path / "report-binding.json", {"run_id": "winner"})
    (tmp_path / "report.xlsx").write_bytes(b"winner workbook bytes")
    # cleanup_tmp_files would delete these two unconditionally if it ran.
    (tmp_path / "raw.json.tmp").write_text("mid-write", encoding="utf-8")
    (tmp_path / "report.xlsx.tmp").write_bytes(b"mid-write workbook")

    with claim_outdir_writer(tmp_path):
        # Snapshot under the held claim: the marker is the winner's, and the
        # loser must add, remove and rewrite nothing at all.
        before = _snapshot(tmp_path)
        result = _run(tmp_path)
        after = _snapshot(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.error is not None
    assert "claimed by another run" in result.error
    assert result.ran == ()
    assert result.skipped == ()
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert result.generation_passed is False

    assert after == before
    assert set(before) >= {
        "run.json",
        "run-manifest.json",
        "report-binding.json",
        "report.xlsx",
        "raw.json.tmp",
        "report.xlsx.tmp",
    }


def test_contended_run_leaves_no_stage_output(tmp_path: Path) -> None:
    with claim_outdir_writer(tmp_path):
        result = _run(tmp_path)
    assert result.status is ResultStatus.FAILED
    assert not list(tmp_path.glob("*.json"))
    assert not list(tmp_path.glob("*.xlsx"))


def test_a_run_in_another_directory_is_unaffected_by_a_held_claim(
    tmp_path: Path,
) -> None:
    held = tmp_path / "held"
    free = tmp_path / "free"
    held.mkdir()
    free.mkdir()
    with claim_outdir_writer(held):
        result = _run(free)
    assert result.status is not ResultStatus.FAILED
    assert (free / "raw.json").is_file()


RUN_SCRIPT = """
    import json
    import time
    from pathlib import Path
    from linkscope.pipeline.runner import run_pipeline
    from linkscope.sources.fixture import FixtureSource
    go = Path(sys.argv[4])
    Path(sys.argv[5]).write_text("warm")
    while not go.exists():
        time.sleep(0.001)
    result = run_pipeline(
        "client.example",
        ["rival-a.example", "rival-b.example", "rival-c.example"],
        json.loads(sys.argv[3]),
        outdir=Path(sys.argv[2]),
        source=FixtureSource(),
    )
    print(json.dumps({
        "status": result.status.value,
        "run_id": result.run_id,
        "ran": list(result.ran),
        "error": result.error,
    }))
    """


def test_exactly_one_of_several_concurrent_runs_proceeds(tmp_path: Path) -> None:
    """Real processes, one directory: one bundle, N-1 losers, no mixed state."""
    outdir = tmp_path / "out"
    outdir.mkdir()
    go = tmp_path / "go"
    workers = 3
    children = [
        _spawn(
            RUN_SCRIPT,
            str(outdir),
            json.dumps(_settings()),
            str(go),
            str(tmp_path / f"warm{index}"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(workers)
    ]
    outputs = []
    try:
        # Release them only once every interpreter is warm, so they contend
        # over the claim rather than over their own import time.
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not all(
            (tmp_path / f"warm{index}").exists() for index in range(workers)
        ):
            time.sleep(0.02)
        assert all(
            (tmp_path / f"warm{index}").exists() for index in range(workers)
        ), "children never became ready"
        go.write_text("go")
        for child in children:
            stdout, stderr = child.communicate(timeout=600)
            assert child.returncode == 0, f"child failed: {stderr}"
            outputs.append(json.loads(stdout.strip().splitlines()[-1]))
    finally:
        for child in children:
            if child.poll() is None:  # pragma: no cover - only after an assert
                child.kill()
                child.wait(timeout=30)

    busy = [
        item for item in outputs
        if item["error"] and "claimed by another run" in item["error"]
    ]
    winners = [item for item in outputs if item not in busy]
    assert len(winners) == 1, f"exactly one run may write the bundle: {outputs}"
    assert len(busy) == workers - 1
    assert winners[0]["ran"], "the winner must actually have run stages"
    for loser in busy:
        assert loser["status"] == "FAILED"
        assert loser["ran"] == []

    summary = json.loads((outdir / "run.json").read_text(encoding="utf-8"))
    # The surviving bundle belongs to the single winner, never a mixture.
    assert summary["run_id"] == winners[0]["run_id"]


def test_a_holder_in_another_process_locks_this_one_out(tmp_path: Path) -> None:
    """Cross-process exclusion, without depending on how two runs interleave."""
    outdir = tmp_path / "out"
    outdir.mkdir()
    holder = _hold_claim_in_another_process(outdir, tmp_path / "ready")
    try:
        result = _run(outdir)
    finally:
        holder.kill()
        holder.wait(timeout=30)

    assert result.status is ResultStatus.FAILED
    assert result.error is not None and "claimed by another run" in result.error
    assert not list(outdir.glob("*.json"))


@pytest.mark.skipif(
    outdir_lock._fcntl is None, reason="POSIX flock branch only"
)
def test_an_unlockable_directory_fails_closed_with_a_named_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filesystem that cannot lock is not proof that nobody else writes."""
    def refuse(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(
        outdir_lock,
        "_fcntl",
        SimpleNamespace(flock=refuse, LOCK_EX=0, LOCK_NB=0),
    )

    result = _run(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.error is not None
    assert "writer claim failed" in result.error
    assert result.ran == ()
    # Fail closed means fail quietly: no bundle, and no run.json either.
    assert not list(tmp_path.glob("*.json"))
    assert not list(tmp_path.glob("*.xlsx"))


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores file permissions",
)
def test_an_unreadable_marker_fails_closed_with_a_named_result(
    tmp_path: Path,
) -> None:
    """A marker owned by someone else must not escape as a raw OSError."""
    marker = tmp_path / WRITER_CLAIM_NAME
    marker.touch()
    marker.chmod(0o000)
    try:
        result = _run(tmp_path)
    finally:
        marker.chmod(0o644)

    assert result.status is ResultStatus.FAILED
    assert result.error is not None
    assert "writer claim failed" in result.error
    assert not list(tmp_path.glob("*.json"))


# --- flows the claim must not break -------------------------------------


def test_sequential_resume_force_and_force_from_still_reuse_one_directory(
    tmp_path: Path,
) -> None:
    """The claim is per-call, so ordinary reuse of an outdir is unchanged."""
    first = _run(tmp_path)
    assert first.status is not ResultStatus.FAILED
    assert first.ran

    resumed = _run(tmp_path)
    assert resumed.status is not ResultStatus.FAILED
    assert resumed.skipped, "a resume must still reuse valid outputs"

    forced = _run(tmp_path, force=True)
    assert forced.status is not ResultStatus.FAILED
    assert forced.skipped == ()

    partial = _run(tmp_path, force_from="analyze")
    assert partial.status is not ResultStatus.FAILED


def test_the_claim_marker_is_not_a_stage_artifact(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.status is not ResultStatus.FAILED
    marker = tmp_path / WRITER_CLAIM_NAME
    assert marker.is_file()
    assert marker.stat().st_size == 0
    assert marker.name.startswith(".")
    assert marker.suffix not in {".json", ".xlsx", ".tmp"}
    summary = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert marker.name not in json.dumps(summary["paths"])
