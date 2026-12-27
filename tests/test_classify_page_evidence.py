"""classify-page-evidence v1: the cases the seam review of c955bbb found unpinned (mini-PBN, the crowd subcategory
on a pbn or web3 donor). The independent falsifier is test_classify_page_evidence_falsifier.py."""

from __future__ import annotations

from typing import Any

import pytest

from linkscope.modules.classify import classify

SUBJECT = "client.example"


def _one(url: str, items: list[dict[str, Any]] | None = None, **row: Any) -> dict[str, Any]:
    donor = {"url_from": url, "is_spam": False, "is_content": None, **row}
    document = classify([donor], subject_domain=SUBJECT, run_id="t", produced_at="2026-10-01T00:00:00+00:00")
    key = (SUBJECT, document["donors"][0]["donor_domain"])
    if items is None:
        return document["donors"][0]
    with_page = classify([donor], subject_domain=SUBJECT, run_id="t", produced_at="2026-10-01T00:00:00+00:00",
                         page_evidence={key: items})
    return with_page["donors"][0]


def item(category: str, scope: str) -> dict[str, Any]:
    return {"category": category, "scope": scope, "evidence": ["location:editorial"]}


@pytest.mark.parametrize("scope", ["whole", "partial"])
def test_the_mini_pbn_rule_removes_page_articles_as_it_removes_url_ones(scope: str) -> None:
    url = "https://medium.com/@someone/a-post"
    before = _one(url)
    assert "mini_pbn" in (before.get("subcategory") or "") or before["primary_category"] == "submits", before
    after = _one(url, [item("articles", scope)])
    assert {k: v for k, v in after.items() if k != "evidence"} == {k: v for k, v in before.items() if k != "evidence"}
    assert after["evidence"] == [*before["evidence"], "page_evidence:suppressed:articles:mini_pbn_b501"]


def test_a_whole_crowd_item_on_a_mini_pbn_donor_still_counts() -> None:
    url = "https://medium.com/@someone/a-post"
    after = _one(url, [{"category": "crowd", "scope": "whole", "evidence": ["location:comment"]}])
    assert after["primary_category"] == "crowd"


def test_a_whole_crowd_item_gives_a_web3_donor_the_crowd_subcategory_as_any_crowd_hit_does() -> None:
    url = "https://someone.notion.site/a-page"  # web3_b501.txt
    before = _one(url)
    assert before["primary_category"] == "web3", before
    after = _one(url, [{"category": "crowd", "scope": "whole", "evidence": ["location:comment"]}])
    assert after["primary_category"] == "web3" and after["subcategory"] == "crowd"
    assert "crowd" in after["all_categories"]
