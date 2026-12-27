"""Complete legacy-shaped discovery proof from the actual offline automatic session."""

from pathlib import Path

from linkscope.launch import peer_research, session, session_protocol as protocol, spec
from tests.offline_ahrefs import DUMMY_API_KEY
from tests.test_automatic_launch_session import install_source, seed

ORIGIN = "156b2b2e8e014d9abd56eac173a92388"


def legacy_origin(tmp_path, monkeypatch, *, country="TW"):
    run = tmp_path / "runs" / ORIGIN / "run-1"
    def host(state):
        if state["status"] == "WAITING_PEER_SELECTION":
            current = spec.load(run)
            pool = protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304)
            origin = "pool_cardinality" if peer_research.eligible_count(current, pool) < 3 else "model_insufficient"
            protocol.new_record(run / peer_research.ASSESSMENT, peer_research.assessment(current, pool, origin))
            digest = peer_research.read_bound(run / peer_research.ASSESSMENT)[1]
            protocol.new_record(run / peer_research.RESPONSE, peer_research.response(current, pool, digest, "insufficient"))
            protocol.send(run, "cancel", {})
    with monkeypatch.context() as source_patch:
        install_source(source_patch)
        outcome = session.automatic(seed(country_code=country), run, key_reader=lambda: DUMMY_API_KEY, emit=host)
    assert outcome["status"] == "CANCELLED", outcome
    return run
