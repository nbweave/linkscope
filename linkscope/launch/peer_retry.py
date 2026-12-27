"""Bound discovery-only reuse. Origin failures and spent phases remain immutable."""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import os
import stat
import time
from pathlib import Path

from linkscope.constants import canon_price_geo
from linkscope.launch import peer_research, runtime, session_protocol as protocol, spec
from linkscope.launch.inputs import LaunchError, local_path
from linkscope.pipeline.manifest import _hash_value, verify_stored_manifest_identity

NAME = "peer-retry-admission.json"
CONTRACT = {"id": "service-peer-retry", "version": 1}
PROOF_FILES = ("launch-input.json", "resolved-input.json", "session.json", "session-start.json",
               "discovery-attempt.json", "discovery/run-start.json", "discovery/run-manifest.json", "discovery/run.json",
               "discovery/competitor-candidates.json", peer_research.ASSESSMENT, peer_research.RESPONSE)


def assert_live(current):
    block = current.get(spec.PEER_RETRY)
    if block is not None and time.time() >= block["origin_expires_at"]:
        raise LaunchError("Retained discovery reached its origin retention deadline.")


def _no_collection(run):
    names = ("pipeline", "pipeline-attempt.json", "discovery/raw.json", "automatic-selection.json", peer_research.SEAL)
    if any(os.path.lexists(run / (name + suffix)) for name in names for suffix in ("", ".ready")):
        raise LaunchError("Discovery retry cannot reopen a collection or completed selection.")


def _manifest(current, pool, manifest, result):
    if not verify_stored_manifest_identity(manifest):
        raise LaunchError("Discovery manifest identity is invalid.")
    inputs = manifest["input"]
    expected = {"domain": current["domain"], "competitors": None, "source": {"kind": "ahrefs"}}
    if any(inputs.get(key) != value for key, value in expected.items()):
        raise LaunchError("Discovery source identity differs.")
    for key in ("domain", "competitors", "source"):
        if manifest["hashes"][key + "_sha256"] != _hash_value(inputs[key]):
            raise LaunchError("Discovery manifest input hash differs.")
    collect = inputs["settings"].get("collect", {})
    expected = {"country_code": current["country_code"], "vertical": current["vertical"],
                "geo": canon_price_geo(current["geo"]),
                "currency": current["currency"], **{key: current[key] for key in spec.DEPTH_CAPS},
                "exact_nonspam_row_budget": current["exact_nonspam_row_budget"]}
    if any(collect.get(key, 0 if key == "exact_nonspam_row_budget" else None) != value for key, value in expected.items()):
        raise LaunchError("Discovery settings differ from the resolved request.")
    run_id = pool.get("run_id")
    if (not isinstance(run_id, str) or not run_id or manifest.get("created_by_run_id") != run_id
            or result.get("run_id") != run_id or result.get("status") != "FAILED"
            or result.get("generation_passed") is not False or result.get("report") or result.get("provisional_report")):
        raise LaunchError("Discovery run identity or boundary differs.")
    if (pool.get("selection_basis") != "organic_visibility_candidates"
            or pool.get("checkpoint_version") != "1.0.0" or pool.get("candidate_response_complete") is not True):
        raise LaunchError("Discovery checkpoint is not a complete organic response.")
    try:
        captured = datetime.fromisoformat(pool["produced_at"].replace("Z", "+00:00"))
        source_date = date.fromisoformat(pool["ahrefs_date"])
        if captured.tzinfo is None or source_date > captured.date():
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise LaunchError("Discovery checkpoint dates are invalid.") from None


def _checkpoint_status(run, descriptor, current, pool):
    paths = protocol._paths(run / ".session-control", "status", protocol.MAX_STATUSES)
    for path in reversed(paths):
        if not protocol._ready(path):
            continue
        row = protocol.strict_json(path)
        if not isinstance(row, dict):
            raise LaunchError("Original peer checkpoint status is invalid.")
        if row.get("status") != "WAITING_PEER_SELECTION":
            continue
        expected = {**protocol.binding(descriptor), "client_domain": current["domain"],
                    "country_code": current["country_code"], "pool_sha256": spec.fingerprint(pool),
                    "candidate_checkpoint": str(run / "discovery/competitor-candidates.json")}
        if any(row.get(key) != value for key, value in expected.items()):
            raise LaunchError("Original peer checkpoint status differs.")
        return str(path.relative_to(run)), peer_research.read_bound(path)[1]
    raise LaunchError("Original peer checkpoint status is missing.")


