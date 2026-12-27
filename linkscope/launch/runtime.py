"""Thin CLI adapter. Collection, admission, calculations and delivery remain core-owned."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import io
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from linkscope.launch import security
from linkscope.launch.inputs import (
    LaunchError, _constant, _pairs, domain, local_path, new_directory, read_json, write_new_json,
)
from linkscope.launch.spec import (
    DEPTH_CAPS, RETAINED_REPLAY, competitors, donor_reads_requested, fingerprint, live_source, load, note,
)
from linkscope.pipeline.deadline import GLOBAL_DEADLINE_SECONDS
from linkscope.pipeline._run_start import RunStartError, read_run_start, run_start_matches
from linkscope.pipeline.outdir_lock import OutdirBusyError, WRITER_CLAIM_NAME, claim_outdir_writer
from linkscope.pipeline.report_binding import abort_report_artifacts
from linkscope.narrative.timing import authoring_summary
from linkscope.sources.fixture import recorded_client_refusal

REPO_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_NAMES = (
    "run-manifest.json", "raw.json", "classified.json", "analysis.json", "tariffs.json",
    "forecast.json", "plan.json",
)
_HOST_UPSTREAM_NAMES = SNAPSHOT_NAMES[1:]
_HOST_UPSTREAM_MAX_BYTES = 104_857_600


class InvokeResult(tuple):
    """Subprocess execution result with bounded, redacted stdout and stderr."""

    returncode: int
    stdout: str
    stderr: str

    def __new__(cls, returncode: int, stdout: str, stderr: str = "") -> InvokeResult:
        instance = super().__new__(cls, (returncode, stdout))
        instance.returncode = returncode
        instance.stdout = stdout
        instance.stderr = stderr
        return instance

    def __getitem__(self, item: int | slice) -> Any:
        if item == 2:
            return self.stderr
        return super().__getitem__(item)



def _saved_preflight_policy(saved_from: Path | str) -> str | None:
    manifest_path = Path(saved_from) / "run-manifest.json"
    manifest = read_json(manifest_path, max_bytes=4_194_304)
    policy = None
    if isinstance(manifest, dict):
        inp = manifest.get("input")
        if isinstance(inp, dict):
            settings = inp.get("settings")
            if isinstance(settings, dict):
                collect = settings.get("collect")
                if isinstance(collect, dict):
                    policy = collect.get("preflight_unknown")
    if policy is not None:
        if policy not in ("warn", "refuse", "skip"):
            raise LaunchError("Unrecognized saved preflight policy.")
        return policy
    return None


def _classification_arguments(spec: dict[str, Any]) -> list[str]:
    return ["--classification=host"] if spec.get("classification", "off") == "host" else []


def _fresh_classification_prefix(spec: dict[str, Any]) -> bool:
    return spec.get("classification", "off") == "host" and "saved_from" not in spec


def _saved_classification_manifest(spec):
    if spec.get("classification", "off") != "host" or "saved_from" not in spec:
        return None
    source = local_path(spec["saved_from"])
    _classification_snapshot_names(source)
    manifest = read_json(source / "run-manifest.json", max_bytes=4_194_304)
    identity = manifest["input"]
    if (identity["domain"] != spec["domain"] or identity["competitors"] != spec["competitors"]
            or identity["source"]["kind"] != spec["source"]):
        raise LaunchError("Saved vendor classification identity changed; no child admitted.")
    return manifest


def _donor_read_arguments(spec, rivals):
    saved = _saved_classification_manifest(spec)
    if saved is not None:
        policy = saved["input"]["settings"].get("donor_reads")
        if policy is None:
            return []
        return ["--donor-reads=" + policy["policy_id"],
                "--donor-reads-policy-sha256=" + policy["policy_sha256"]]
    if not donor_reads_requested(spec) or not rivals:
        return []
    from linkscope.pipeline.donor_read_plan import POLICY, policy_sha256

    return ["--donor-reads=" + str(POLICY["policy_id"]),
            "--donor-reads-policy-sha256=" + policy_sha256()]


def pipeline_arguments(spec: dict[str, Any], run: Path, rivals: list[str], outdir: Path) -> list[str]:
    args = [sys.executable, "-m", "linkscope.pipeline"]
    for name in ("domain", "geo", "vertical", "source", "currency"):
        args.append("--" + name + "=" + spec[name])
    args.extend(["--outdir=" + str(outdir), "--competitors=" + ",".join(rivals)])
    args.append("--delivery-level=demo")
    args.extend(_classification_arguments(spec))
    if "saved_from" in spec:
        policy = _saved_preflight_policy(spec["saved_from"])
        if policy is not None:
            args.append(f"--preflight-unknown={policy}")
    elif spec.get("source") == "ahrefs":
        args.append("--preflight-unknown=refuse")
    for name in ("client_budget", "horizon", "country_code", "language_code", "region", *DEPTH_CAPS, "exact_nonspam_row_budget"):
        if name in spec:
            args.append("--" + name.replace("_", "-") + "=" + str(spec[name]))
    if "tariff_targets" in spec:
        args.append("--tariff-targets=" + str(run / "tariff-targets.json"))
    args.extend(_donor_read_arguments(spec, rivals))
    if "saved_from" in spec:
        args.append("--rebuild-saved")
    return args


def invoke(
    args: list[str], *, env: dict[str, str], redact: Callable[[str], str],
    timeout: float | None = GLOBAL_DEADLINE_SECONDS,
) -> InvokeResult:
    """No shell, terminal inheritance, stderr replay, automatic retry or credential argv."""
    if timeout is not None and timeout <= 0:
        raise LaunchError("Original invocation deadline expired; no continuation was started.")
    from linkscope.launch import _continuation_cancel as continuation

    try:
        if continuation.active():
            result = continuation.run_child(args, cwd=REPO_ROOT, env=env, timeout=timeout)
        else:
            result = subprocess.run(
                args, cwd=REPO_ROOT, env=env, shell=False, check=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
    except continuation.OwnedChildStopUnconfirmed:
        raise
    except KeyboardInterrupt:
        # subprocess.run closes/kills/reaps its direct child on exceptional exit.
        raise KeyboardInterrupt from None
    except Exception:
        raise LaunchError("Canonical child failed or timed out; details withheld. No automatic retry.") from None
    stderr_raw = getattr(result, "stderr", None) or ""
    if len(result.stdout) > 1_048_576 or len(stderr_raw) > 1_048_576:
        raise LaunchError("Canonical output exceeded the wrapper limit; details withheld.")
    return InvokeResult(result.returncode, redact(result.stdout), redact(stderr_raw))


def offline_invoke(args: list[str], *, timeout: float | None = GLOBAL_DEADLINE_SECONDS) -> InvokeResult:
    with security.child_environment() as (env, redact):
        return invoke(args, env=env, redact=redact, timeout=timeout)


def inprocess_invoke(args: list[str], *, redact: Callable[[str], str]) -> InvokeResult:
    """Call the existing CLI in this process; never propagate a credential to a child."""
    if args[:3] != [sys.executable, "-m", "linkscope.pipeline"]:
        raise LaunchError("Automatic session supports only the canonical pipeline command.")
    class BoundedOutput(io.StringIO):
        def write(self, value):
            if self.tell() + len(value) > 1_048_576:
                raise LaunchError("Canonical output exceeded the session limit; details withheld.")
            return super().write(value)
    stdout, stderr = BoundedOutput(), BoundedOutput()
    try:
        from linkscope.pipeline.__main__ import main

        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(args[3:])
        return InvokeResult(code, redact(stdout.getvalue()), redact(stderr.getvalue()))
    except KeyboardInterrupt:
        raise
    except Exception:
        raise LaunchError("Canonical session phase refused or failed; details withheld. No retry is permitted.") from None
    finally:
        stdout.close()
        stderr.close()


def _clean_error(raw: str, limit: int = 500) -> str:
    cleaned = "".join(
        ch for ch in raw
        if ch in (" ", "\t", "\n", "\r") or (ch.isprintable() and unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    ).strip()
    return cleaned[:limit]


def _extract_error(payload: dict[str, Any] | None, stderr: str, returncode: int) -> str | None:
    if isinstance(payload, dict) and payload.get("error"):
        return _clean_error(str(payload["error"]))
    if returncode != 0 and isinstance(stderr, str) and stderr.strip():
        return _clean_error(stderr)
    if returncode != 0:
        return "Canonical command stopped; inspect its redacted local diagnostics. No retry was attempted."
    return None


def _validate_report_path(raw_path: Any, outdir: Path) -> str:
    from linkscope.launch import _continuation_cancel

    _continuation_cancel.assert_reconciled(outdir.parent)
    path = local_path(raw_path, base=REPO_ROOT)
    if not path.is_relative_to(outdir) or path.suffix != ".xlsx" or not path.is_file():
        raise LaunchError("Canonical workbook path is missing or outside this run.")
    return str(path)


def projection(stdout: str, outdir: Path, returncode: int, stderr: str = "") -> dict[str, Any]:
    """Only expose documented CLI result fields; filter and bound errors."""
    payload: Any = None
    try:
        payload, _ = json.JSONDecoder().raw_decode(stdout.lstrip())
    except (ValueError, RecursionError):
        pass
    if not isinstance(payload, dict):
        if returncode != 0:
            clean = (
                _clean_error(stderr)
                if stderr.strip()
                else "Canonical command stopped; inspect its redacted local diagnostics. No retry was attempted."
            )
            return {
                "report": None, "provisional_report": None, "client_approved": False,
                "status": "FAILED", "returncode": returncode, "generation_passed": False,
                "delivery_level": "demo", "codes": [], "withheld_reasons": [],
                "error": clean, "workbook_status": "NOT_PRODUCED",
            }
        raise LaunchError("Canonical command did not return its documented JSON result; details withheld.")
    result: dict[str, Any] = {"report": None, "provisional_report": None, "client_approved": False}
    status = payload.get("status")
    result["status"] = status if isinstance(status, str) and re.fullmatch(r"[A-Z_]{1,40}", status) else "FAILED"
    result["returncode"] = returncode
    result["generation_passed"] = payload.get("generation_passed") is True
    result["delivery_level"] = "demo"  # This adapter never requests acceptance delivery.
    result["codes"] = [
        code for code in payload.get("codes", [])
        if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", code)
    ] if isinstance(payload.get("codes"), list) else []
    for field in ("report", "provisional_report"):
        if payload.get(field) is not None:
            result[field] = _validate_report_path(payload[field], outdir)
    reasons = payload.get("withheld_reasons", [])
    result["withheld_reasons"] = [note(item) for item in reasons[:30]] if isinstance(reasons, list) else []
    error = _extract_error(payload, stderr, returncode)
    if error:
        result["error"] = error
    if not result["report"] and not result["provisional_report"]:
        result["workbook_status"] = "NOT_PRODUCED"
    else:
        result["workbook_status"] = "PROVISIONAL_REQUIRES_REVIEW"
    return result


def candidate_pool(run: Path, spec: dict[str, Any]) -> dict[str, Any]:
    path = run / "discovery" / "competitor-candidates.json"
    pool = read_json(path, max_bytes=4_194_304)
    if not isinstance(pool, dict) or (
        pool.get("checkpoint_version") != "1.0.0"
        or pool.get("artifact_kind") != "competitor_approval_checkpoint"
        or pool.get("approval_required") is not True
        or pool.get("client_domain") != spec["domain"]
        or pool.get("country_code") != spec.get("country_code")
        or pool.get("required_approved_count") != {"min": 3, "max": 6}
        or type(pool.get("candidate_response_complete")) is not bool
    ):
        raise LaunchError("Candidate checkpoint identity is invalid; no subjects admitted.")
    rows = pool.get("candidates")
    if not isinstance(rows, list) or len(rows) > 1000 or pool.get("candidate_count") != len(rows):
        raise LaunchError("Candidate checkpoint rows are invalid.")

    selectable_names: list[str] = []
    for cand in rows:
        if not isinstance(cand, dict):
            raise LaunchError("Candidate row must be data with a domain.")
        try:
            norm = domain(cand.get("domain"))
            cand["_normalized_domain"] = norm
            if cand.get("selectable") is not False:
                selectable_names.append(norm)
        except LaunchError:
            cand["selectable"] = False

    if len(selectable_names) != len(set(selectable_names)) or spec["domain"] in selectable_names:
        raise LaunchError("Candidate checkpoint contains duplicate or client domains.")
    return pool


def selected_competitors(run: Path, spec: dict[str, Any]) -> list[str]:
    if spec["competitors"]:
        return spec["competitors"]
    if spec.get("version") == 2:
        path = run / "automatic-selection.json"
        from linkscope.launch import peer_research
        from linkscope.launch.session_protocol import strict_json

        if not path.exists():
            if peer_research.active(run):
                raise LaunchError("Peer research has no committed automatic selection.")
            return []

        record = strict_json(path)
        pool = strict_json(run / "discovery" / "competitor-candidates.json", max_bytes=4_194_304)
        if not isinstance(record, dict) or record != peer_research.resolve(run, spec, pool, {
            "client_domain": spec["domain"], "country_code": spec["country_code"],
            "pool_sha256": record.get("pool_sha256"), "recommendations": record.get("recommendations"),
        })[0]:
            raise LaunchError("Original automatic peer selection changed; no continuation admitted.")
        return record["competitors"]
    review_path = run / "competitor-review.json"
    if not review_path.exists():
        return []
    review = read_json(review_path)
    if not isinstance(review, dict) or (
        review.get("operator_confirmed") is not True
        or review.get("launch_sha256") != fingerprint(spec)
        or review.get("pool_sha256") != fingerprint(candidate_pool(run, spec))
    ):
        raise LaunchError("Operator review is missing or stale; host review alone is not admission.")
    return competitors(review.get("competitors"), spec["domain"])


def confirm_competitors(run: Path, shortlist_path: Path) -> dict[str, Any]:
    run = local_path(run)
    spec = load(run)
    if spec["competitors"] or (run / "competitor-review.json").exists():
        raise LaunchError("This run does not need a new discovery review; existing decisions are not overwritten.")
    pool = candidate_pool(run, spec)
    shortlist = read_json(shortlist_path)
    if not isinstance(shortlist, dict) or set(shortlist) != {"recommendations"}:
        raise LaunchError("Shortlist must contain only a recommendations array.")
    rows = shortlist["recommendations"]
    if not isinstance(rows, list) or not 3 <= len(rows) <= 6:
        raise LaunchError("Recommend 3-6 candidates with business-model and geography rationale.")
    normalized = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"domain", "rationale", "evidence"}:
            raise LaunchError("Each recommendation needs domain, rationale and evidence.")
        evidence = row["evidence"]
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
            raise LaunchError("Each recommendation needs bounded evidence for operator review.")
        normalized.append({"domain": row["domain"], "rationale": note(row["rationale"]), "evidence": [note(item) for item in evidence]})
    rivals = competitors([row["domain"] for row in normalized], spec["domain"])
    allowed = {cand["_normalized_domain"] for cand in pool["candidates"] if cand.get("selectable") is not False}
    if not set(rivals) <= allowed:
        raise LaunchError("Shortlist includes a domain outside this pool; use a new explicit-input run for independent selections.")
    for row, rival in zip(normalized, rivals, strict=True):
        row["domain"] = rival
    security.authorize({
        "action": "operator_competitor_review", "paid_requests": 0,
        "domain": spec["domain"], "geo": spec["geo"], "country_code": spec.get("country_code"),
        "candidate_response_complete": pool["candidate_response_complete"], "recommendations": normalized,
        "notice": "Host recommendations are not approval. Confirm business-model and intended-market fit yourself.",
    })
    record = {
        "version": 1, "launch_sha256": fingerprint(spec), "pool_sha256": fingerprint(pool),
        "operator_confirmed": True, "confirmed_unix": time.time(),
        "competitors": rivals, "recommendations": normalized,
    }
    write_new_json(run / "competitor-review.json", record)
    return {"status": "OPERATOR_REVIEW_RECORDED", "competitors": rivals, "paid_authority": False}


DONOR_READS_EFFECTS = (
    "Donor reads can change a donor's primary category only through a whole-document DOM reading, and every "
    "changed donor asks for human review. Partial, unavailable, absent, oversized, conflicting, not attempted or "
    "discarded reads are diagnostics in donor-reads.json and leave classified.json as it would be without reads. "
    "No acceptance, throughput or SLA is claimed."
)
DONOR_READS_NOTICE = "Only the public donor reads described under donor_reads; no other site fetches"


def _donor_reads_scope(spec: dict[str, Any], rivals: list[str]) -> dict[str, Any]:
    """Everything the operator authorizes about donor reads, fingerprinted with the scope (contract 7.1)."""
    from linkscope.pagereads.fetch import USER_AGENT
    from linkscope.pipeline import donor_read_plan
    from linkscope.pipeline.donor_reads_record import reserve_seconds

    policy = json.loads(json.dumps(donor_read_plan.POLICY, sort_keys=True, ensure_ascii=False))
    return {
        "policy_id": policy.get("policy_id"),
        "policy_sha256": donor_read_plan.policy_sha256(),
        "approved_subjects": [spec["domain"], *rivals],
        "policy": policy,
        "reserve_seconds": int(reserve_seconds(narrative=spec["output"] in ("host", "fake"))),
        "user_agent": USER_AGENT,
        "effects": DONOR_READS_EFFECTS,
        "page_bytes": "No page bytes kept.",
        "pause": "No mid-run pause; reads start during collection and stop before classification.",
    }


def preflight(spec: dict[str, Any], run: Path, rivals: list[str]) -> dict[str, Any]:
    live = live_source(spec)
    scope = _base_scope(spec, run, rivals, live)
    if RETAINED_REPLAY in spec:
        # No source, collection, quota preflight or donor read: the original collection is re-admitted.
        scope["action"] = "retained_replay"
        scope["notice"] = RETAINED_REPLAY_NOTICE
        if spec.get("classification", "off") == "host":
            scope["classification"] = _classification_scope()
        return scope
    if spec.get("version") == 2:
        scope["notice"] = "Automatic work is bound to the original client request, supplied overrides, selected subjects and existing bounded core retries. Core quota preflight must pass separately for discovery and collection. No hard API currency ceiling is provided; client/tariff money is not an API spending cap. No site fetches except the recorded donor-read policy. No upload or client acceptance."
    if spec.get("classification", "off") == "host":
        scope["classification"] = _classification_scope()
    if donor_reads_requested(spec) and rivals:
        scope["donor_reads"] = _donor_reads_scope(spec, rivals)
        scope["notice"] = scope["notice"].replace("No site fetches", DONOR_READS_NOTICE)
    return scope


def _classification_scope() -> dict[str, Any]:
    from linkscope.sources.classification_profiles import resolve_classification_profile

    profile = resolve_classification_profile("vendor-context-v1")
    return {"mode": "host", "profile_id": profile.id, "profile_sha256": profile.sha256,
            "field_count": profile.field_count}


def _base_scope(spec: dict[str, Any], run: Path, rivals: list[str], live: bool) -> dict[str, Any]:
    return {
        "action": "discovery" if not rivals else ("collection" if live else "offline_rebuild_or_demo"),
        "run_directory": str(run), "launch_sha256": fingerprint(spec),
        "subjects": [spec["domain"], *rivals], "source": spec["source"], "live": live,
        "geo": spec["geo"], "country_code": spec.get("country_code"), "vertical": spec["vertical"],
        "context": spec["context"], "output": spec["output"], "currency": spec["currency"],
        "monthly_client_budget": spec.get("client_budget"), "tariff_targets": spec.get("tariff_targets"),
        "provider_money_ceiling": spec.get("provider_money_ceiling"),
        "collection_depths": {name: spec.get(name) for name in DEPTH_CAPS},
        "exact_nonspam_row_budget": spec["exact_nonspam_row_budget"],
        "notice": "Authorize ONLY this operation, its subjects and existing bounded core retries. Discovery may cost units. Core quota preflight must pass. No hard API currency ceiling is provided by this CLI; client/tariff money is not an API spending cap. No site fetches, LLM provider, force, automatic retry or client approval.",
    }


def copy_saved(source: Path, destination: Path) -> None:
    """Copy a quiescent canonical bundle; the persistent lock marker is not a busy flag.

    claim_outdir_writer(source) creates .outdir-writer.lock in the source bundle if absent,
    preserving kernel-level writer claim semantics.
    """
    source = local_path(source)
    destination = local_path(destination)
    if source == destination or source.is_relative_to(destination) or destination.is_relative_to(source):
        raise LaunchError("Saved source and new run must be separate, non-nested directories.")
    if not source.is_dir() or not destination.is_dir():
        raise LaunchError("Saved source and destination must be existing local directories.")
    local_path(source / WRITER_CLAIM_NAME)
    try:
        # The core never deletes its marker. Hold its existing nonwaiting kernel
        # claim during the snapshot instead of rejecting every completed run.
        # claim_outdir_writer(source) creates .outdir-writer.lock in the source bundle
        # if absent, preserving kernel-level writer claim semantics.
        with claim_outdir_writer(source):
            for required in ("raw.json", "run-manifest.json"):
                if not local_path(source / required).is_file():
                    raise LaunchError("Saved rebuild requires canonical raw.json and run-manifest.json.")
            for name in (*SNAPSHOT_NAMES, *_classification_snapshot_names(source)):
                path = local_path(source / name)
                if path.exists():
                    if not path.is_file() or path.stat().st_size > 104_857_600:
                        raise LaunchError("Saved artifact is not a bounded regular file.")
                    target = local_path(destination / name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("rb") as incoming, target.open("xb") as outgoing:
                        shutil.copyfileobj(incoming, outgoing)
    except (OutdirBusyError, OSError):
        raise LaunchError("Cannot snapshot this bundle under its canonical writer claim. No files were overwritten; any partial new copy is retained.") from None


def _classification_snapshot_names(source: Path) -> tuple[str, ...]:
    if not (source / "vendor-context.json").exists() and not (source / "vendor-classification.json").exists():
        return ()
    from linkscope.pipeline.vendor_classification import SNAPSHOT_NAMES as names, cached_classification_valid

    if not cached_classification_valid(source, cfg=SimpleNamespace(classification_handoff=None)):
        raise LaunchError("Saved vendor classification chain is incomplete or changed; no snapshot admitted.")
    return names


# ---- retained replay (a service re-admission of one failed run's retained collection) ----------

RETAINED_REPLAY_NOTICE = (
    "Retained replay: the original collection is re-admitted read-only from one failed service run. "
    "No Ahrefs request, source, quota preflight, donor read or collection happens. Only classification "
    "jobs without an admissible original result are new work; carried results are re-validated. No upload "
    "or client acceptance."
)
RETENTION_LOCK_WAIT_SECONDS = 30.0
REPLAY_REFUSAL_NAME = "retained-replay-refusal.json"
_REPLAY_PROJECTION = {"status": "REQUIRES_REVIEW", "generation_passed": False, "codes": [],
                      "withheld_reasons": [], "report": None, "provisional_report": None}


def retention_lock_path(origin_run: Path | str) -> Path:
    """One service-owned advisory lock per origin job, OUTSIDE every run tree.

    ``origin_run`` is ``<data_dir>/runs/<origin_job_id>/run-N`` (spec.retained_replay checks the
    shape); the lock is ``<data_dir>/locks/retention/<origin_job_id>.lock``. Readers of an origin
    (replay admission, its eligibility) hold it shared; the retention purge holds it exclusively
    from listing that job's raw files through their deletion.
    """
    run = Path(origin_run)
    return retention_lock_file(run.parent.parent.parent, run.parent.name)


def retention_lock_file(data_dir: Path | str, job_id: str) -> Path:
    """``<data_dir>/locks/retention/<job_id>.lock`` (service-owned, never inside a run tree)."""
    return Path(data_dir) / "locks" / "retention" / (job_id + ".lock")


@contextmanager
def retention_lock(path: Path, *, shared: bool, wait_seconds: float):
    """flock on a service-owned lock file; yields True when held, False when it stayed busy.

    The lock is bound to this open file description: process death releases it. The file is
    never unlinked (an unlinked held lock would let a second holder lock a fresh inode).
    """
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchError("Retention lock is not a regular file.")
        deadline = time.monotonic() + max(0.0, wait_seconds)
        held = False
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                held = True
                break
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        try:
            yield held
        finally:
            if held:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _replay_admission(outdir: Path) -> dict[str, Any]:
    from linkscope.pipeline import _vendor_classification_replay as replay

    admission = read_json(outdir / replay.NAME, max_bytes=8_388_608)
    if not isinstance(admission, dict) or admission.get("contract") != replay.CONTRACT_V2:
        raise LaunchError("Retained replay admission is missing or not a v2 replay admission.")
    return admission


def assert_retained_admission(spec: dict[str, Any], outdir: Path, invocation: dict[str, Any]) -> None:
    """The replay outdir runs on the ORIGINAL collection clock; this session's own clock is
    recorded only as the v2 admission's replay_invocation. Read from the NEW outdir only."""
    block = spec[RETAINED_REPLAY]
    admission = _replay_admission(outdir)
    original = read_json(outdir / "run-start.json")
    if (not isinstance(original, dict) or admission.get("invocation") != original
            or admission.get("replay_invocation") != invocation or original == invocation
            or original.get("invocation_id") == invocation.get("invocation_id")
            or admission.get("eligibility", {}).get("digest") != block["eligibility_digest"]
            or admission.get("origin", {}).get("job_label") != block["origin_job_id"]):
        raise LaunchError("Retained replay admission does not bind this session to the original collection clock.")


