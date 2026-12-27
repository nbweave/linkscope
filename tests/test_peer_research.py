"""Private peer provenance, exact replay, cardinality and corruption boundaries."""

import json

import pytest

from linkscope.launch import peer_research as research, runtime, session_protocol as protocol
from linkscope.launch.automatic_selection import select_peers
from linkscope.launch.inputs import LaunchError
from tests.test_automatic_launch_selection import pool as original_pool, resolved


NAMES = ["shop-one.example", "shop-two.example", "shop-three.example"]


def recommendations(names=None):
    return [{"domain": name, "business_model_fit": True, "market_fit": True,
             "rationale": "Same retail business serving US customers.",
             "evidence": [{"kind": "public_evidence", "reference": "https://" + name + "/us/services",
                           "observation": "Retail offering for US customers."}]} for name in (names or NAMES)]


def prepare(run, current=None, pool=None, rows=None):
    current = resolved() if current is None else current
    pool = original_pool() if pool is None else pool
    rows = recommendations() if rows is None else rows
    origin = "pool_cardinality" if research.eligible_count(current, pool) < 3 else "model_insufficient"
    protocol.new_record(run / research.ASSESSMENT, research.assessment(current, pool, origin))
    _, digest = research.read_bound(run / research.ASSESSMENT)
    urls = frozenset(item["reference"] for row in rows for item in row["evidence"] if item["kind"] == "public_evidence")
    result = research.response(current, pool, digest, "selected", rows, urls)
    protocol.new_record(run / research.RESPONSE, result)
    research.seal(run, current, pool)
    return current, pool, research.payload(current, pool, result["recommendations"])


def test_research_preserves_original_selector_and_record_shape(tmp_path):
    current, pool, payload = prepare(tmp_path)
    with pytest.raises(LaunchError, match="out-of-pool"):
        select_peers(current, pool, payload)
    selected, hashes = research.resolve(tmp_path, current, pool, payload)
    assert selected["competitors"] == NAMES
    assert set(hashes) == set(research.FILES)
    assert set(selected) == {"version", "launch_sha256", "pool_sha256", "selection_status",
                             "operator_confirmed", "competitors", "recommendations"}
    assert selected["version"] == 2 and selected["operator_confirmed"] is False
    assert selected["selection_status"] == "web_research_derived"
    (tmp_path / "discovery").mkdir()
    (tmp_path / "discovery" / "competitor-candidates.json").write_text(json.dumps(pool))
    protocol.new_record(tmp_path / "automatic-selection.json", selected)
    assert runtime.selected_competitors(tmp_path, current) == NAMES


@pytest.mark.parametrize("name", research.FILES)
@pytest.mark.parametrize("change", ["missing", "missing_ready", "corrupt", "metadata", "orphan_ready"])
def test_any_partial_or_changed_basis_refuses_even_for_in_pool_selection(tmp_path, name, change):
    current, pool, payload = prepare(tmp_path, rows=recommendations(["a.example", "b.example", "c.example"]))
    path = tmp_path / name
    if change in {"missing", "orphan_ready"}:
        path.unlink()
        if change == "missing":
            (tmp_path / (name + ".ready")).unlink()
    elif change == "missing_ready":
        (tmp_path / (name + ".ready")).unlink()
    elif change == "corrupt":
        path.write_text("{")
    else:
        data = json.loads(path.read_text())
        data["country_code"] = "TW"
        path.write_text(json.dumps(data))
    with pytest.raises(LaunchError):
        research.resolve(tmp_path, current, pool, payload)


