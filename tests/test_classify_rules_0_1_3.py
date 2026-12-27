"""Rules 0.1.3: context-aware precedence and market-bound regional catalogues.

Each rule is pinned by a positive case and an adversarial one. Sources: classifier spec
§3.1 crowd signals, §3.2 articles, §3.3 submits and profiles, §4.3 regional
geo binding, §5.2 edge cases ("профиль на форуме без сообщения -> Сабмиты",
"комментарий под статьёй -> Крауд", "листинг -> Сабмиты (Регион. при гео)").
"""

from __future__ import annotations

import pytest

from linkscope.modules.classify_rules import bind_regional_to_market, normalize_market
from tests.test_classify import _donor, _primary, _run


def _category(url: str, *, market: str | None = None, **fields: object) -> str:
    host = url.split("/")[2]
    root = ".".join(host.split(".")[-2:])
    row = _primary(_run([_donor(url_from=url, root_name_source=root, **fields)],
                        project_target_market=market), root)
    return str(row["primary_category"])


# §5.2: a profile page inside a forum section has no message.
@pytest.mark.parametrize("url", [
    "https://club.example/forum/memberlist.php?mode=viewprofile&u=5",
    "https://club.example/forums/member.php?u=7",
    "https://club.example/forum/index.php?action=profile;u=3",
    "https://club.example/forum/index.php?showuser=12",
    "https://club.example/forum/profile/jane",
    "https://club.example/home.php?mod=space&uid=1",
    "https://club.example/profiles/jane",
])
def test_a_forum_profile_without_a_message_is_a_submit(url: str) -> None:
    assert _category(url) == "submits"


@pytest.mark.parametrize("url", [
    "https://club.example/forum/viewtopic.php?t=1&mode=viewprofile",  # a message and a profile marker
    "https://club.example/forums/topic/1",
    "https://club.example/forum/showthread.php?tid=4",
    "https://club.example/forum/threads/some-topic.12/",
])
def test_a_forum_message_stays_crowd(url: str) -> None:
    assert _category(url) == "crowd"


def test_an_engine_alone_does_not_make_a_profile_a_discussion() -> None:
    url = "https://club.example/memberlist.php?mode=viewprofile&u=5"
    assert _category(url, powered_by=["phpBB"]) == "submits"
    assert _category("https://club.example/viewtopic.php?t=1", powered_by=["phpBB"]) == "crowd"


# §3.1 vs §3.2: article shapes are kept and yield only to message evidence.
@pytest.mark.parametrize("url", [
    "https://news.example/post/new-office-opened",
    "https://news.example/story/new-office-opened",
    "https://news.example/resources/guide-to-offices",
    "https://news.example/2024/05/new-office",
    "https://news.example/blog/new-office",
])
def test_article_shapes_are_kept(url: str) -> None:
    assert _category(url, is_content=True) == "articles"


@pytest.mark.parametrize("url", [
    "https://blog.example/2020/05/title.html?showComment=1590000000000",
    "https://club.example/threads/123/post/456",
    "https://blog.example/blog/title#comment-12",
])
def test_an_article_shape_inside_a_message_or_comment_is_crowd(url: str) -> None:
    assert _category(url, is_content=None) == "crowd"


def test_a_bare_uid_parameter_is_not_a_profile() -> None:
    # 0.1.2's wide uid= rule is not revived: only engine profile verbs count.
    assert _category("https://news.example/articles/x?uid=5", is_content=True) == "articles"


# §4.3: regional needs a justified geographic match with the project market.
def test_a_listing_in_the_market_cctld_is_regional() -> None:
    assert _category("https://spb-firms.example.ru/company/123", market="RU") == "regional_directory"


@pytest.mark.parametrize(("url", "market"), [
    ("https://spb-firms.example.ru/company/123", None),  # no market, no regional
    ("https://spb-firms.example.ru/company/123", "PL"),  # another market
    ("https://firms.example.com/company/123", "RU"),     # no ccTLD match from a gTLD
    ("https://www.tuugo.ru/company/123", "RU"),          # a global catalogue stays a submit
])
def test_a_listing_without_a_geographic_match_stays_a_submit(url: str, market: str | None) -> None:
    assert _category(url, market=market) == "submits"


def test_a_market_cctld_without_directory_evidence_is_not_regional() -> None:
    assert _category("https://news.example.ru/blog/new-office", market="RU", is_content=True) == "articles"


def test_a_social_profile_in_the_market_cctld_is_not_regional() -> None:
    assert _category("https://vk.ru/profile/jane", market="RU") != "regional_directory"


@pytest.mark.parametrize(("given", "expected"), [
    ("RU", "RU"), ("ru", "RU"), (" gb ", "GB"), ("UK", "GB"), ("", None), (None, None),
    ("RUS", None), ("west", None),
])
def test_market_codes_are_normalized_or_refused(given: str | None, expected: str | None) -> None:
    assert normalize_market(given) == expected