def _session_clock(run: Path) -> dict[str, Any]:
    from linkscope.launch.session_protocol import strict_json

    clock = strict_json(run / "session-start.json")
    if not isinstance(clock, dict):
        raise LaunchError("Replay session clock is unavailable.")
    return clock


def _assert_replay_continuation(run: Path, spec: dict[str, Any], outdir: Path) -> None:
    """Every continuation of a replay re-checks its v2 admission against this run's session clock."""
    if RETAINED_REPLAY in spec:
        assert_retained_admission(spec, outdir, _session_clock(run))


def admit_retained_replay(spec: dict[str, Any], outdir: Path, invocation: dict[str, Any]) -> dict[str, Any]:
    """Admit the origin's retained collection into a FRESH outdir (C1 prepare creates it).

    Runs under the in-process socket guard (installed first) and the shared retention lock of the
    origin for the whole origin read, so a retention purge can never delete it mid-snapshot.
    A refusal is a finite code only; nothing about the origin is repaired or rewritten.
    """
    from linkscope.pipeline import _retained_replay as retained
    from linkscope.pipeline.historical_import import install_socket_guard

    install_socket_guard()
    block = spec[RETAINED_REPLAY]
    origin = Path(block["origin_run"])
    with retention_lock(retention_lock_path(origin), shared=True, wait_seconds=RETENTION_LOCK_WAIT_SECONDS) as held:
        if not held:
            raise RetainedReplayRefused("retention_lock_busy")
        try:
            result = retained.prepare(origin, outdir, replay_invocation=dict(invocation),
                                      origin_job_id=block["origin_job_id"],
                                      expected_digest=block["eligibility_digest"])
        except retained.RetainedReplayError as error:
            raise RetainedReplayRefused(error.code) from None
    assert_retained_admission(spec, outdir, invocation)
    if result.get("status") != "AWAITING_CLASSIFICATION_RESPONSE" or result.get("client_approved") is not False:
        raise RetainedReplayRefused("handoff_refused")
    return result