def _history(run, current, pool, response_hash):
    name = "peer-search-diagnostics.json"
    if not peer_research.present(run, name):
        return None
    row, digest = peer_research.read_bound(run / name)
    if not isinstance(row, dict):
        raise LaunchError("Peer search diagnostics are invalid.")
    expected = {"version": 1, "artifact_kind": "peer_search_diagnostics", "response_sha256": response_hash,
                **peer_research.identity(current, pool)}
    if any(row.get(key) != value for key, value in expected.items()):
        raise LaunchError("Peer search diagnostics have a foreign binding.")
    return digest


def _validate_log(result, pool):
    log = result.get("log", {})
    if not isinstance(log, dict) or not isinstance(log.get("records"), list) or any(not isinstance(row, dict) for row in log["records"]):
        raise LaunchError("Discovery source log is invalid.")
    calls = [row for row in log["records"] if row.get("event") == "external_call"]
    if (log.get("run_id") != pool["run_id"] or not calls
            or any(row.get("endpoint") != "organic-competitors" or row.get("error") is not None for row in calls)):
        raise LaunchError("Discovery log identity or source boundary differs.")

def snapshot(run: Path) -> dict:
    """Validate one quiescent origin. Caller holds the retention lock and confirms stop."""
    run = local_path(run)
    _no_collection(run)
    descriptor = protocol.descriptor(run)
    if protocol.status(run).get("status") not in {"FAILED", "CANCELLED"}:
        raise LaunchError("Origin session is not terminal.")
    current = spec.load(run)
    request = protocol.strict_json(run / "launch-input.json")
    resolved = protocol.strict_json(run / "resolved-input.json")
    if (current.get("source") != "ahrefs" or current.get("competitors") or "saved_from" in current
            or spec.RETAINED_REPLAY in current or spec.PEER_RETRY in current
            or resolved != {"request_sha256": spec.fingerprint(request), "input": current}):
        raise LaunchError("Discovery retry requires the original resolved automatic request.")
    rows, hashes = {}, {}
    for name in PROOF_FILES:
        rows[name], hashes[name] = peer_research.read_bound(run / name, ready=name in {
            "launch-input.json", "resolved-input.json", "session.json", "session-start.json", "discovery-attempt.json",
            peer_research.ASSESSMENT, peer_research.RESPONSE} - {"launch-input.json"}, max_bytes=4_194_304)
    if any(not isinstance(value, dict) for value in rows.values()):
        raise LaunchError("Discovery proof documents must be objects.")
    pool = rows["discovery/competitor-candidates.json"]
    peer_research.validate_pool(pool, current)
    _, response, _ = peer_research.read_state(run, current, pool)
    if response is None or response["status"] not in {"insufficient", "unbacked"}:
        raise LaunchError("Origin has no terminal peer refusal.")
    receipt = rows["discovery-attempt.json"]
    expected = {"version": 2, "session_id": descriptor["session_id"],
                "request_sha256": descriptor["request_sha256"], "launch_sha256": spec.fingerprint(current),
                "action": "discovery", "subjects": [current["domain"]], "started_paid_phase": True,
                "reusable_authority": False, "operator_confirmed_this_action": False,
                "clock_sha256": spec.fingerprint(rows["session-start.json"]),
                "scope_sha256": spec.fingerprint(runtime.preflight(current, run, []))}
    if rows["discovery/run-start.json"] != rows["session-start.json"]:
        raise LaunchError("Discovery clock differs from its session.")
    if receipt != expected:
        raise LaunchError("Original discovery receipt differs.")
    _manifest(current, pool, rows["discovery/run-manifest.json"], rows["discovery/run.json"])
    _validate_log(rows["discovery/run.json"], pool)
    status_name, status_hash = _checkpoint_status(run, descriptor, current, pool)
    hashes[status_name] = status_hash
    history = _history(run, current, pool, hashes[peer_research.RESPONSE])
    if history:
        hashes["peer-search-diagnostics.json"] = history
    _no_collection(run)
    # Re-read all exact bytes to reject replacement during this bounded snapshot.
    if any(peer_research.read_bound(run / name, ready=False, max_bytes=4_194_304)[1] != digest
           for name, digest in hashes.items()):
        raise LaunchError("Discovery proof changed while reading.")
    return {"version": 1, "launch": current, "hashes": hashes,
            "pool_sha256": spec.fingerprint(pool), "captured_at": pool["produced_at"],
            "history_available": history is not None}


def _checkpoint_bytes(path):
    path = local_path(path)
    before = path.lstat()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or opened.st_size > 4_194_304:
            raise LaunchError("Checkpoint copy is not a bounded regular file.")
        data = stream.read(4_194_305)
        after = os.fstat(stream.fileno())
    signatures = [peer_research._signature(info) for info in (before, opened, after, path.lstat())]
    if len(data) != before.st_size or len(set(signatures)) != 1:
        raise LaunchError("Checkpoint copy changed while reading.")
    return data


