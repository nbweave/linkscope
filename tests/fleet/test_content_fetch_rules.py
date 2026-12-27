# -*- coding: utf-8 -*-
"""Socket-free tests for tools.content_fetch: robots matching, redirect and address
rules, the URL rule and the plan-only command. They run under the gate's offline
guard. The loopback-server tests are in test_content_fetch.py.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
from pathlib import Path

import pytest

import tools.content_fetch as cf
from tools.content_fetch import FetchLimits, Fetcher, redirect_move

TARGET = "https://client.example/services"


@pytest.mark.parametrize(("source", "location", "move"), [
    ("http://a.test/x", "https://a.test/y", None),         # the https upgrade on default ports
    ("http://a.test/x", "http://a.test/z", None),
    ("http://a.test:8080/x", "https://a.test/y", "other_port"),
    ("http://a.test/x", "https://a.test:8443/y", "other_port"),
    ("https://a.test/x", "http://a.test/y", "scheme_downgrade"),
    ("https://a.test/x", "https://www.a.test/y", "other_host"),
])
def test_only_same_origin_or_the_https_upgrade_is_followed(source: str, location: str, move: str | None) -> None:
    assert redirect_move(source, location) == move

def test_the_default_policy_refuses_loopback_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("connected")

    monkeypatch.setattr(socket, "create_connection", refuse)
    fetcher = Fetcher(FetchLimits(max_requests=5), resolver=lambda *_: ["127.0.0.1"])
    assert fetcher.fetch_page("http://donor.test:8080/post")["outcome"] == "address_refused"
    assert fetcher.budget.used == 0

@pytest.mark.parametrize("address", ["10.0.0.1", "169.254.169.254", "::1", "fd00::1", "100.64.0.1", "0.0.0.0"])
def test_the_default_policy_admits_only_global_addresses(address: str) -> None:
    assert cf._global_only(ipaddress.ip_address(address)) is False

def test_the_url_format_rule_applies_before_any_resolution() -> None:
    fetcher = Fetcher(FetchLimits(max_requests=5), resolver=lambda *_: pytest.fail("resolved"))
    for url in ("https://user:pw@donor.test/", "https://donor.test/p?token=x", "http://localhost/"):
        assert fetcher.fetch_page(url)["outcome"] == "excluded"

def test_the_command_only_plans_and_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: pytest.fail("network"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("dns"))
    sample = {"sample": [{"id": "a", "url_from": "https://donor.example/p"},
                         {"id": "b", "url_from": "https://donor2.example/p"}]}
    (tmp_path / "s.json").write_text(json.dumps(sample))
    (tmp_path / "t.json").write_text(json.dumps({"a": [TARGET], "b": ["https://client.example/p?x=1"]}))
    assert cf.main(["plan", str(tmp_path / "s.json"), str(tmp_path / "t.json")]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["pages_with_targets"] == 1 and printed["request_cap"] == cf.REQUESTS_PER_PAGE_MAX
    assert cf.main(["run"]) == 1

def test_the_fetcher_has_no_run_command_and_no_third_party_client() -> None:
    import ast

    source = (Path(__file__).resolve().parents[2] / "tools" / "content_fetch.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert not names & {"httpx", "requests", "urllib3", "aiohttp"}
    assert '"run"' not in source and "--execute" not in source

@pytest.mark.parametrize(("robots", "path", "allowed"), [
    ("User-agent: *\nDisallow: /*\n", "/post", False),
    ("User-agent: *\nAllow: /\nDisallow: /blog/\n", "/blog/x", False),
    ("User-agent: *\nDisallow: /blog/\nAllow: /blog/open\n", "/blog/open/1", True),
    ("User-agent: *\nAllow: /a\nDisallow: /a\n", "/a", True),                # Allow wins a tie
    ("User-agent: *\nDisallow: /*.php$\n", "/x.php", False),
    ("User-agent: *\nDisallow: /*.php$\n", "/x.php?y=1", True),
    ("\ufeffUser-agent: *\nDisallow: /\n", "/x", False),                     # a leading BOM
    ("User-agent: *\nDisallow: /\nUser-agent: LinkScopeFetcher\nAllow: /\n", "/x", True),
    ("User-agent: LinkScopeFetcher/2.0\nDisallow: /x\n", "/x", False),
    ("User-agent: *\nDisallow:\n", "/x", True),                               # an empty Disallow
    ("User-agent: *\nDisallow: /\u0441\u0442\n", "/%D1%81%D1%82", False),   # rules match encoded paths
    ("", "/x", True),
])
def test_robots_rules_follow_rfc_9309_matching(robots: str, path: str, allowed: bool) -> None:
    assert cf.robots_allows(cf.parse_robots(robots), "http://a.test" + path) is allowed

@pytest.mark.parametrize(("address", "allowed"), [
    ("::ffff:127.0.0.1", False), ("::ffff:10.0.0.1", False), ("64:ff9b::a00:1", False), ("64:ff9b:1::1", False),
    ("2002:a00:1::1", False), ("2002:808:808::1", False), ("2001:0:4136:e378:8000:63bf:3fff:fdd2", False),
    ("64:ff9b::808:808", False),
    ("8.8.8.8", True), ("2001:4860:4860::8888", True), ("::ffff:8.8.8.8", True),
])
def test_the_default_policy_judges_embedded_and_translated_addresses(address: str, allowed: bool) -> None:
    assert cf._global_only(ipaddress.ip_address(address)) is allowed

def test_a_pathological_robots_pattern_matches_in_linear_time() -> None:
    groups = cf.parse_robots("User-agent: *\nDisallow: /" + "*" * 200 + "x\n")
    start = time.monotonic()
    assert cf.robots_allows(groups, "http://a.test/" + "a" * 5000) is True
    assert cf.robots_allows(groups, "http://a.test/" + "a" * 5000 + "x") is False
    assert time.monotonic() - start < 0.5

@pytest.mark.parametrize(("robots", "path", "allowed"), [
    ("User-agent: *\nDisallow: /*?\n", "/page", True),
    ("User-agent: *\nDisallow: /*?\n", "/page?x=1", False),
    ("User-agent: *\nDisallow: /search?\n", "/search-tips/", True),
    ("User-agent: *\nDisallow: /search?\n", "/search?q=1", False),
    ("User-agent: *\nDisallow: /a*b*c$\n", "/a1b2c", False),
    ("User-agent: *\nDisallow: /a*b*c$\n", "/a1b2cd", True),
    ("User-agent: *\nDisallow: /a*b*c$\n", "/abc", False),
    ("User-agent: *\nDisallow: /ab*b$\n", "/ab", True),     # the anchored tail cannot reuse matched text
    ("User-agent: *\nDisallow: /*ab*b$\n", "/ab", True),    # nor can a piece after a middle piece
    ("User-agent: *\nDisallow: /*ab*b\n", "/ab", True),
    ("User-agent: *\nDisallow: /*ab*b\n", "/abxb", False),
])
def test_query_and_wildcard_rules_match_as_written(robots: str, path: str, allowed: bool) -> None:
    assert cf.robots_allows(cf.parse_robots(robots), "http://a.test" + path) is allowed


@pytest.mark.parametrize(("source", "location", "following"), [
    ("https://a.example/robots.txt", "https://b.example/robots.txt", "https://b.example/robots.txt"),
    ("http://a.example/robots.txt", "https://b.example:8443/robots.txt", "https://b.example:8443/robots.txt"),
    ("http://a.example/robots.txt", "http://b.example/robots.txt", "http://b.example/robots.txt"),
    ("https://a.example/robots.txt", "http://b.example/robots.txt", None),  # a downgrade
    ("https://a.example/robots.txt", "http://a.example/robots.txt", None),
    ("https://a.example/robots.txt", "https://u:p@b.example/robots.txt", None),
    ("https://a.example/robots.txt", "https://10.0.0.1/robots.txt", None),
    ("https://a.example/robots.txt", "ftp://b.example/robots.txt", None),
])
def test_a_robots_redirect_may_cross_hosts_but_never_downgrade_or_leave_the_url_rule(
        source: str, location: str, following: str | None) -> None:
    from tools.content_fetch import robots_redirect

    assert robots_redirect(source, location) == following


def test_the_worst_case_and_the_default_budget_are_kept_apart() -> None:
    from tools.content_fetch import REQUESTS_PER_PAGE_MAX, REQUESTS_PER_PAGE_WORST, FetchLimits

    assert FetchLimits(max_requests=1).max_robots_hops == 5 and FetchLimits(max_requests=1).max_page_hops == 3
    assert REQUESTS_PER_PAGE_WORST == 2 * (1 + 5) + (1 + 3) == 16 and REQUESTS_PER_PAGE_MAX == 8