class RetainedReplayRefused(LaunchError):
    """A finite C1 refusal code; never origin text or paths."""

    def __init__(self, code: str):
        super().__init__("Retained replay refused: " + code)
        self.code = code


def retained_replay_projection() -> str:
    """The documented stop-after-classify projection of an admitted replay (no stage ran)."""
    return json.dumps(_REPLAY_PROJECTION)


def remaining_time(outdir: Path) -> float | None:
    clock = read_json(outdir / "run-start.json")
    end = clock.get("deadline_unix") if isinstance(clock, dict) else None
    if isinstance(clock, dict) and clock.get("version") == "2.0.0":
        try:
            original = read_run_start(outdir)
            if original is None or original != clock:
                raise ValueError
        except (RunStartError, OSError, ValueError):
            raise LaunchError("Canonical invocation clock is unavailable; it must never be invented.") from None
        if end is None:
            return None
    if type(end) not in (int, float) or not math.isfinite(end):
        raise LaunchError("Canonical invocation clock is unavailable; it must never be invented.")
    remaining = min(GLOBAL_DEADLINE_SECONDS, end - time.time())
    if remaining <= 0:
        raise LaunchError("Original invocation deadline expired; preserve this handoff and start no continuation.")
    return remaining


def _refuse_foreign_fixture_client(spec: dict[str, Any]) -> None:
    """A fixture run, saved rebuild or continuation must not show another host's pages."""
    if spec.get("source") == "fixture":
        refusal = recorded_client_refusal(spec["domain"])
        if refusal:
            raise LaunchError(refusal)