def admit(run: Path, current: dict) -> tuple[dict, str]:
    """Copy only the admitted checkpoint into a new session, never source or failed response."""
    assert_live(current)
    block = current[spec.PEER_RETRY]
    origin = Path(block["origin_run"])
    with runtime.retention_lock(runtime.retention_lock_path(origin), shared=True, wait_seconds=0) as held:
        if not held:
            raise LaunchError("Discovery retention lock is busy.")
        proof = snapshot(origin)
        assert_live(current)
        if spec.fingerprint(proof) != block["eligibility_digest"]:
            raise LaunchError("Discovery retry proof changed.")
        base = {key: value for key, value in current.items() if key != spec.PEER_RETRY}
        if base != proof["launch"]:
            raise LaunchError("Discovery retry changed its original context.")
        directory = run / "discovery"
        directory.mkdir(mode=0o700)
        pool, digest = peer_research.read_bound(origin / "discovery/competitor-candidates.json", ready=False,
                                                max_bytes=4_194_304)
        if digest != proof["hashes"]["discovery/competitor-candidates.json"]:
            raise LaunchError("Discovery checkpoint changed before copying.")
        # Preserve canonical bytes, including the original source run_id and timestamps.
        data = _checkpoint_bytes(origin / "discovery/competitor-candidates.json")
        if hashlib.sha256(data).hexdigest() != digest:
            raise LaunchError("Discovery checkpoint changed while copying.")
        with (directory / "competitor-candidates.json").open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if peer_research.read_bound(directory / "competitor-candidates.json", ready=False, max_bytes=4_194_304)[1] != digest:
            raise LaunchError("Discovery checkpoint copy differs.")
        protocol.new_record(run / NAME, {"version": 1, "contract": CONTRACT, "origin": block,
                                        "proof": {key: value for key, value in proof.items() if key != "launch"},
                                        "checkpoint_sha256": digest})
    if _restore_research(run, current, pool):
        return pool, digest
    origin_name = "pool_cardinality" if peer_research.eligible_count(current, pool) < 3 else "model_insufficient"
    protocol.new_record(run / peer_research.ASSESSMENT, peer_research.assessment(current, pool, origin_name))
    return pool, digest


def _restore_research(run, current, pool):
    for previous in sorted(run.parent.glob("run-*"), reverse=True):
        if previous == run:
            continue
        try:
            if spec.load(previous) != current or not restartable(previous):
                continue
            _, result, _ = peer_research.read_state(previous, current, pool)
            if result is None or result["status"] != "selected":
                continue
            _, expected_hashes = peer_research.resolve(previous, current, pool,
                peer_research.payload(current, pool, result["recommendations"]))
            for name in peer_research.FILES:
                value, digest = peer_research.read_bound(previous / name)
                if digest != expected_hashes[name]:
                    raise LaunchError("Prior peer research changed during reuse.")
                protocol.new_record(run / name, value)
            protocol.new_record(run / "peer-retry-research-reuse.json", {
                "version": 1, "previous_run": str(previous), "research_hashes": {
                    name: peer_research.read_bound(previous / name)[1] for name in peer_research.FILES}})
            return True
        except (LaunchError, OSError, KeyError, ValueError, TypeError):
            continue
    return False


def restartable(run: Path) -> bool:
    """Only a verified pre-key retry may restart; old run and partial attempts remain intact."""
    try:
        current = spec.load(run)
        if spec.PEER_RETRY not in current or any(os.path.lexists(run / (name + suffix)) for name in
                ("pipeline", "pipeline-attempt.json", "discovery-attempt.json") for suffix in ("", ".ready")):
            return False
        if not (run / NAME).exists():
            return not (run / "discovery").exists()
        if peer_research.present(run, peer_research.RESPONSE):
            pool, _ = peer_research.read_bound(run / "discovery/competitor-candidates.json", ready=False, max_bytes=4_194_304)
            _, result, _ = peer_research.read_state(run, current, pool)
            if result is None or result["status"] != "selected":
                return False
            peer_research.resolve(run, current, pool, peer_research.payload(current, pool, result["recommendations"]))
        admission, _ = peer_research.read_bound(run / NAME)
        pool, digest = peer_research.read_bound(run / "discovery/competitor-candidates.json", ready=False,
                                              max_bytes=4_194_304)
        return (admission["origin"] == current[spec.PEER_RETRY]
                and admission["checkpoint_sha256"] == digest
                and admission["proof"]["pool_sha256"] == spec.fingerprint(pool))
    except (LaunchError, OSError, KeyError, TypeError, ValueError):
        return False
