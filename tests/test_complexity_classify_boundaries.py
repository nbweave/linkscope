"""Cross-family classifier contracts, independent of the cascade decomposition."""

from __future__ import annotations

import socket

import pytest

from linkscope.modules import classify as classifier
from linkscope.modules import classify_rules as rules


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("live transport forbidden in classifier boundary tests")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        # 0.1.3, classifier spec: on a profile page without a message the Q&A host,
        # a forum page category and a forum engine name the site, not a
        # message, so none of them yields a crowd hit.
        ({}, ["profile_no_message"]),
        ({"page_category_source": "/Forums"}, ["profile_no_message"]),
        (
            {"page_type_source": "/Forum/Thread"},
            ["crowd_qa_host", "crowd_page_type"],
        ),
        ({"powered_by": ["phpBB"]}, ["profile_no_message"]),
        (
            {"url_from": "https://reddit.com/profile/person#comment-3"},
            ["crowd_qa_host", "crowd_comment_fragment"],
        ),
    ],
)
def test_host_or_category_is_not_discussion_evidence(
    extra: dict, expected: list[str],
) -> None:
    row = {"url_from": "https://reddit.com/profile/person", **extra}
    features = classifier.extract_features(row, "reddit.com")
    hits = rules.apply_host_and_url_rules(features, "b501")
    assert [hit.rule_id for hit in hits] == expected


@pytest.mark.parametrize(
    ("taxonomy", "expected"),
    [
        ("b501", ["mini_pbn_b501"]),
        ("tza", ["web2_articles_tza", "articles_url", "articles_page_type"]),
    ],
)
def test_mini_pbn_suppression_is_taxonomy_specific(
    taxonomy: str, expected: list[str],
) -> None:
    features = classifier.extract_features(
        {
            "url_from": "https://medium.com/blog/story",
            "is_content": True,
            "page_type_source": "/Article/How_to",
        },
        "medium.com",
    )
    assert [hit.rule_id for hit in rules.apply_host_and_url_rules(features, taxonomy)] == expected


def test_reduction_separates_winner_ties_from_evidence_order_and_review() -> None:
    # The versioned deterministic policy uses stable tie-breaking independent
    # of source order. A losing category still cannot demand review.
    hits = [
        rules.Hit("crowd", "first", ("shared", "z"), 0.8, "z"),
        rules.Hit("crowd", "second", ("shared", "a"), 0.8, "a"),
        rules.Hit("submits", None, ("submit", "shared"), 0.99, "s", True),
    ]
    assert classifier._reduce_hits(hits, pbn_review=False) == (
        "crowd", ["crowd", "submits"], "second", 0.8,
        ["shared", "a", "z", "submit"], False,
    )
    assert classifier._reduce_hits(list(reversed(hits)), pbn_review=False) == classifier._reduce_hits(hits, pbn_review=False)
    assert classifier._reduce_hits(hits, pbn_review=True)[-1] is True


@pytest.mark.parametrize(
    ("primary", "secondary", "expected"),
    [
        ("pbn", ["crowd", "articles"], "article"),
        ("pbn", ["crowd"], "qa"),
        ("web3", ["crowd", "articles"], "crowd"),
        ("regional_directory", ["crowd", "articles"], "article"),
        ("regional_directory", ["crowd"], "original"),
    ],
)
def test_secondary_qualifiers_do_not_change_primary(
    primary: str, secondary: list[str], expected: str,
) -> None:
    hits = [rules.Hit(primary, "original", ("primary",), 0.9, "primary")]
    hits.extend(rules.Hit(name, "qa", (name,), 0.99, name) for name in secondary)
    reduced = classifier._reduce_hits(hits, pbn_review=False)
    assert (reduced[0], reduced[2], reduced[3]) == (primary, expected, 0.9)


def test_unknown_hit_error_precedence_is_not_a_silent_fallback() -> None:
    unknown = rules.Hit("invalid", None, ("unknown",), 1.0, "unknown")
    assert classifier._reduce_hits([unknown], pbn_review=True) == (
        "other", ["other"], None, 0.0, [], False,
    )
    with pytest.raises(ValueError):
        classifier._reduce_hits(
            [unknown, rules.Hit("crowd", None, ("known",), 0.8, "known")],
            pbn_review=False,
        )


def test_profile_discussion_patterns_are_scanned_once(monkeypatch: pytest.MonkeyPatch) -> None:
    original = rules._match_specs
    scans = []

    def observed(haystack: str, compiled: tuple) -> list[str]:
        if compiled is rules.CROWD_URL_RE:
            scans.append(haystack)
        return original(haystack, compiled)

    monkeypatch.setattr(rules, "_match_specs", observed)
    features = classifier.extract_features({"url_from": "https://reddit.com/profile/p"}, "reddit.com")
    rules.apply_host_and_url_rules(features, "b501")
    assert len(scans) == 1