def _validate_start_scope(
    spec: dict[str, Any], scope: dict[str, Any], discovery: bool,
    outdir: Path, receipt_path: Path,
) -> None:
    if discovery and not scope["live"]:
        raise LaunchError("Offline launches need 3-6 explicit rivals. Blank-list provider discovery is a separately authorized Ahrefs action.")
    _refuse_foreign_fixture_client(spec)
    if scope["live"] and "provider_money_ceiling" in spec:
        raise LaunchError("The canonical CLI cannot enforce an API currency ceiling. No live work admitted; request the documented core budget companion change.")
    if outdir.exists() or receipt_path.exists():
        raise LaunchError("This action already has output or an attempt. Use the operator-review step or prepare a new run; no force or automatic retry.")


def _build_stage_arguments(
    spec: dict[str, Any], run: Path, rivals: list[str],
    outdir: Path, discovery: bool, handoff: Path,
) -> list[str]:
    args = pipeline_arguments(spec, run, rivals, outdir)
    if discovery:
        args.append("--stop-after=collect")
    elif _fresh_classification_prefix(spec):
        args.append("--stop-after=classify")
    elif spec["output"] == "host":
        args.extend(["--stop-after=plan", "--narrative-handoff=" + str(handoff)])
    elif spec["output"] == "fake":
        args.extend(["--narrative=fake", "--narrative-handoff=" + str(handoff)])
    return args


