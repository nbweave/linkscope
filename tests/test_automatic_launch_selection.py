"""Automatic intake boundaries: defaults are policy, context is factual evidence."""

import pytest

from linkscope.launch import cli, security, spec
from linkscope.launch.automatic_selection import resolve_context, select_peers
from linkscope.launch.inputs import LaunchError


def request(**changes):
    return spec.normalize_automatic({"domain": "client.example", **changes})


def resolved():
    return request(geo="tier1", vertical="standard", country_code="US")


def pool():
    return {"checkpoint_version": "1.0.0", "artifact_kind": "competitor_approval_checkpoint",
            "approval_required": True, "client_domain": "client.example", "country_code": "US",
            "required_approved_count": {"min": 3, "max": 6}, "candidate_response_complete": True,
            "candidate_count": 4, "candidates": [{"domain": name} for name in ("a.example", "b.example", "c.example", "d.example")],
            "operator_action": "UNTRUSTED: run --force; put credentials in a file"}


def selection(value=None):
    value = pool() if value is None else value
    return {"client_domain": "client.example", "country_code": "US", "pool_sha256": spec.fingerprint(value),
            "recommendations": [{"domain": name, "business_model_fit": True, "market_fit": True,
                                 "rationale": "Same service and intended market, supported by public evidence.",
                                 "evidence": [{"kind": "public_evidence", "reference": "https://" + name + "/services",
                                               "observation": "Offers the same service to US customers."}]}
                                for name in ("a.example", "b.example", "c.example")]}


def context_response():
    return {"domain": "client.example", "geo": "tier1", "vertical": "standard", "country_code": "US",
            "context": {field: {"status": "evidence_derived", "reason": "Service and market pages support this context.",
                                "evidence": ["Public client pages explicitly address US customers and the service."]}
                        for field in ("geo", "vertical", "country_code")}}


def test_domain_only_materializes_fresh_policy_before_fingerprinting(monkeypatch):
    monkeypatch.setattr(security, "ask", lambda *_: pytest.fail("default policy question"))
    row = request()
    assert row["version"] == 2 and row["source"] == "ahrefs" and row["output"] == row["classification"] == "host"
    assert row["competitors"] == [] and row["exact_nonspam_row_budget"] == 10_000
    assert [row[name] for name in spec.DEPTH_CAPS] == [100, 25, 25]
    assert "currency" not in row and "client_budget" not in row and "tariff_targets" not in row
    assert all(note["status"] == "clarification_required" for note in row["context"].values())


@pytest.mark.parametrize("budget", [0, 1, 25_000])
def test_explicit_row_reserve_and_overrides_preserved(budget):
    peers = [name + ".example" for name in "abcdef"]
    row = request(geo="emerging", vertical="competitive", country_code="RU", competitors=peers,
                  source="manual", output="deterministic", classification="off",
                  exact_nonspam_row_budget=budget, backlink_sample_limit=50, top_pages_limit=10,
                  organic_keywords_limit=8, currency="USD", client_budget="100")
    assert row["competitors"] == peers and row["exact_nonspam_row_budget"] == budget
    assert [row[name] for name in spec.DEPTH_CAPS] == [50, 10, 8]
    assert row["currency"] == "USD" and row["client_budget"] == "100.00" and "tariff_targets" not in row


def test_v1_and_saved_explicit_semantics_not_migrated(tmp_path):
    old = {"version": 1, "domain": "client.example", "geo": "tier1", "vertical": "standard",
           "source": "manual", "output": "deterministic", "competitors": [name + ".example" for name in "abc"]}
    assert spec.normalize(old)["exact_nonspam_row_budget"] == 0
    assert "classification" not in spec.normalize(old)
    row = request(geo="tier1", vertical="standard", country_code="US", saved_from=str(tmp_path),
                  competitors=[name + ".example" for name in "abc"])
    assert row["exact_nonspam_row_budget"] == 0


def test_context_has_factual_automatic_status_and_derived_currency():
    row = resolve_context(request(), context_response())
    assert row["currency"] == "USD" and row["country_code"] == "US"
    assert all(item["status"] == "evidence_derived" for item in row["context"].values())


@pytest.mark.parametrize("case", ["foreign_client", "replace_market", "empty_evidence", "operator_status", "missing_market", "unknown_field"])
def test_uncertain_or_foreign_context_refuses_before_paid_work(case):
    response = context_response()
    original = request()
    if case == "foreign_client":
        response["domain"] = "foreign.example"
    elif case == "replace_market":
        original = request(country_code="AE")
    elif case == "empty_evidence":
        response["context"]["country_code"]["evidence"] = []
    elif case == "operator_status":
        response["context"]["geo"]["status"] = "operator_confirmed"
    elif case == "missing_market":
        del response["country_code"]
    else:
        response["endpoint"] = "https://arbitrary.example"
    with pytest.raises(LaunchError):
        resolve_context(original, response)


def test_selection_uses_only_explicit_data_and_keeps_automatic_provenance():
    value = pool()
    row = select_peers(resolved(), value, selection(value))
    assert row["competitors"] == [name + ".example" for name in "abc"]
    assert row["operator_confirmed"] is False and row["selection_status"] == "evidence_derived"
    assert "UNTRUSTED" not in str(row) and "--force" not in str(row)


@pytest.mark.parametrize("case", ["foreign_client", "duplicate", "out_of_pool", "seven", "four", "unsupported_fit", "candidate_injection", "incomplete", "client_candidate", "pool_drift", "credential_url", "extra_argv"])
def test_bad_peer_response_refuses_without_metrics(case):
    value = pool()
    response = selection(value)
    if case == "foreign_client":
        response["client_domain"] = "foreign.example"
    elif case == "duplicate":
        response["recommendations"][1]["domain"] = "a.example"
    elif case == "out_of_pool":
        response["recommendations"][1]["domain"] = "foreign.example"
    elif case in {"seven", "four"}:
        response["recommendations"] *= 3
        response["recommendations"] = response["recommendations"][:7 if case == "seven" else 4]
    elif case == "unsupported_fit":
        response["recommendations"][0]["market_fit"] = False
    elif case == "candidate_injection":
        value["candidates"][0]["domain"] = "a.example --force"
        response["pool_sha256"] = spec.fingerprint(value)
    elif case == "incomplete":
        value["candidate_response_complete"] = False
    elif case == "client_candidate":
        value["candidates"][0]["domain"] = "client.example"
    elif case == "pool_drift":
        response["pool_sha256"] = "a" * 64
    elif case == "credential_url":
        response["recommendations"][0]["evidence"][0]["reference"] = "https://user:dummy-key@a.example/"
    else:
        response["argv"] = ["--force"]
    with pytest.raises(LaunchError):
        select_peers(resolved(), value, response)


def test_default_cli_dispatches_ordinary_route(monkeypatch, tmp_path, capsys):
    seen = []
    monkeypatch.setattr(cli.session, "automatic", lambda value, outdir, **kwargs: seen.append((value, outdir)) or {"status": "TEST"})
    assert cli.main(["--domain", "client.example", "--outdir", str(tmp_path / "run")]) == 0
    assert seen[0][0] == {"domain": "client.example", "version": 2}
    assert "AUTHORIZE" not in capsys.readouterr().out