@pytest.mark.parametrize("change", ["spec", "country", "pool", "payload", "observed", "recommendations"])
def test_foreign_or_drifted_provenance_refuses(tmp_path, change):
    current, pool, payload = prepare(tmp_path)
    if change == "spec":
        current["top_pages_limit"] = 10
    elif change == "country":
        current["country_code"] = "TW"
    elif change == "pool":
        pool["candidates"].append({"domain": "another.example"})
        pool["candidate_count"] += 1
    elif change == "payload":
        payload["recommendations"][0]["rationale"] = "Different choice."
    else:
        path = tmp_path / research.RESPONSE
        data = json.loads(path.read_text())
        if change == "observed":
            data["observed_urls"].append("https://unobserved.example/")
        else:
            data["recommendations"][0]["rationale"] = "Changed stored rationale."
        path.write_text(json.dumps(data))
    with pytest.raises(LaunchError):
        research.resolve(tmp_path, current, pool, payload)


@pytest.mark.parametrize("change", ["two", "four", "duplicate", "client", "falsefit", "unavailable",
                                    "fabricated_ahrefs", "query", "credentials", "unobserved_claim"])
def test_research_selection_boundaries(tmp_path, change):
    current, pool, rows = resolved(), original_pool(), recommendations()
    if change == "two":
        rows.pop()
    elif change == "four":
        rows += recommendations(["four.example"])
    elif change == "duplicate":
        rows[1]["domain"] = rows[0]["domain"].upper()
    elif change == "client":
        rows[0]["domain"] = current["domain"]
    elif change == "falsefit":
        rows[0]["market_fit"] = False
    elif change == "unavailable":
        rows[0]["domain"] = "a.example"
        pool["candidates"][0]["selectable"] = False
    elif change == "fabricated_ahrefs":
        rows[0]["evidence"].append({"kind": "ahrefs_candidate", "reference": rows[0]["domain"], "observation": "DR 80."})
    elif change == "query":
        rows[0]["evidence"][0]["reference"] += "?tracking=unnecessary"
    elif change == "credentials":
        rows[0]["evidence"][0]["reference"] = "https://user:dummy@shop-one.example/us/services"
    else:
        rows[0]["rationale"] += " https://invented.example/proof"
    with pytest.raises(LaunchError):
        prepare(tmp_path, current, pool, rows)


def test_original_member_can_keep_real_ahrefs_evidence(tmp_path):
    rows = recommendations(["a.example", *NAMES[1:]])
    rows[0]["evidence"].append({"kind": "ahrefs_candidate", "reference": "a.example", "observation": "Observed original candidate."})
    current, pool, payload = prepare(tmp_path, rows=rows)
    selected, _ = research.resolve(tmp_path, current, pool, payload)
    assert selected["recommendations"][0]["evidence"] == rows[0]["evidence"]


def test_assessment_alone_never_admits_selection(tmp_path):
    current, pool = resolved(), original_pool()
    protocol.new_record(tmp_path / research.ASSESSMENT, research.assessment(current, pool, "model_insufficient"))
    with pytest.raises(LaunchError):
        research.resolve(tmp_path, current, pool, research.payload(current, pool, recommendations()))


@pytest.mark.parametrize("change", ["all_research_deleted", "seal_deleted", "ordinary_status"])
def test_in_pool_researched_record_cannot_downgrade_on_runtime_replay(tmp_path, change):
    current, pool, payload = prepare(tmp_path, rows=recommendations(["a.example", "b.example", "c.example"]))
    selected, _ = research.resolve(tmp_path, current, pool, payload)
    (tmp_path / "discovery").mkdir()
    (tmp_path / "discovery" / "competitor-candidates.json").write_text(json.dumps(pool))
    if change == "ordinary_status":
        selected["selection_status"] = "evidence_derived"
    protocol.new_record(tmp_path / "automatic-selection.json", selected)
    if change == "all_research_deleted":
        for name in research.FILES:
            (tmp_path / name).unlink()
            (tmp_path / (name + ".ready")).unlink()
        assert not research.active(tmp_path)
    elif change == "seal_deleted":
        (tmp_path / research.SEAL).unlink()
        (tmp_path / (research.SEAL + ".ready")).unlink()
    with pytest.raises(LaunchError):
        runtime.selected_competitors(tmp_path, current)