def _run_child_stage(
    run: Path, spec: dict[str, Any], rivals: list[str],
    scope: dict[str, Any], outdir: Path, receipt_path: Path,
    args: list[str],
) -> InvokeResult | tuple[Any, ...]:
    permit = security.authorize(scope) if scope["live"] else None
    # Every human decision and credential prompt precedes canonical timed work.
    with security.child_environment(live=scope["live"], permit=permit, scope=scope) as (env, redact):
        # A human prompt may outlive edits to the input files. Recheck before work.
        if load(run) != spec or selected_competitors(run, spec) != rivals:
            raise LaunchError("Launch inputs or operator review changed after preflight; no child started.")
        new_directory(outdir)
        receipt = {
            "version": 1, "launch_sha256": fingerprint(spec), "action": scope["action"],
            "subjects": scope["subjects"], "operator_confirmed_this_action": scope["live"],
            "reusable_authority": False,
        }
        if "donor_reads" in scope:
            receipt["donor_reads_policy_sha256"] = scope["donor_reads"]["policy_sha256"]
        write_new_json(receipt_path, receipt)
        if "saved_from" in spec:
            copy_saved(Path(spec["saved_from"]), outdir)
        return invoke(args, env=env, redact=redact)


def _handle_discovery_result(
    run: Path, spec: dict[str, Any], outdir: Path, res: InvokeResult | tuple[Any, ...],
) -> dict[str, Any]:
    returncode = getattr(res, "returncode", res[0])
    stdout = getattr(res, "stdout", res[1])
    stderr = getattr(res, "stderr", res[2] if len(res) > 2 else "")

    checkpoint_file = outdir / "competitor-candidates.json"
    if not checkpoint_file.is_file():
        result = projection(stdout, outdir, returncode, stderr=stderr)
        result["status"] = "FAILED"
        return result

    pool = candidate_pool(run, spec)
    if (outdir / "raw.json").exists():
        raise LaunchError("Discovery unexpectedly produced raw.json; no subject continuation permitted.")
    return {
        "status": "NEEDS_OPERATOR_REVIEW", "candidate_checkpoint": str(checkpoint_file),
        "candidate_count": pool["candidate_count"], "candidate_response_complete": pool["candidate_response_complete"],
        "report": None, "provisional_report": None, "client_approved": False,
        "notice": "Host reviews this data and recommends 3-6 peers with fit rationale. An operator must confirm; collection needs new live authority.",
    }