def test_binding_keeps_other_hits_untouched() -> None:
    assert bind_regional_to_market([], "example.ru", "RU") == []


def test_a_message_keeps_articles_out_of_all_categories() -> None:
    # Crowd already wins by priority; the yield keeps the article label off the donor.
    row = _primary(_run([_donor(url_from="https://club.example/threads/123/post/456",
                                root_name_source="club.example", is_content=None)]), "club.example")
    assert row["primary_category"] == "crowd" and "articles" not in row["all_categories"]


def test_the_plural_forum_section_alone_is_crowd() -> None:
    assert _category("https://club.example/forums/some-thread-title") == "crowd"


def test_a_phpbb_viewprofile_mode_alone_is_a_profile() -> None:
    assert _category("https://club.example/forum/index.php?mode=viewprofile&u=5") == "submits"


# Review of 80614e5: a ccTLD never outranks an article, a discussion, a profile
# or a named platform; only an otherwise-directory donor becomes regional.
@pytest.mark.parametrize(("url", "fields", "expected"), [
    ("https://news.example.ru/business/2024/05/new-office", {"is_content": True}, "articles"),
    ("https://club.example.ru/forum/memberlist.php?mode=viewprofile&u=5", {}, "submits"),
    ("https://club.example.ru/forum/viewtopic.php?t=1", {}, "crowd"),
    ("https://club.example.ru/profile/jane", {}, "submits"),
])
def test_a_market_cctld_never_outranks_a_stronger_category(url: str, fields: dict, expected: str) -> None:
    assert _category(url, market="RU", **fields) == expected


def test_a_forum_donor_with_a_thread_and_a_profile_stays_crowd() -> None:
    donors = [_donor(url_from="https://club.example.ru/forum/viewtopic.php?t=1", root_name_source="example.ru"),
              _donor(url_from="https://club.example.ru/forum/memberlist.php?mode=viewprofile&u=5",
                     root_name_source="example.ru")]
    row = _primary(_run(donors, project_target_market="RU"), "example.ru")
    assert row["primary_category"] == "crowd"


def test_site_level_crowd_signals_do_not_make_a_profile_a_discussion() -> None:
    assert _category("https://www.quora.com/profile/Jane") == "submits"
    assert _category("https://club.example/members/jane.5/",
                     page_category_source="/Online_Communities/Forums") == "submits"
    # A Q&A question page is still crowd.
    assert _category("https://www.quora.com/How-to-choose-a-pass") == "crowd"


@pytest.mark.parametrize("host", ["2gis.com", "infobel.com"])
def test_a_catalogue_without_one_market_is_never_regional(host: str) -> None:
    assert _category(f"https://{host}/company/1", market="RU") == "submits"
    assert _category(f"https://{host}/company/1", market="PL") == "submits"


def test_the_pipeline_reads_the_market_the_collection_recorded() -> None:
    from linkscope.pipeline.steps import _raw_target_market

    assert _raw_target_market({"settings": {"geography": {"country_code": "RU"}}}) == "RU"
    assert _raw_target_market({"settings": {"geography": {}}}) is None
    assert _raw_target_market({}) is None


@pytest.mark.parametrize("url", [
    "https://firms.example.ru/company/5/profile/",   # a profile, even under a company path
    "https://links.example.ru/bookmark/5",           # a social bookmark is no catalogue listing
])
def test_only_catalogue_listing_evidence_binds_to_the_market(url: str) -> None:
    assert _category(url, market="RU") == "submits"


@pytest.mark.parametrize(("page_type", "expected"), [
    ("/Profile", "submits"),
    ("/Organization", "submits"),
    ("/Directory", "regional_directory"),
    ("/Listing/Company", "regional_directory"),
])
def test_only_a_directory_or_listing_page_type_binds_to_the_market(page_type: str, expected: str) -> None:
    assert _category("https://club.example.ru/jane", market="RU", page_type_source=page_type) == expected


@pytest.mark.parametrize(("url", "market", "expected"), [
    ("https://firms.example.co.uk/company/1", "GB", "regional_directory"),  # GB binds the uk ccTLD
    ("https://firms.example.gb/company/1", "GB", "submits"),               # .gb is not a bound ccTLD
    ("https://firms.example.su/company/1", "RU", "regional_directory"),    # engineer choice: su and рф count for RU
    ("https://firms.example.io/company/1", "RU", "submits"),               # an unrelated ccTLD never binds
])
def test_only_the_listed_ccTLDs_of_a_market_bind(url: str, market: str, expected: str) -> None:
    assert _category(url, market=market) == expected


def test_a_regional_promotion_carries_its_evidence_and_confidence() -> None:
    row = _primary(_run([_donor(url_from="https://spb.example.ru/company/123", root_name_source="example.ru")],
                        project_target_market="RU"), "example.ru")
    assert row["primary_category"] == "regional_directory"
    assert {"cctld:ru", "market:RU"} <= set(row["evidence"]) and row["confidence"] <= 0.8
