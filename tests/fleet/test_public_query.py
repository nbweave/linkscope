# -*- coding: utf-8 -*-
"""Offline tests for tools.public_query (policy public-query-v2): reviewed list AND format layer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.content_evidence import exact_key, target_safety
from tools.public_query import (MASK, POLICY, Review, ReviewError, credential_like, format_rule, load_reviews,
                                redacted, redacted_unless_reviewed, reviewed_rule)

# The query shapes of the 13 delivered-sample rows that carry one (2026-09-04 raw), on placeholder hosts.
PLAIN = [
    "https://club.example/?p=828",
    "https://site.example/s/cdn/?https://assembly.example/own-source-revenue-training",
    "https://who.example/simplesearch-rc?domainsimple=PERMIT-PORTAL.EXAMPLE",
    "https://hotel.example/bbs/sugano.cgi/www.tovery.net/www.skito?page10=val",
    "https://leit.example/modules.php?name=Pages&pa=showpage&pid=552",
    "https://blog.example/blogs/item/162-four-unusual-olympic-sports?start=2510",
    "https://coding.example/infusions/pro_download_panel/download.php?did=95",
    "https://zones.example/domain/list.php?part=2024/04/27/236",
    "https://mag.example/interview/detail.php?ID=29395",
]


def _reviews(*urls: str) -> dict[str, Review]:
    return {exact_key(u): Review(u, "a reviewer", "a public page; no credential, no side effect", "2026-10-01")
            for u in urls}


@pytest.mark.parametrize("url", PLAIN)
def test_the_sample_s_plain_queries_pass_the_format_layer_and_are_written_out_unchanged(url: str) -> None:
    assert target_safety(url) == "a query or fragment"
    assert format_rule(url) is None and redacted(url) == url


@pytest.mark.parametrize("url", PLAIN)
def test_a_plain_query_is_admitted_only_when_reviewed(url: str) -> None:
    assert reviewed_rule({})(url) == "a query not on the reviewed list"
    assert reviewed_rule(_reviews(url))(url) is None


@pytest.mark.parametrize("url", [
    # ordinary-looking secrets and side effects: no format sees them, so only a review can admit or refuse them
    "https://a.example/login.php?user=bob&password=hunter2",
    "https://a.example/feed?api_key=k29fj3",
    "https://a.example/list?action=unsubscribe&id=5",
])
def test_an_unreviewed_query_is_refused_whatever_it_looks_like(url: str) -> None:
    assert format_rule(url) is None  # the format layer cannot tell
    assert reviewed_rule({})(url) == "a query not on the reviewed list"


@pytest.mark.parametrize(("url", "reason"), [
    ("https://a.example/p?session=4f9Q2xLm8RtZ7vB1kP3sWc6N", "a credential-like query value"),
    ("https://a.example/p?h=9f86d081884c7d659a2feaa0c55ad015", "a credential-like query value"),
    ("https://a.example/p?t=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.dozjgNryP4J3jVmNHl0w5N",
     "a credential-like query value"),
    ("https://a.example/p?connect.sid=s%3Ak3Jq9Xb2LmPz7Rt.8vN4wQ1yF6hD0sGcEaZuIo2pLkMnBvCx",
     "a credential-like query value"),
    ("https://a.example/p?t=Zm9vYmFyMTIz+NDU2Nzg5MEFCQ0RFRkdI", "a credential-like query value"),
    ("https://a.example/p?email=user@mail.example", "an address-like query value"),
    ("https://a.example/p?email=user%40mail.example", "an address-like query value"),
    ("https://a.example/p?bob@mail.example", "an address-like query value"),
    ("https://a.example/p?page=1;access_token=abc", "a ';' in the query"),
    ("https://a.example/p?page=1%3Baccess_token=abc", "a ';' in the query"),
    ("https://a.example/p?q=1#top", "a fragment"),
    ("https://a.example/p?", "an empty query"),
    ("https://user:pw@a.example/p?q=1", "credentials in the URL"),
    ("https://localhost/p?q=1", "a local host name"),
    ("https://10.0.0.7/p?q=1", "a non-public address"),
    ("ftp://a.example/p?q=1", "not an http(s) URL with a host"),
    ("https://a.example/p?" + "&".join(f"k{n}=1" for n in range(17)), "more query parameters than the policy admits"),
    ("https://a.example/p?q=" + "a" * 600, "a query longer than the policy admits"),
])
def test_the_format_layer_refuses_even_a_reviewed_url(url: str, reason: str) -> None:
    assert format_rule(url) == reason
    assert reviewed_rule(_reviews(url) if exact_key(url) else {})(url) == reason


def test_a_url_without_a_query_is_judged_exactly_as_target_safety_judges_it() -> None:
    rule = reviewed_rule({})
    for url in ("https://a.example/p", "https://localhost/p", "https://user@a.example/p", "http://a.example/#x"):
        assert format_rule(url) == target_safety(url) and rule(url) == target_safety(url)


def test_credential_forms_and_plain_values() -> None:
    for secret in ("4f9Q2xLm8RtZ7vB1kP3sWc6N", "9f86d081884c7d659a2feaa0c55ad015", "s:k3Jq9Xb2LmPz7Rt.8vN4wQ1yF6hD0sGcEaZuIo2pLkMnBvCx"):
        assert credential_like(secret)
    for plain in ("828", "PERMIT-PORTAL.EXAMPLE", "2024/04/27/236", "showpage", "own-source-revenue-training",
                  "162-four-unusual-olympic-sports-2024", "RU", "hunter2"):
        assert not credential_like(plain)


def test_redaction_masks_userinfo_fragment_and_refused_values_with_no_hash() -> None:
    assert redacted("https://user:pw@a.example/p?q=1") == f"https://{MASK}@a.example/p?q=1"
    assert redacted("https://a.example/cb#access_token=SECRET") == f"https://a.example/cb#{MASK}"
    out = redacted("https://a.example/p?page=2&session=4f9Q2xLm8RtZ7vB1kP3sWc6N&mail=u@m.example&x;y=1")
    assert out == f"https://a.example/p?page=2&session={MASK}&mail={MASK}&{MASK}={MASK}"
    assert redacted("https://a.example/p") == "https://a.example/p"


def _write(tmp_path: Path, entries: list, policy: str = POLICY) -> Path:
    path = tmp_path / "reviewed.json"
    path.write_text(json.dumps({"policy": policy, "entries": entries}), encoding="utf-8")
    return path


def test_a_reviewed_list_is_loaded_with_its_bytes(tmp_path: Path) -> None:
    entry = {"url": PLAIN[0], "reviewer": "Operator", "reason": "page number", "date": "2026-10-01"}
    reviews, data = load_reviews(_write(tmp_path, [entry]))
    assert list(reviews) == [exact_key(PLAIN[0])] and data == (tmp_path / "reviewed.json").read_bytes()
    assert reviewed_rule(reviews)(PLAIN[0]) is None


@pytest.mark.parametrize("entries", [
    [{"url": PLAIN[0], "reviewer": "", "reason": "r", "date": "d"}],
    [{"url": PLAIN[0], "reviewer": "x", "reason": "r"}],
    [{"url": PLAIN[0], "reviewer": "x", "reason": "r", "date": "d", "extra": "e"}],
    [{"url": "https://a.example/p", "reviewer": "x", "reason": "r", "date": "d"}],
    [{"url": "https://a.example/p?t=4f9Q2xLm8RtZ7vB1kP3sWc6N", "reviewer": "x", "reason": "r", "date": "d"}],
    [{"url": PLAIN[0], "reviewer": "x", "reason": "r", "date": "d"}] * 2,
])
def test_an_unsound_list_admits_nothing(tmp_path: Path, entries: list) -> None:
    with pytest.raises(ReviewError):
        load_reviews(_write(tmp_path, entries))


def test_a_list_of_another_policy_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ReviewError):
        load_reviews(_write(tmp_path, [], policy="public-query-v1"))


def test_redaction_masks_an_encoded_semicolon_piece() -> None:
    assert redacted("https://a.example/p?page=1%3Baccess_token=abc") == f"https://a.example/p?page={MASK}"


def test_a_reader_s_output_masks_every_value_of_an_unlisted_query() -> None:
    url = "https://a.example/login.php?user=bob&password=hunter2"
    assert redacted(url) == url  # the format layer cannot see it
    assert redacted_unless_reviewed(url, {}) == f"https://a.example/login.php?user={MASK}&password={MASK}"
    listed = "https://club.example/?p=828"
    assert redacted_unless_reviewed(listed, _reviews(listed)) == listed
    assert redacted_unless_reviewed("https://a.example/p", {}) == "https://a.example/p"