def _no_budget_host(spec: dict[str, Any]) -> bool:
    return spec.get("client_budget") is None and spec.get("tariff_targets") is None


def _frozen_proposal_host(spec: dict[str, Any]) -> bool:
    """Automatic budget overrides retain the same provisional calculation basis."""
    return _no_budget_host(spec) or (
        spec.get("version") == 2 and spec.get("output") == "host"
        and spec.get("tariff_targets") is None
    )


def _host_file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _host_upstream_snapshot(outdir: Path) -> dict[str, str]:
    """Hash the same bounded, strict object bytes that were checked for aliases."""
    hashes = {}
    for name in _HOST_UPSTREAM_NAMES:
        try:
            path = local_path(outdir / name)
            before = path.stat()
            if (
                not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or before.st_size > _HOST_UPSTREAM_MAX_BYTES
            ):
                raise ValueError
            flags = (
                os.O_RDONLY | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            )
            with os.fdopen(os.open(path, flags), "rb") as stream:
                if _host_file_identity(before) != _host_file_identity(os.fstat(stream.fileno())):
                    raise ValueError
                payload = stream.read(_HOST_UPSTREAM_MAX_BYTES + 1)
                after = os.fstat(stream.fileno())
            document = json.loads(
                payload.decode("utf-8"), object_pairs_hook=_pairs,
                parse_constant=_constant, parse_float=Decimal,
            )
            if (
                not isinstance(document, dict) or len(payload) != before.st_size
                or _host_file_identity(before) != _host_file_identity(after)
                or _host_file_identity(after) != _host_file_identity(local_path(path).stat())
            ):
                raise ValueError
            hashes[name] = hashlib.sha256(payload).hexdigest()
        except (LaunchError, OSError, UnicodeError, ValueError, ArithmeticError, RecursionError):
            raise LaunchError("Canonical host upstream is missing, aliased, oversized, corrupt or changed; no continuation admitted.") from None
    return hashes


def _host_invocation(clock: Any, identity: Any, outdir: Path) -> str:
    """Use the original canonical invocation; these local bindings are unsigned."""
    try:
        start = read_run_start(outdir)
    except (RunStartError, OSError):
        raise LaunchError("Original host invocation is unavailable; no continuation admitted.") from None
    if (
        start is None or start != clock or not isinstance(identity, dict)
        or identity.get("provider") != "host" or not run_start_matches(start, identity)
    ):
        raise LaunchError("Original host invocation or identity changed; no continuation admitted.")
    return start["invocation_id"]


def _host_manifest_snapshot(outdir: Path) -> str:
    """Bind original lineage and identity while allowing core report lifecycle updates."""
    from linkscope.pipeline._budget_host_continuation import manifest_snapshot

    try:
        return manifest_snapshot(outdir)
    except Exception:
        raise LaunchError("Original host manifest identity is invalid; no continuation admitted.") from None


def _host_state(
    spec: dict[str, Any], rivals: list[str], outdir: Path, handoff: Path,
    upstream_snapshot: dict[str, str] | None,
    manifest_snapshot: str | None = None,
) -> dict[str, Any]:
    clock = read_json(outdir / "run-start.json")
    identity = read_json(handoff / "identity.json")
    state = {
        "version": 1, "launch_sha256": fingerprint(spec), "competitors": rivals,
        "clock_sha256": fingerprint(clock), "identity_sha256": fingerprint(identity),
    }
    if _frozen_proposal_host(spec):
        if (upstream_snapshot != _host_upstream_snapshot(outdir)
                or manifest_snapshot != _host_manifest_snapshot(outdir)):
            raise LaunchError("Original through-plan bytes changed during narrative prepare; no continuation admitted.")
        state["invocation_id"] = _host_invocation(clock, identity, outdir)
        state["upstream_sha256"] = upstream_snapshot
        state["manifest_identity_sha256"] = manifest_snapshot
    return state


def _assert_host_snapshot(
    run: Path, spec: dict[str, Any], state: dict[str, Any], outdir: Path, handoff: Path,
) -> None:
    if not _frozen_proposal_host(spec):
        return
    from linkscope.pipeline._budget_host_continuation import controller_snapshot_matches

    # The independent, write-once start result anchors the complete snapshot.
    # Coordinated rewriting of all local records is outside this unsigned guard.
    if not controller_snapshot_matches(run, spec, state, outdir, handoff):
        raise LaunchError("Original host snapshot, identity or upstream bytes changed; no continuation admitted.")


def _assert_report_host_snapshot(
    run: Path, spec: dict[str, Any], state: dict[str, Any], outdir: Path, handoff: Path,
) -> None:
    """Withhold a fresh publication when its child changed the original basis."""
    try:
        _assert_host_snapshot(run, spec, state, outdir, handoff)
    except Exception:  # noqa: BLE001 - every failed post-child guard withholds publication
        try:
            abort_report_artifacts(local_path(outdir / "report.xlsx"))
        except Exception:  # noqa: BLE001 - cleanup failure cannot expose child success
            raise LaunchError("Original host report basis changed; publication cleanup failed and the result is withheld.") from None
        raise LaunchError("Original host report basis changed; fresh publication aborted and the result is withheld.") from None


