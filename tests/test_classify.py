# -*- coding: utf-8 -*-
"""Rule-layer classifier. TZ 6, classifier spec, classified.schema.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from linkscope.modules.classify import (
    COVERAGE_FLOOR,
    DEFAULT_TAXONOMY,
    METHOD,
    METRIC_MACRO_F1,
    METRIC_PBN_PRECISION,
    MINI_PBN_PARKED_AS,
    MINI_PBN_SUBCATEGORY,
    OTHER_SHARE_THRESHOLD,
    PBN_AUTO_THRESHOLD,
    PBN_PRECISION_MIN_CANDIDATES,
    PBN_REVIEW_LOW,
    PBN_WEIGHTS,
    RULES_VERSION,
    classify,
    classify_donors,
    classify_raw,
    compute_pbn_score,
    coverage,
    detect_placement,
    other_share,
    pbn_candidate_count,
    resolve_donor_domain,
    rule_count,
)
from linkscope.modules.classify_rules import (
    TAXONOMY_EXTENDED,
    agency_platform_lookup,
    extension_rule_ids,
    f_high_dr_zero_traffic,
)
from linkscope.pipeline.status import DiagnosticCode

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads(
    (ROOT / "design" / "schemas" / "classified.schema.json").read_text(encoding="utf-8")
)
# classified.schema.json is not yet open for TZ 6.4/15.2; accept NOT_MEASURED
# and the metric field locally without weakening the shared VALIDATOR.
_DIAG_PROPS = SCHEMA["$defs"]["diagnostic"]["properties"]
_DIAG_PROPS["code"]["enum"] = list(
    dict.fromkeys([*_DIAG_PROPS["code"]["enum"], DiagnosticCode.NOT_MEASURED.value])
)
_DIAG_PROPS["metric"] = {"type": "string"}
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())


def _donor(**overrides: object) -> dict:
    row: dict = {
        "url_from": "https://unknown-donor.example/page",
        "root_name_source": "unknown-donor.example",
        "is_content": False,
        "link_type": "text",
        "is_dofollow": True,
        "is_spam": False,
        "is_lost": False,
        "domain_rating_source": 20,
    }
    row.update(overrides)
    return row


def _run(donors: list[dict], *, taxonomy: str = DEFAULT_TAXONOMY, **kwargs: object) -> dict:
    return classify(
        donors,
        subject_domain="client.example",
        taxonomy=taxonomy,
        run_id="test-run",
        produced_at="2026-08-17T12:00:00Z",
        **kwargs,
    )


def _primary(document: dict, donor_domain: str) -> dict:
    for row in document["donors"]:
        if row["donor_domain"] == donor_domain:
            return row
    raise AssertionError(donor_domain)


def _pbn_review_donor(index: int) -> dict:
    return _donor(
        url_from=f"https://grey{index}.example/blog/x",
        root_name_source=f"grey{index}.example",
        is_content=True,
        page_type_source="/Article/X",
        domain_rating_source=55,
        traffic_domain=0,
        shared_ip_cclass_cluster=1,
    )


def _not_measured_by_metric(document: dict) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for item in document["diagnostics"]:
        if item["code"] == DiagnosticCode.NOT_MEASURED.value:
            metric = item.get("metric")
            assert metric not in found
            found[str(metric)] = item
    return found


def test_default_taxonomy_is_extended() -> None:
    assert DEFAULT_TAXONOMY == TAXONOMY_EXTENDED == "b501"


def test_unknown_taxonomy_raises() -> None:
    with pytest.raises(ValueError, match="taxonomy"):
        _run([_donor()], taxonomy="agency-doc")


def test_rule_count_and_extensions() -> None:
    assert rule_count() == 27
# The taxonomies are asymmetric: tza owns blockchain and the Web2 override;
# b501 owns WEB 3.0 and mini-PBN.
    assert rule_count("b501") == 22
    assert rule_count("tza") == 24
    assert "agency_platform_db" in extension_rule_ids()
    assert "project_geo_filter" in extension_rule_ids()


def test_notion_web3_only_under_b501() -> None:
    donors = [
        _donor(
            url_from="https://www.notion.so/public-page",
            root_name_source="notion.so",
        )
    ]
    b501 = _primary(_run(donors, taxonomy="b501"), "notion.so")
    tza = _primary(_run(donors, taxonomy="tza"), "notion.so")
    assert b501["primary_category"] == "web3"
    assert tza["primary_category"] == "submits"
    assert tza["subcategory"] == "web2_property"


def test_slideshare_web3_only_under_b501() -> None:
    donors = [
        _donor(
            url_from="https://www.slideshare.net/slideshow/x/1",
            root_name_source="slideshare.net",
        )
    ]
    assert _primary(_run(donors, taxonomy="b501"), "slideshare.net")["primary_category"] == "web3"
    assert _primary(_run(donors, taxonomy="tza"), "slideshare.net")["primary_category"] == "submits"


def test_b501_mini_pbn_host_beats_article_url() -> None:
    donors = [
        _donor(
            url_from="https://medium.com/blog/our-article",
            root_name_source="medium.com",
            is_content=True,
            page_type_source="/Article/How_to",
        )
    ]
    row = _primary(_run(donors, taxonomy="b501"), "medium.com")
    assert row["primary_category"] == "submits"
    assert row["subcategory"] == "mini_pbn"
    assert "articles" not in row["all_categories"]


def test_medium_splits_on_taxonomy() -> None:
    donors = [
        _donor(
            url_from="https://johndoe.medium.com/post-title",
            root_name_source="medium.com",
            is_content=True,
        )
    ]
    tza = _primary(_run(donors, taxonomy="tza"), "johndoe.medium.com")
    b501 = _primary(_run(donors, taxonomy="b501"), "johndoe.medium.com")
    assert tza["primary_category"] == "articles"
    assert tza["subcategory"] == "web2_property"
    assert b501["primary_category"] == MINI_PBN_PARKED_AS == "submits"
    assert b501["subcategory"] == MINI_PBN_SUBCATEGORY
    assert "b501_mini_pbn" in b501["evidence"]


def test_mini_pbn_is_not_a_seventh_category() -> None:
    donors = [
        _donor(url_from="https://medium.com/@x/y", root_name_source="medium.com")
    ]
    row = _primary(_run(donors, taxonomy="b501"), "medium.com")
    assert row["primary_category"] != "mini_pbn"
    assert "mini_pbn" not in row["all_categories"]
    assert row["primary_category"] in {
        "crowd",
        "articles",
        "submits",
        "pbn",
        "web3",
        "regional_directory",
        "other",
    }


def test_mirror_is_web3_only_under_tza() -> None:
    donors = [
        _donor(
            url_from="https://mirror.xyz/vitalik.eth/post",
            root_name_source="mirror.xyz",
        )
    ]
    tza = _primary(_run(donors, taxonomy="tza"), "mirror.xyz")
    b501 = _primary(_run(donors, taxonomy="b501"), "mirror.xyz")
    assert tza["primary_category"] == "web3"
    assert b501["primary_category"] == "other"


def test_forum_viewtopic_is_crowd() -> None:
    donors = [
        _donor(
            url_from="https://forum.example.com/viewtopic.php?t=123",
            root_name_source="example.com",
            name_source="forum.example.com",
            is_content=False,
            powered_by=["phpBB"],
            page_type_source="/Forum/Thread",
        )
    ]
    row = _primary(_run(donors), "example.com")
    assert row["primary_category"] == "crowd"
    assert "viewtopic.php" in row["evidence"]
    assert any("phpBB" in token for token in row["evidence"])


def test_linkedin_is_submits_social() -> None:
    donors = [
        _donor(
            url_from="https://www.linkedin.com/company/acme",
            root_name_source="linkedin.com",
        )
    ]
    row = _primary(_run(donors), "linkedin.com")
    assert row["primary_category"] == "submits"
    assert row["subcategory"] == "social"


def test_reddit_is_crowd_not_social() -> None:
    donors = [
        _donor(
            url_from="https://www.reddit.com/r/seo/comments/abc/title/",
            root_name_source="reddit.com",
        )
    ]
    row = _primary(_run(donors), "reddit.com")
    assert row["primary_category"] == "crowd"
    assert row["subcategory"] == "qa"


def test_yell_is_regional_for_its_market_hotfrog_is_submit() -> None:
    yell = [_donor(url_from="https://www.yell.com/biz/1", root_name_source="yell.com")]
    hotfrog = [_donor(url_from="https://www.hotfrog.com/company/x", root_name_source="hotfrog.com")]
    assert _primary(_run(yell, project_target_market="GB"), "yell.com")["primary_category"] == (
        "regional_directory")
    assert _primary(_run(hotfrog, project_target_market="GB"), "hotfrog.com")["primary_category"] == (
        "submits")


@pytest.mark.parametrize("market", [None, "PL", "", "Great Britain"])
def test_a_named_regional_catalogue_of_another_or_no_market_is_a_submit(market: object) -> None:
    # classifier spec: regional only for the project's own market; §5.2 otherwise a submit.
    donors = [_donor(url_from="https://www.yell.com/biz/1", root_name_source="yell.com")]
    row = _primary(_run(donors, project_target_market=market), "yell.com")
    assert row["primary_category"] == "submits"
    assert any("market:" in token for token in row["evidence"])


def test_pinterest_splits_on_taxonomy() -> None:
    donors = [
        _donor(url_from="https://www.pinterest.com/pin/1", root_name_source="pinterest.com")
    ]
    tza = _primary(_run(donors, taxonomy="tza"), "pinterest.com")
    b501 = _primary(_run(donors, taxonomy="b501"), "pinterest.com")
    assert tza["primary_category"] == "submits"
    assert b501["primary_category"] == "web3"
    assert b501["needs_human_review"] is True
    assert "web3_b501_proposed" in b501["evidence"]


def test_priority_pbn_beats_articles() -> None:
    donors = [
        _donor(
            url_from="https://pbn-blog.example/blog/post",
            root_name_source="pbn-blog.example",
            is_content=True,
            page_type_source="/Article/How_to",
            domain_rating_source=62,
            traffic_domain=0,
            positions=0,
            shared_ip_cclass_cluster=1,
            whois_registrant_cluster=1,
        )
    ]
    row = _primary(_run(donors), "pbn-blog.example")
    assert row["primary_category"] == "pbn"
    assert "articles" in row["all_categories"]
    assert row["subcategory"] == "article"
    assert row["pbn_score"] >= PBN_AUTO_THRESHOLD


def test_priority_regional_beats_crowd_and_submits() -> None:
    donors = [
        _donor(
            url_from="https://panoramafirm.pl/forum/viewtopic.php?t=1",
            root_name_source="panoramafirm.pl",
            is_content=False,
        )
    ]
    row = _primary(_run(donors, project_target_market="PL"), "panoramafirm.pl")
    assert row["primary_category"] == "regional_directory"
    assert "crowd" in row["all_categories"]


def test_priority_web3_beats_crowd_under_tza() -> None:
    donors = [
        _donor(
            url_from="https://mirror.xyz/u/comment-thread/1",
            root_name_source="mirror.xyz",
            page_type_source="/Comments",
        )
    ]
    row = _primary(_run(donors, taxonomy="tza"), "mirror.xyz")
    assert row["primary_category"] == "web3"
    assert row["subcategory"] == "crowd"


def test_homepage_is_placement_not_category() -> None:
    donors = [
        _donor(
            url_from="https://yell.com/",
            root_name_source="yell.com",
            is_root_source=True,
        )
    ]
    row = _primary(_run(donors, project_target_market="uk"), "yell.com")
    assert row["placement"] == "homepage"
    assert row["primary_category"] == "regional_directory"
    assert "homepage" not in row["all_categories"]


def test_inner_index_and_home_paths() -> None:
    assert detect_placement("https://a.example/index.php") == "homepage"
    assert detect_placement("https://a.example/home") == "homepage"
    assert detect_placement("https://a.example/blog/x") == "inner"
    assert detect_placement("https://a.example/", is_root_source=True) == "homepage"


def test_sitewide_from_many_pages() -> None:
    donors = [
        _donor(url_from=f"https://blog.example/p/{i}", root_name_source="blog.example", is_content=True)
        for i in range(3)
    ]
    row = _primary(_run(donors), "blog.example")
    assert row["is_sitewide"] is True


def test_is_spam_copied_not_rederived() -> None:
    clean = _donor(
        url_from="https://low.example/",
        root_name_source="low.example",
        domain_rating_source=2,
        is_spam=False,
    )
    spam = _donor(
        url_from="https://marked.example/out",
        root_name_source="marked.example",
        domain_rating_source=80,
        traffic_domain=5000,
        is_spam=True,
    )
    document = _run([clean, spam])
    assert _primary(document, "low.example")["is_spam"] is False
    assert _primary(document, "marked.example")["is_spam"] is True
    assert _primary(document, "marked.example")["primary_category"] != "pbn"


def test_lost_links_are_dropped() -> None:
    donors = [
        _donor(
            url_from="https://forum.example/viewtopic.php?t=1",
            root_name_source="forum.example",
            is_lost=True,
        ),
        _donor(
            url_from="https://alive.example/blog/a",
            root_name_source="alive.example",
            is_content=True,
            page_type_source="/Article/X",
        ),
    ]
    document = _run(donors)
    domains = {row["donor_domain"] for row in document["donors"]}
    assert domains == {"alive.example"}


def test_one_row_per_donor() -> None:
    donors = [
        _donor(
            url_from="https://mix.example/forum/viewtopic.php?t=1",
            root_name_source="mix.example",
            is_content=False,
        ),
        _donor(
            url_from="https://mix.example/blog/post",
            root_name_source="mix.example",
            is_content=True,
            page_type_source="/Article/X",
        ),
    ]
    document = _run(donors)
    assert len(document["donors"]) == 1
    row = document["donors"][0]
    assert row["primary_category"] == "crowd"
    assert "articles" in row["all_categories"]


def test_unrecognised_is_other() -> None:
    document = _run([_donor()])
    row = document["donors"][0]
    assert row["primary_category"] == "other"
    assert row["all_categories"] == ["other"]
    assert row["confidence"] == 0
    assert row["method"] == METHOD == "rule"
    assert row["rules_version"] == RULES_VERSION
    assert row["model_version"] is None


def test_other_share_threshold_emits_code() -> None:
    donors = [_donor(url_from=f"https://u{i}.example/x", root_name_source=f"u{i}.example") for i in range(4)]
    donors.append(
        _donor(url_from="https://www.linkedin.com/in/a", root_name_source="linkedin.com")
    )
    document = _run(donors)
    assert other_share(document["donors"]) == 0.8
    assert coverage(document["donors"]) == pytest.approx(0.2)
    codes = {item["code"] for item in document["diagnostics"]}
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in codes
    assert DiagnosticCode.LOW_CLASSIFICATION_COVERAGE.value in codes
    assert other_share(document["donors"]) > OTHER_SHARE_THRESHOLD
    assert coverage(document["donors"]) < COVERAGE_FLOOR


def test_other_share_at_twenty_percent_is_silent() -> None:
    donors = [
        _donor(url_from="https://www.linkedin.com/in/a", root_name_source="linkedin.com"),
        _donor(url_from="https://www.facebook.com/a", root_name_source="facebook.com"),
        _donor(url_from="https://www.instagram.com/a", root_name_source="instagram.com"),
        _donor(url_from="https://www.tiktok.com/@a", root_name_source="tiktok.com"),
        _donor(url_from="https://u.example/x", root_name_source="u.example"),
    ]
    document = _run(donors)
    assert other_share(document["donors"]) == pytest.approx(0.2)
    codes = {item["code"] for item in document["diagnostics"]}
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value not in codes


def test_pbn_weights_sum_to_one() -> None:
    assert sum(PBN_WEIGHTS.values()) == pytest.approx(1.0)


def test_pbn_high_dr_without_traffic_field_is_zero() -> None:
    score, parts = compute_pbn_score({"domain_rating_source": 70})
    assert score == 0.0
    assert parts["high_DR_zero_traffic"] == 0.0
    assert f_high_dr_zero_traffic(70, None, 0) == 0.0


def test_pbn_only_dr_zero_traffic_stays_below_review() -> None:
    score, parts = compute_pbn_score(
        {"domain_rating_source": 60, "traffic_domain": 0, "positions": 0}
    )
    assert parts["high_DR_zero_traffic"] == 1.0
    assert score == pytest.approx(0.30)
    assert score < PBN_REVIEW_LOW
    row = _primary(
        _run(
            [
                _donor(
                    url_from="https://dead.example/",
                    root_name_source="dead.example",
                    domain_rating_source=60,
                    traffic_domain=0,
                )
            ]
        ),
        "dead.example",
    )
    assert row["primary_category"] != "pbn"
    assert row["pbn_score"] == pytest.approx(0.30)


def test_pbn_review_band_does_not_auto_assign() -> None:
    donors = [
        _donor(
            url_from="https://grey.example/blog/x",
            root_name_source="grey.example",
            is_content=True,
            page_type_source="/Article/X",
            domain_rating_source=55,
            traffic_domain=0,
            shared_ip_cclass_cluster=1,
        )
    ]
    row = _primary(_run(donors), "grey.example")
    assert PBN_REVIEW_LOW <= row["pbn_score"] < PBN_AUTO_THRESHOLD
    assert row["primary_category"] == "articles"
    assert "pbn" not in row["all_categories"]
    assert row["needs_human_review"] is True


def test_pbn_auto_threshold() -> None:
    donors = [
        _donor(
            url_from="https://net.example/",
            root_name_source="net.example",
            domain_rating_source=66,
            traffic_domain=0,
            shared_ip_cclass_cluster=1,
            whois_registrant_cluster=1,
        )
    ]
    row = _primary(_run(donors), "net.example")
    assert row["pbn_score"] >= PBN_AUTO_THRESHOLD
    assert row["primary_category"] == "pbn"
    assert row["needs_human_review"] is False


def test_ip_cluster_across_donors() -> None:
    donors = [
        _donor(
            url_from="https://a.example/",
            root_name_source="a.example",
            domain_rating_source=55,
            traffic_domain=0,
            ip_source="10.1.1.8",
            ip_source_scope="dedicated",
        ),
        _donor(
            url_from="https://b.example/",
            root_name_source="b.example",
            domain_rating_source=55,
            traffic_domain=0,
            ip_source="10.1.1.8",
            ip_source_scope="dedicated",
        ),
    ]
    document = _run(donors)
    for domain in ("a.example", "b.example"):
        row = _primary(document, domain)
        assert row["pbn_score"] == pytest.approx(0.50)
        assert row["needs_human_review"] is True
        assert row["primary_category"] != "pbn"


def test_agency_platform_lookup_is_empty() -> None:
    assert agency_platform_lookup("panoramafirm.pl") is None
    assert agency_platform_lookup("anything.test") is None


def test_empty_profile_is_valid_document() -> None:
    document = classify_raw(
        {
            "schema_version": "1.0.0",
            "run_id": "empty",
            "produced_at": "2026-08-17T12:00:00Z",
            "client": {"domain": "client.example", "donors": []},
            "competitors": [
                {"domain": "c1.example", "donors": []},
                {"domain": "c2.example", "donors": []},
                {"domain": "c3.example", "donors": []},
            ],
        }
    )
    VALIDATOR.validate(document)
    assert document["donors"] == []
    measured = _not_measured_by_metric(document)
    assert METRIC_MACRO_F1 in measured
    assert METRIC_PBN_PRECISION in measured
    assert coverage([]) == 1.0
    assert other_share([]) == 0.0


def test_raw_client_and_competitors() -> None:
    raw = {
        "run_id": "r1",
        "client": {
            "domain": "client.example",
            "donors": [
                _donor(url_from="https://www.linkedin.com/in/x", root_name_source="linkedin.com")
            ],
        },
        "competitors": [
            {
                "domain": "comp.example",
                "donors": [
                    _donor(
                        url_from="https://forum.example/viewtopic.php?t=1",
                        root_name_source="forum.example",
                    )
                ],
            }
        ],
    }
    document = classify_raw(raw, produced_at="2026-08-17T12:00:00Z")
    assert {row["subject_domain"] for row in document["donors"]} == {
        "client.example",
        "comp.example",
    }
    assert document["run_id"] == "r1"


def test_missing_is_spam_is_partial_and_false() -> None:
    donors = [_donor()]
    del donors[0]["is_spam"]
    document = _run(donors)
    assert document["donors"][0]["is_spam"] is False
    codes = {item["code"] for item in document["diagnostics"]}
    assert DiagnosticCode.API_PARTIAL_DATA.value in codes


def test_free_platform_subdomain_is_donor() -> None:
    row = {
        "url_from": "https://shop.github.io/about",
        "root_name_source": "github.io",
    }
    assert resolve_donor_domain(row) == "shop.github.io"


def test_sites_google_does_not_collapse_to_google() -> None:
    donors = [
        _donor(
            url_from="https://sites.google.com/view/acme",
            root_name_source="google.com",
        )
    ]
    document = _run(donors, taxonomy="b501")
    assert document["donors"][0]["donor_domain"] == "sites.google.com"
    assert document["donors"][0]["primary_category"] == "web3"


def test_profile_without_thread_is_submit() -> None:
    donors = [
        _donor(
            url_from="https://forum.example.com/member.php?u=9",
            root_name_source="example.com",
            is_content=False,
        )
    ]
    row = _primary(_run(donors), "example.com")
    assert row["primary_category"] == "submits"
    assert row["subcategory"] == "profile_link"


def test_comment_fragment_is_crowd() -> None:
    donors = [
        _donor(
            url_from="https://news.example/2024/03/story#comment-44",
            root_name_source="news.example",
            is_content=False,
        )
    ]
    row = _primary(_run(donors), "news.example")
    assert row["primary_category"] == "crowd"
    assert row["subcategory"] == "blog_comment"


def test_article_page_type() -> None:
    donors = [
        _donor(
            url_from="https://media.example/2024/03/kak-vybrat/",
            root_name_source="media.example",
            is_content=True,
            page_type_source="/Article/How_to",
        )
    ]
    row = _primary(_run(donors), "media.example")
    assert row["primary_category"] == "articles"


def test_ugc_forum_thread_page_type_is_crowd() -> None:
    """Ahrefs nests forum pages under a parent; the page-type rule must still see them."""
    donors = [
        _donor(
            url_from="http://board.example/bbs/ibbs.php",
            root_name_source="board.example",
            is_content=False,
            page_type_source="/User_Generated_Content/Forum_Thread",
            page_category_source="/Online_Communities",
        )
    ]
    row = _primary(_run(donors), "board.example")
    assert row["primary_category"] == "crowd"
    assert row["subcategory"] == "forum"
    assert any("Forum_Thread" in str(item) for item in row["evidence"])


@pytest.mark.parametrize(
    "page_type",
    [
        "/User_Generated_Content/Testimonials",
        # The leading word must equal a crowd word, not merely start with one.
        "/User_Generated_Content/Forums_Directory",
        "/User_Generated_Content",
        # Crowd words count only under the user content parent.
        "/Core_Page/Forum_Thread",
    ],
)
def test_other_user_content_page_types_are_not_crowd(page_type: str) -> None:
    donors = [
        _donor(
            url_from="https://reviews.example/p",
            root_name_source="reviews.example",
            page_type_source=page_type,
        )
    ]
    row = _primary(_run(donors), "reviews.example")
    assert row["primary_category"] == "other"


def test_ugc_qa_page_type_is_crowd_qa() -> None:
    donors = [
        _donor(
            url_from="https://ask.example/p/1",
            root_name_source="ask.example",
            page_type_source="/User_Generated_Content/Q&A_Page",
        )
    ]
    row = _primary(_run(donors), "ask.example")
    assert row["primary_category"] == "crowd"
    assert row["subcategory"] == "qa"


def test_flat_forum_page_type_with_letter_q_stays_forum() -> None:
    """The subcategory follows the matched page word, not any letter q in the value."""
    donors = [
        _donor(
            url_from="https://talk.example/p",
            root_name_source="talk.example",
            page_type_source="/Forum/Quick_Replies",
        )
    ]
    row = _primary(_run(donors), "talk.example")
    assert row["primary_category"] == "crowd"
    assert row["subcategory"] == "forum"


def test_output_matches_schema() -> None:
    donors = [
        _donor(url_from="https://www.linkedin.com/in/a", root_name_source="linkedin.com"),
        _donor(
            url_from="https://forum.example/viewtopic.php?t=1",
            root_name_source="forum.example",
            is_content=False,
            powered_by=["Discourse"],
        ),
        _donor(
            url_from="https://mirror.xyz/x",
            root_name_source="mirror.xyz",
        ),
        _donor(
            url_from="https://plain.example/about",
            root_name_source="plain.example",
            is_spam=None,
        ),
    ]
    for taxonomy in ("b501", "tza"):
        document = _run(donors, taxonomy=taxonomy)
        VALIDATOR.validate(document)
        for row in document["donors"]:
            assert row["method"] == "rule"
            assert row["model_version"] is None
            assert row["rules_version"] == RULES_VERSION
            assert row["primary_category"] in row["all_categories"]
            assert 0 <= row["confidence"] <= 1
            assert 0 <= row["pbn_score"] <= 1


def test_classify_donors_helper() -> None:
    rows = classify_donors(
        [_donor(url_from="https://www.facebook.com/x", root_name_source="facebook.com")],
        subject_domain="s.example",
    )
    assert len(rows) == 1
    assert rows[0]["subject_domain"] == "s.example"
    assert rows[0]["primary_category"] == "submits"


def test_spam_is_not_a_category() -> None:
    donors = [
        _donor(
            url_from="https://spam.example/out",
            root_name_source="spam.example",
            is_spam=True,
        )
    ]
    row = _primary(_run(donors), "spam.example")
    assert "spam" not in row["all_categories"]
    assert row["is_spam"] is True


def test_not_measured_macro_f1_when_labelled_gold_absent() -> None:
    document = _run([_donor()])
    measured = _not_measured_by_metric(document)
    assert METRIC_MACRO_F1 in measured
    detail = measured[METRIC_MACRO_F1]["detail"]
    assert "размеченн" in detail
    assert "баз" in detail
    assert "value" not in measured[METRIC_MACRO_F1]


def test_not_measured_pbn_precision_when_fewer_than_30_candidates() -> None:
    donors = [_pbn_review_donor(i) for i in range(PBN_PRECISION_MIN_CANDIDATES - 1)]
    document = _run(donors)
    assert pbn_candidate_count(document["donors"]) == PBN_PRECISION_MIN_CANDIDATES - 1
    measured = _not_measured_by_metric(document)
    assert METRIC_PBN_PRECISION in measured
    assert METRIC_MACRO_F1 in measured
    detail = measured[METRIC_PBN_PRECISION]["detail"]
    assert "29" in detail
    assert "30" in detail
    assert "value" not in measured[METRIC_PBN_PRECISION]


def test_not_measured_pbn_precision_not_raised_at_30_candidates() -> None:
    donors = [_pbn_review_donor(i) for i in range(PBN_PRECISION_MIN_CANDIDATES)]
    document = _run(donors)
    assert len(document["donors"]) == PBN_PRECISION_MIN_CANDIDATES
    assert pbn_candidate_count(document["donors"]) == PBN_PRECISION_MIN_CANDIDATES
    for row in document["donors"]:
        assert row["pbn_score"] >= PBN_REVIEW_LOW or row["primary_category"] == "pbn"
    measured = _not_measured_by_metric(document)
    assert METRIC_PBN_PRECISION not in measured
    assert METRIC_MACRO_F1 in measured
    assert "pbn_precision" not in document
    assert "macro_f1" not in document


def test_not_measured_both_when_zero_donors() -> None:
    document = _run([])
    assert document["donors"] == []
    measured = _not_measured_by_metric(document)
    assert set(measured) == {METRIC_MACRO_F1, METRIC_PBN_PRECISION}
    assert "измерять не на чем" in measured[METRIC_MACRO_F1]["detail"]
    assert "измерять не на чем" in measured[METRIC_PBN_PRECISION]["detail"]
    VALIDATOR.validate(document)


def test_not_measured_does_not_invent_f1_or_precision() -> None:
    document = _run([_donor(), _pbn_review_donor(0)])
    invented = {"value", "score", "f1", "precision", "macro_f1", "pbn_precision"}
    for item in document["diagnostics"]:
        if item["code"] != DiagnosticCode.NOT_MEASURED.value:
            continue
        assert invented.isdisjoint(item)
        assert item["metric"] in {METRIC_MACRO_F1, METRIC_PBN_PRECISION}
        assert "0.7" not in item["detail"]
        assert "0.90" not in item["detail"]
        assert "0,7" not in item["detail"]
        assert "0,90" not in item["detail"]


def test_gold_present_skips_macro_f1_not_measured() -> None:
    gold = [{"donor_domain": "unknown-donor.example", "primary_category": "crowd"}]
    document = _run([_donor()], gold_labels=gold)
    measured = _not_measured_by_metric(document)
    assert METRIC_MACRO_F1 not in measured
    assert METRIC_PBN_PRECISION in measured
    assert "macro_f1" not in document
    assert "f1" not in document


def test_other_share_and_coverage_still_raised_with_not_measured() -> None:
    donors = [_donor(url_from=f"https://u{i}.example/x", root_name_source=f"u{i}.example") for i in range(4)]
    donors.append(
        _donor(url_from="https://www.linkedin.com/in/a", root_name_source="linkedin.com")
    )
    document = _run(donors)
    codes = {item["code"] for item in document["diagnostics"]}
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in codes
    assert DiagnosticCode.LOW_CLASSIFICATION_COVERAGE.value in codes
    assert DiagnosticCode.NOT_MEASURED.value in codes
    measured = _not_measured_by_metric(document)
    assert METRIC_MACRO_F1 in measured
    assert METRIC_PBN_PRECISION in measured
