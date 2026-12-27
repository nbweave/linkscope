"""Cold native workers consume only immutable claim-local contracts, offline."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import time
from types import SimpleNamespace
from xml.etree import ElementTree

from jsonschema import Draft202012Validator
import pytest

from linkscope.pipeline import _vendor_classification_jobs as jobs
from tests.test_native_classification_leases import host_receipt
from tests.test_vendor_classification_jobs import packet, receipt


@pytest.fixture
def queue_factory(tmp_path):
    sequence = 0

    def build(*, count=1, frozen=False, adapter="native", records=None):
        nonlocal sequence
        sequence += 1
        root = tmp_path / str(sequence)
        prompt = jobs._ROOT / "docs/contracts/vendor-classification-prompt-v1.xml"
        schema = jobs._ROOT / "design/schemas/vendor-classification-response.schema.json"
        binding = dict(invocation_id="1" * 32, collection_run_id="synthetic-jobs",
                       profile_id="vendor-context-v1", profile_sha256="a" * 64,
                       manifest_fingerprint="synthetic", run_start_sha256="b" * 64,
                       started_unix=time.time() - 1, deadline_unix=None, country="US", taxonomy="b501",
                       prompt_sha256=sha256(prompt.read_bytes()).hexdigest(),
                       schema_sha256=sha256(schema.read_bytes()).hexdigest())
        jobs.create(root, binding, requested_workers=1)
        records = records or [receipt(count=count)]
        document = packet(records)
        jobs.enqueue(root, document, records)
        if frozen:
            freeze(root, binding, document, records)
        jobs.capability(root, adapter_id=("native-task-once-v1:synthetic-coordinator-epoch"
                                         if adapter == "native" else "codex-app-server-v1"),
                        model_subagents=True, capacity=1, available_workers=1)
        claim = jobs.claim(root, worker_id="native-alias-1")
        return SimpleNamespace(root=root, binding=binding, claim=claim,
                               records=records, document=document, worker_id="native-alias-1")

    return build


def freeze(root, binding, document, records):
    baseline = {"donors": [dict(subject_domain=row["subject_domain"], donor_domain=row["donor_domain"],
                                all_categories=["other"]) for row in document["donors"]]}
    identity = {key: value for key, value in binding.items() if key not in
                {"collection_run_id", "country", "taxonomy", "profile_id", "profile_sha256"}}
    identity.update(contract=document["contract"], run_id="synthetic-jobs", raw_sha256="c" * 64,
                    context_sha256="d" * 64, baseline_sha256="e" * 64,
                    packet_sha256=sha256(jobs._bytes(document)).hexdigest())
    jobs.freeze(root, document, identity, records, baseline)


def constant(schema):
    if "const" in schema:
        return deepcopy(schema["const"])
    assert schema.get("type") == "object", "A cold worker cannot invent unavailable identity hashes."
    return {key: constant(value) for key, value in schema["properties"].items()}


def cold_response(claim, *, category="other"):
    """Build an output from the returned files, without queue state or final identity."""
    supplied = json.loads(Path(claim["packet_path"]).read_bytes())
    schema = json.loads(Path(claim["schema_path"]).read_bytes())
    prompt = ElementTree.fromstring(Path(claim["prompt_path"]).read_bytes())
    assert prompt.find("task") is not None
    value = {key: constant(rule) for key, rule in schema["properties"].items() if key != "results"}
    value["results"] = []
    for donor in supplied["donors"]:
        row = donor["rows"][0]
        refs = ([] if category == "other" else
                [dict(row_id=row["row_id"], field="url_from", value=row["fields"]["url_from"])])
        result = dict(donor_id=donor["donor_id"], category=category, confidence="low",
                      reason="Synthetic offline context hypothesis.", evidence_refs=refs)
        if supplied["contract"]["version"] == 2:
            result["network_refs"] = []
        value["results"].append(result)
    Draft202012Validator(schema).validate(value)
    return value, supplied, schema


def native_args(queue):
    return {"worker_id": queue.worker_id, **{key: queue.claim[key] for key in
            ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")}}


def terminal(queue, *, name="/root/synthetic_native_task"):
    args = native_args(queue)
    jobs.bind_native_task(queue.root, **args,
                         receipt=host_receipt(SimpleNamespace(now=time.time()), creation=True, name=name))
    jobs.native_task_terminal(queue.root, **args,
                             receipt=host_receipt(SimpleNamespace(now=time.time()), sequence=2,
                                                  status={"completed": None}, name=name))


def complete(queue, value):
    jobs._new(Path(queue.claim["response_path"]), jobs._bytes(value))
    return jobs.complete(queue.root, job_id=queue.claim["job_id"], lease_id=queue.claim["lease_id"],
                         worker_id=queue.worker_id)


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("category", ["other", "articles", "crowd", "submits", "regional_directory"])
def test_returned_native_contract_accepts_cold_worker_response(queue_factory, frozen, category):
    queue = queue_factory(frozen=frozen)
    assert (queue.root / "identity.json").exists() is frozen
    value, _, _ = cold_response(queue.claim, category=category)
    terminal(queue)
    assert complete(queue, value) == {"status": "completed", "provisional": not frozen}


def test_native_prompt_retains_policy_and_replaces_whole_population_task(queue_factory):
    queue = queue_factory()
    generated = ElementTree.fromstring(Path(queue.claim["prompt_path"]).read_bytes())
    original = ElementTree.fromstring((queue.root / "prompt.xml").read_bytes())
    assert generated.find("task").text != original.find("task").text
    assert "raw_sha256" not in generated.find("task").text
    assert queue.claim["response_path"] in generated.find("task").text
    for child in original:
        if child.tag not in {"task", "bounds"}:
            assert ElementTree.tostring(generated.find(child.tag)) == ElementTree.tostring(child)
    assert sha256((queue.root / "prompt.xml").read_bytes()).hexdigest() == queue.binding["prompt_sha256"]
    assert sha256((queue.root / "response.schema.json").read_bytes()).hexdigest() == queue.binding["schema_sha256"]


def test_optional_app_server_claim_keeps_canonical_paths_and_hashes(queue_factory):
    queue = queue_factory(adapter="codex")
    assert Path(queue.claim["prompt_path"]) == queue.root / "prompt.xml"
    assert Path(queue.claim["schema_path"]) == queue.root / "response.schema.json"
    assert sha256(Path(queue.claim["prompt_path"]).read_bytes()).hexdigest() == queue.binding["prompt_sha256"]
    assert sha256(Path(queue.claim["schema_path"]).read_bytes()).hexdigest() == queue.binding["schema_sha256"]


@pytest.mark.parametrize("field", ["job_id", "lease_id", "attempt", "packet_sha256", "session_sha256"])
def test_generated_schema_and_complete_reject_changed_assignment(queue_factory, field):
    queue = queue_factory()
    value, _, schema = cold_response(queue.claim)
    value[field] = 2 if field == "attempt" else "f" * 64
    assert not Draft202012Validator(schema).is_valid(value)
    terminal(queue)
    with pytest.raises(jobs.JobProtocolError, match="stale_shard_response"):
        complete(queue, value)


def test_schema_retains_v2_network_requirement_and_donor_membership(queue_factory):
    queue = queue_factory(count=2)
    value, _, schema = cold_response(queue.claim)
    without_network = deepcopy(value)
    del without_network["results"][0]["network_refs"]
    assert not Draft202012Validator(schema).is_valid(without_network)
    foreign = deepcopy(value)
    foreign["results"][0]["donor_id"] = "foreign"
    assert not Draft202012Validator(schema).is_valid(foreign)
    duplicate = deepcopy(value)
    duplicate["results"][1] = deepcopy(duplicate["results"][0])
    terminal(queue)
    with pytest.raises(jobs.JobProtocolError, match="shard_membership_mismatch"):
        complete(queue, duplicate)


def test_bad_local_citation_still_fails_canonical_validation(queue_factory):
    queue = queue_factory(count=2)
    value, supplied, schema = cold_response(queue.claim, category="articles")
    value["results"][0]["evidence_refs"][0]["row_id"] = supplied["donors"][1]["rows"][0]["row_id"]
    Draft202012Validator(schema).validate(value)
    terminal(queue)
    with pytest.raises(jobs.JobProtocolError, match="invalid_shard_response"):
        complete(queue, value)


@pytest.mark.parametrize("field", ["prompt_path", "schema_path"])
def test_changed_focused_contract_is_refused_without_terminal_admission(queue_factory, field):
    queue = queue_factory()
    cold_response(queue.claim)
    path = Path(queue.claim[field])
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(jobs.JobProtocolError, match="worker_contract_changed"):
        terminal(queue)


def test_frozen_resume_preserves_claim_contract_and_validated_response(queue_factory):
    queue = queue_factory()
    value, _, _ = cold_response(queue.claim)
    frozen_contract = {name: Path(queue.claim[name]).read_bytes() for name in ("prompt_path", "schema_path")}
    terminal(queue)
    assert complete(queue, value)["provisional"] is True
    freeze(queue.root, queue.binding, queue.document, queue.records)
    jobs.create(queue.root, queue.binding, requested_workers=1)
    assert all(Path(queue.claim[name]).read_bytes() == content for name, content in frozen_contract.items())
    assembled = jobs.assemble(queue.root)
    assert assembled["results"] == value["results"]
    Draft202012Validator(json.loads((queue.root / "response.schema.json").read_bytes())).validate(assembled)


def offered_receipt(subject="client.example", count=3):
    retained = receipt(subject=subject, count=count)
    for index, row in enumerate(retained["rows"]):
        root = f"offered-{subject}-{index}.example"
        url = "https://" + root + "/campaigns/independent-business-resource-distribution"
        row["fields"].update(url_from=url, root_name_source=root, is_content=True)
        row["context"].update(url_from=url, root_name_source=root)
        row["context"]["record_identity"]["url_from"] = url
        text = "Buy link placements from our private blog network. Editorial review is required."
        row["context"]["sides"]["left"].update(text=text, chars=len(text))
    return retained


def pbn_response(claim):
    value, supplied, schema = cold_response(claim, category="pbn")
    for result, donor in zip(value["results"], supplied["donors"], strict=True):
        row = donor["rows"][0]
        result["evidence_refs"].append(dict(row_id=row["row_id"], field="snippet_left",
                                            value=row["context"]["sides"]["left"]["text"]))
        result["network_refs"] = [dict(family_id=family["family_id"], summary_sha256=family["summary_sha256"])
                                  for family in supplied["network_families"]
                                  if donor["donor_id"] in family["member_donor_ids"]]
        assert result["network_refs"]
    Draft202012Validator(schema).validate(value)
    return value, supplied, schema


@pytest.mark.parametrize("frozen", [False, True])
def test_pbn_family_and_exact_local_evidence_remain_canonically_validated(queue_factory, frozen):
    queue = queue_factory(records=[offered_receipt()], frozen=frozen)
    value, supplied, schema = pbn_response(queue.claim)
    assert len(supplied["network_families"]) == 1
    assert len(value["results"]) == 3
    terminal(queue)
    assert complete(queue, value) == {"status": "completed", "provisional": not frozen}
    assert Draft202012Validator(schema).is_valid(value)


def test_pbn_forged_family_still_refuses_schema_valid_response(queue_factory):
    queue = queue_factory(records=[offered_receipt()])
    value, _, schema = pbn_response(queue.claim)
    value["results"][0]["network_refs"][0]["summary_sha256"] = "f" * 64
    Draft202012Validator(schema).validate(value)
    terminal(queue)
    with pytest.raises(jobs.JobProtocolError, match="invalid_shard_response"):
        complete(queue, value)


def test_family_reconciliation_supersedes_old_contract_and_accepts_focused_replacement(queue_factory):
    queue = queue_factory(records=[offered_receipt()])
    old_value, old_packet, _ = pbn_response(queue.claim)
    old_claim = deepcopy(queue.claim)
    old_contract = Path(old_claim["schema_path"]).read_bytes()
    args = native_args(queue)
    jobs.bind_native_task(queue.root, **args,
                         receipt=host_receipt(SimpleNamespace(now=time.time()), creation=True))
    final_records = queue.records + [offered_receipt(subject="peer.example", count=1)]
    final_packet = packet(final_records)
    freeze(queue.root, queue.binding, final_packet, final_records)
    jobs.native_task_terminal(queue.root, **args, accept_result=False,
                             receipt=host_receipt(SimpleNamespace(now=time.time()), sequence=2,
                                                  status={"completed": None}))
    queue.worker_id = "native-alias-2"
    queue.claim = jobs.claim(queue.root, worker_id=queue.worker_id)
    value, focused, schema = pbn_response(queue.claim)
    assert focused["network_families"] != old_packet["network_families"]
    assert len(value["results"]) == 4
    assert not Draft202012Validator(schema).is_valid(old_value)
    assert Path(old_claim["schema_path"]).read_bytes() == old_contract
    terminal(queue, name="/root/reconciled_native_task")
    assert complete(queue, value) == {"status": "completed", "provisional": False}
    assert jobs.assemble(queue.root)["results"] == value["results"]


def test_bounded_retry_uses_new_contract_without_rewriting_prior_attempt(queue_factory):
    queue = queue_factory()
    old_value, _, old_schema = cold_response(queue.claim)
    old_contract = Path(queue.claim["schema_path"]).read_bytes()
    old_path = queue.claim["schema_path"]
    terminal(queue)
    jobs.native_task_terminal(queue.root, **native_args(queue), accept_result=False,
                             receipt=host_receipt(SimpleNamespace(now=time.time()), sequence=3,
                                                  status={"completed": None}))
    queue.worker_id = "native-alias-2"
    queue.claim = jobs.claim(queue.root, worker_id=queue.worker_id)
    value, _, schema = cold_response(queue.claim)
    assert value["attempt"] == old_value["attempt"] + 1
    assert not Draft202012Validator(old_schema).is_valid(value)
    assert not Draft202012Validator(schema).is_valid(old_value)
    assert Path(old_path).read_bytes() == old_contract
    terminal(queue, name="/root/retry_native_task")
    assert complete(queue, value)["status"] == "completed"


def test_explicit_v1_result_contract_still_forbids_network_refs(queue_factory):
    from linkscope.pipeline import _vendor_classification_shard as worker_contract

    queue = queue_factory()
    value, supplied, _ = cold_response(queue.claim)
    supplied["contract"] = {"id": "vendor-classification", "version": 1}
    canonical = json.loads((queue.root / "response.schema.json").read_bytes())
    schema = worker_contract.schema(canonical, supplied, value)
    del value["results"][0]["network_refs"]
    Draft202012Validator(schema).validate(value)
    value["results"][0]["network_refs"] = []
    assert not Draft202012Validator(schema).is_valid(value)