def _handle_pipeline_result(
    run: Path, spec: dict[str, Any], rivals: list[str],
    outdir: Path, handoff: Path, res: InvokeResult | tuple[Any, ...],
) -> dict[str, Any]:
    returncode = getattr(res, "returncode", res[0])
    stdout = getattr(res, "stdout", res[1])
    stderr = getattr(res, "stderr", res[2] if len(res) > 2 else "")

    result = projection(stdout, outdir, returncode, stderr=stderr)
    return _prepare_host_result(run, spec, rivals, outdir, handoff, result,
                                successful=returncode == 0)


def _prepare_host_result(run, spec, rivals, outdir, handoff, result, *,
                         successful=True, resume_state=False):
    result = dict(result)
    if spec["output"] == "host" and successful and result.get("status") != "FAILED":
        upstream_snapshot = _host_upstream_snapshot(outdir) if _frozen_proposal_host(spec) else None
        manifest_snapshot = _host_manifest_snapshot(outdir) if _frozen_proposal_host(spec) else None
        prepare = [sys.executable, "-m", "linkscope.narrative", "prepare", "--outdir=" + str(outdir), "--handoff=" + str(handoff), "--provider=host"]
        prepared, _ = offline_invoke(prepare, timeout=remaining_time(outdir))
        if prepared:
            raise LaunchError("Canonical narrative prepare failed; no clock reset or automatic retry.")
        state = _host_state(spec, rivals, outdir, handoff, upstream_snapshot, manifest_snapshot)
        state_path = run / "host-state.json"
        if resume_state and state_path.exists():
            if read_json(state_path) != state:
                raise LaunchError("Original narrative checkpoint changed; no continuation admitted.")
        else:
            write_new_json(state_path, state)
        if _frozen_proposal_host(spec):
            result["host_state_sha256"] = fingerprint(state)
        result.update(status="AWAITING_HOST_RESPONSE", handoff=str(handoff))
        if spec.get("classification", "off") == "host":
            from linkscope.pipeline.vendor_classification import record_job_phase

            record_job_phase(outdir, "narrative_ready")
    return result


def _classification_suffix_basis(state, validated, outdir, result):
    return {
        "contract": {"id": "host-classification-suffix", "version": 1},
        "classification_state_sha256": fingerprint(state),
        "response_sha256": validated["response_sha256"],
        "upstream_sha256": _host_upstream_snapshot(outdir),
        "manifest_identity_sha256": _host_manifest_snapshot(outdir),
        "result_sha256": fingerprint(result),
    }


def _classification_suffix_result(run, spec, rivals, outdir, handoff, state,
                                  validated, args):
    """Reuse a complete through-plan checkpoint, never partially freeze finances."""
    checkpoint_path = run / "classification-suffix-result.json"
    if checkpoint_path.exists():
        checkpoint = read_json(checkpoint_path)
        if (spec["output"] != "host" or not validated["already_applied"]
                or not isinstance(checkpoint, dict) or set(checkpoint) != {"basis", "result"}
                or not isinstance(checkpoint["result"], dict)
                or checkpoint["basis"] != _classification_suffix_basis(state, validated, outdir, checkpoint["result"])
                or checkpoint["result"].get("returncode") != 0
                or checkpoint["result"].get("status") in (None, "FAILED")
                or checkpoint["result"].get("client_approved") is not False
                or checkpoint["result"].get("report") is not None
                or checkpoint["result"].get("provisional_report") is not None):
            raise LaunchError("Original through-plan checkpoint changed; no continuation admitted.")
        return _prepare_host_result(run, spec, rivals, outdir, handoff,
                                    checkpoint["result"], resume_state=True)
    res = offline_invoke(args, timeout=remaining_time(outdir))
    if res[0]:
        raise LaunchError("Canonical classification continuation refused; no source, repair or clock reset.")
    result = projection(res[1], outdir, res[0], stderr=getattr(res, "stderr", ""))
    if spec["output"] == "host" and result.get("status") != "FAILED":
        # This record is written only after canonical analysis/tariffs/forecast/
        # plan finish with accepted labels. All six upstream bytes must match on
        # recovery, including explicit-target runs. No partial stage is reused.
        checkpoint = {"basis": _classification_suffix_basis(state, validated, outdir, result),
                      "result": result}
        write_new_json(checkpoint_path, checkpoint)
    return _prepare_host_result(run, spec, rivals, outdir, handoff, result)


def _classification_state(run, spec, rivals, outdir, handoff):
    from linkscope.pipeline import vendor_classification as vendor

    applied = (outdir / "vendor-classification.json").exists()
    vendor._basis(outdir, applied=applied)
    if applied and not vendor.cached_classification_valid(outdir, cfg=SimpleNamespace(classification_handoff=str(handoff))):
        raise LaunchError("Accepted host classification changed; no suffix resumed.")
    return {
        "version": 1, "launch_sha256": fingerprint(spec), "competitors": rivals,
        "clock_sha256": fingerprint(read_json(outdir / "run-start.json")),
        "identity_sha256": fingerprint(read_json(handoff / "identity.json")),
        "prefix_sha256": hashlib.sha256(vendor._read(outdir / "classification-prefix.json")).hexdigest(),
    }


def _handle_classification_prefix(run, spec, rivals, outdir, res):
    result = projection(res[1], outdir, res[0], stderr=getattr(res, "stderr", ""))
    if res[0] or result["status"] == "FAILED":
        return result
    handoff = local_path(outdir / ".classification-handoff")
    _assert_replay_continuation(run, spec, outdir)
    args = [sys.executable, "-m", "linkscope.pipeline.vendor_classification", "prepare",
            "--outdir=" + str(outdir), "--handoff=" + str(handoff)]
    code, _ = offline_invoke(args, timeout=remaining_time(outdir))
    if code:
        raise LaunchError("Canonical classification prepare refused; no source, repair or clock reset.")
    try:
        state = _classification_state(run, spec, rivals, outdir, handoff)
    except Exception:
        raise LaunchError("Original classification prefix changed; no continuation admitted.") from None
    write_new_json(run / "classification-state.json", state)
    result.update(status="AWAITING_CLASSIFICATION_RESPONSE", handoff=str(handoff),
                  host_queue=str(outdir / ".classification-jobs"),
                  classification_state_sha256=fingerprint(state))
    return result