def test_ordinary_legacy_selection_replays_without_research_artifacts(tmp_path):
    current, pool = resolved(), original_pool()
    payload = research.payload(current, pool, recommendations(["a.example", "b.example", "c.example"]))
    selected = select_peers(current, pool, payload)
    assert selected["selection_status"] == "evidence_derived"
    (tmp_path / "discovery").mkdir()
    (tmp_path / "discovery" / "competitor-candidates.json").write_text(json.dumps(pool))
    protocol.new_record(tmp_path / "automatic-selection.json", selected)
    assert runtime.selected_competitors(tmp_path, current) == ["a.example", "b.example", "c.example"]
    assert not research.active(tmp_path)


def test_read_bound_hashes_the_validated_bytes_and_checks_aliases(tmp_path):
    import hashlib

    path = tmp_path / "record.json"
    protocol.new_record(path, {"test": "value"})
    value, digest = research.read_bound(path)
    assert value == {"test": "value"} and digest == hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / "alias.json").symlink_to(path)
    with pytest.raises(LaunchError):
        research.read_bound(tmp_path / "alias.json", ready=False)


def test_research_verification_without_posix_open_flags(tmp_path, monkeypatch):
    import os

    current, pool, payload = prepare(tmp_path)
    for name in ("O_NOFOLLOW", "O_NONBLOCK"):
        monkeypatch.delattr(os, name, raising=False)
    # Exercise all three reads and the seal, not just construction of the flags.
    selected, hashes = research.resolve(tmp_path, current, pool, payload)
    assert selected["competitors"] == NAMES and set(hashes) == set(research.FILES)
    (tmp_path / (research.SEAL + ".ready")).unlink()
    with pytest.raises(LaunchError):
        research.resolve(tmp_path, current, pool, payload)


def test_cold_proof_helpers_import_without_executing_linux_service_capabilities(tmp_path):
    import subprocess
    import sys

    # The native CLI may validate proofs before any service module has been imported.
    # No executable probe, socket, /proc read or process-management operation belongs here.
    code = '''
import builtins, os, subprocess, sys
from pathlib import Path
def deny(*args, **kwargs):
    raise AssertionError("service execution reached portable peer verification")
def audit(event, args):
    if event.startswith("socket."):
        deny()
sys.addaudithook(audit)
subprocess.Popen = deny
for name in ("O_NOFOLLOW", "O_NONBLOCK", "killpg", "pidfd_open"):
    if hasattr(os, name):
        delattr(os, name)
original_open = builtins.open
def no_proc(path, *args, **kwargs):
    if str(path).startswith("/proc/"):
        deny()
    return original_open(path, *args, **kwargs)
builtins.open = no_proc
from linkscope.launch import peer_research as research
from linkscope.launch import session_protocol as protocol, spec
assert "linkscope.service.claude" not in sys.modules
current = spec.normalize_automatic({"domain":"client.example", "geo":"tier1", "vertical":"standard", "country_code":"US"})
pool = {"checkpoint_version":"1.0.0", "artifact_kind":"competitor_approval_checkpoint", "approval_required":True,
        "client_domain":"client.example", "country_code":"US", "required_approved_count":{"min":3,"max":6},
        "candidate_response_complete":True, "candidate_count":0, "candidates":[]}
run = Path(sys.argv[1])
protocol.new_record(run / research.ASSESSMENT, research.assessment(current, pool, "pool_cardinality"))
_, digest = research.read_bound(run / research.ASSESSMENT)
rows = [{"domain":name+".example", "business_model_fit":True, "market_fit":True, "rationale":"Same business and market.",
         "evidence":[{"kind":"public_evidence", "reference":"https://"+name+".example/us/services", "observation":"US offering."}]}
        for name in ("one","two","three")]
observed = frozenset(row["evidence"][0]["reference"] for row in rows)
response = research.response(current, pool, digest, "selected", rows, observed)
protocol.new_record(run / research.RESPONSE, response)
research.seal(run, current, pool)
assert research.resolve(run, current, pool, research.payload(current, pool, rows))[0]["competitors"] == [row["domain"] for row in rows]
'''
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