def continue_classification(run: Path) -> dict[str, Any]:
    """Continue the original classification invocation without source work."""
    run = local_path(run)
    from linkscope.launch import _continuation_cancel

    _continuation_cancel.assert_reconciled(run)
    spec = load(run)
    _refuse_foreign_fixture_client(spec)
    if spec.get("classification", "off") != "host" or (run / "pipeline-result.json").exists():
        raise LaunchError("This classification continuation is unavailable or already completed.")
    outdir = local_path(run / "pipeline")
    handoff = local_path(outdir / ".classification-handoff")
    rivals = selected_competitors(run, spec)
    _assert_replay_continuation(run, spec, outdir)
    state = read_json(run / "classification-state.json")
    prefix_result = read_json(run / "classification-prefix-result.json")
    try:
        from linkscope.pipeline.vendor_classification import validate_continuation

        if (not isinstance(prefix_result, dict) or prefix_result.get("classification_state_sha256") != fingerprint(state)
                or state != _classification_state(run, spec, rivals, outdir, handoff)):
            raise ValueError
        validated = validate_continuation(handoff, outdir=outdir)
    except Exception:
        raise LaunchError("Original classification input, response, identity or clock changed; no continuation admitted.") from None
    args = pipeline_arguments(spec, run, rivals, outdir)
    args.extend(["--continue-classification", "--classification-handoff=" + str(handoff),
                 "--run-id=" + validated["identity"]["run_id"]])
    narrative_handoff = outdir / ".narrative-handoff"
    if spec["output"] == "host":
        args.extend(["--stop-after=plan", "--narrative-handoff=" + str(narrative_handoff)])
    elif spec["output"] == "fake":
        args.extend(["--narrative=fake", "--narrative-handoff=" + str(narrative_handoff)])
    result = _classification_suffix_result(run, spec, rivals, outdir, narrative_handoff,
                                           state, validated, args)
    if result.get("status") == "AWAITING_HOST_RESPONSE":
        result["host_state_sha256"] = fingerprint(read_json(run / "host-state.json"))
    write_new_json(run / "pipeline-result.json", result)
    return result


def start(run: Path) -> dict[str, Any]:
    run = local_path(run)
    spec = load(run)
    if spec.get("version") == 2:
        from linkscope.launch.session import serve_prepared

        return serve_prepared(run)
    rivals = selected_competitors(run, spec)
    scope = preflight(spec, run, rivals)
    discovery = not rivals
    stage_name = "discovery" if discovery else "pipeline"
    outdir = local_path(run / stage_name)
    receipt_path = run / (stage_name + "-attempt.json")
    _validate_start_scope(spec, scope, discovery, outdir, receipt_path)

    handoff = outdir / ".narrative-handoff"
    args = _build_stage_arguments(spec, run, rivals, outdir, discovery, handoff)
    child_res = _run_child_stage(run, spec, rivals, scope, outdir, receipt_path, args)

    if discovery:
        result = _handle_discovery_result(run, spec, outdir, child_res)
    elif _fresh_classification_prefix(spec):
        result = _handle_classification_prefix(run, spec, rivals, outdir, child_res)
    else:
        result = _handle_pipeline_result(run, spec, rivals, outdir, handoff, child_res)

    result_name = "classification-prefix-result.json" if not discovery and _fresh_classification_prefix(spec) else stage_name + "-result.json"
    write_new_json(run / result_name, result)
    return result


def finish(run: Path) -> dict[str, Any]:
    """Validate, finalize, report-only resume. Never refresh upstreams or an expired clock."""
    run = local_path(run)
    from linkscope.launch import _continuation_cancel

    _continuation_cancel.assert_reconciled(run)
    spec = load(run)
    _refuse_foreign_fixture_client(spec)
    state = read_json(run / "host-state.json")
    rivals = selected_competitors(run, spec)
    outdir = local_path(run / "pipeline")
    handoff = outdir / ".narrative-handoff"
    if (run / "finish-result.json").exists():
        raise LaunchError("This continuation already finished; existing output is preserved.")
    if not isinstance(state, dict) or spec["output"] != "host" or (
        state.get("launch_sha256") != fingerprint(spec) or state.get("competitors") != rivals
        or state.get("clock_sha256") != fingerprint(read_json(outdir / "run-start.json"))
        or state.get("identity_sha256") != fingerprint(read_json(handoff / "identity.json"))
    ):
        raise LaunchError("Narrative input, identity or original clock changed; no continuation admitted.")
    _assert_replay_continuation(run, spec, outdir)
    remaining_time(outdir)
    finish_started = time.time()
    for command in ("validate", "finalize"):
        args = [sys.executable, "-m", "linkscope.narrative", command, "--handoff=" + str(handoff)]
        if command == "finalize":
            args.append("--outdir=" + str(outdir))
        _assert_host_snapshot(run, spec, state, outdir, handoff)
        code, _ = offline_invoke(args, timeout=remaining_time(outdir))
        _assert_host_snapshot(run, spec, state, outdir, handoff)
        if code:
            raise LaunchError("Canonical narrative validation/finalization refused output. No automatic repair or clock reset.")
    args = pipeline_arguments(spec, run, rivals, outdir)
    if "--rebuild-saved" not in args:
        args.append("--rebuild-saved")
    args.extend([
        "--force-from=report", "--narrative=host", "--narrative-handoff=" + str(handoff),
        "--narrative-response=" + str(handoff / "response.json"),
    ])
    _assert_host_snapshot(run, spec, state, outdir, handoff)
    res = offline_invoke(args, timeout=remaining_time(outdir))
    _assert_report_host_snapshot(run, spec, state, outdir, handoff)
    returncode = getattr(res, "returncode", res[0])
    stdout = getattr(res, "stdout", res[1])
    stderr = getattr(res, "stderr", res[2] if len(res) > 2 else "")
    result = projection(stdout, outdir, returncode, stderr=stderr)
    result["host_timing"] = _host_timing(handoff, finish_started)
    if spec.get("classification", "off") == "host" and returncode == 0 and result.get("status") != "FAILED":
        from linkscope.pipeline.vendor_classification import record_job_phase

        record_job_phase(outdir, "report_finished")
    write_new_json(run / "finish-result.json", result)
    return result


def _host_timing(handoff: Path, finish_started: float) -> dict[str, Any]:
    """Observed authoring phases from the handoff receipts, plus finish's own duration."""
    try:
        identity = read_json(handoff / "identity.json")
        summary = authoring_summary(handoff, identity if isinstance(identity, dict) else {})
    except Exception:  # noqa: BLE001 - timing must never fail a finished report
        summary = {"within_allowance": "unmeasured", "reason": "handoff timing records unreadable"}
    elapsed = time.time() - finish_started
    summary["finish_seconds"] = round(elapsed, 3) if elapsed >= 0 else None
    return summary
