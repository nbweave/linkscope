"""Ordered raw projection contracts; no source/engine mocks or provider access."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from linkscope.collect import _projection


class _Journal:
    def __init__(self) -> None:
        self.notes: list[tuple[str, str]] = []

    def partial(self, subject: str, detail: str) -> None:
        self.notes.append((subject, detail))


def test_donor_fields_preserve_order_null_unknown_and_false() -> None:
    row = SimpleNamespace(
        url_from="https://donor.example/page", root_name_source="donor.example",
        is_content=False, link_type="unknown", is_dofollow=True,
        page_type_source="/Article", page_category_source=None,
        powered_by=["WordPress", "", None], is_spam=False, domain_rating_source=0,
    )
    journal = _Journal()
    result = _projection._donor(row, journal, "client.example", {"text", "form"})
    assert list(result.items()) == [
        ("url_from", "https://donor.example/page"),
        ("root_name_source", "donor.example"),
        ("is_content", False), ("link_type", None), ("is_dofollow", True),
        ("page_type_source", "/Article"), ("powered_by", ["WordPress"]),
        ("is_spam", False), ("domain_rating_source", 0),
    ]
    assert journal.notes == [("client.example", "donor link_type unknown")]


def test_missing_donor_identity_stops_before_optional_fields_are_read() -> None:
    journal = _Journal()
    assert _projection._donor(SimpleNamespace(url_from=""), journal, "client", ()) is None
    assert journal.notes == [("client", "donor without url_from or root_name_source")]


@pytest.mark.parametrize("missing", ["url_from", "root_name_source"])
def test_missing_identity_does_not_evaluate_lazy_extra(missing: str) -> None:
    class LazyDonor:
        url_from = "" if missing == "url_from" else "https://donor.example/page"
        root_name_source = "" if missing == "root_name_source" else "donor.example"

        @property
        def extra(self):
            raise AssertionError("optional source metadata read before mandatory identity")

    journal = _Journal()
    assert _projection._donor(LazyDonor(), journal, "client", ()) is None
    assert journal.notes == [("client", "donor without url_from or root_name_source")]


@pytest.mark.parametrize("flag", ["is_lost", "is_redirect_lost"])
@pytest.mark.parametrize("value", [True, False, 0])
def test_explicit_lost_rows_cannot_be_projected_as_live(flag: str, value: object) -> None:
    row = SimpleNamespace(
        url_from="https://donor.example/page", root_name_source="donor.example",
        is_content=False, link_type="text", is_dofollow=True,
        page_type_source=None, page_category_source=None, powered_by=None,
        is_spam=False, domain_rating_source=0, extra={flag: value},
    )
    journal = _Journal()
    result = _projection._donor(row, journal, "client", {"text"})
    if value is True:
        assert result is None
        assert journal.notes == [("client", "classification row violates history=live")]
    else:
        assert result["domain_rating_source"] == 0
        assert result["is_content"] is False
        assert result["is_spam"] is False
        assert "extra" not in result and flag not in result
        assert journal.notes == []


@pytest.mark.parametrize("sourced", [False, True])
def test_structure_dialects_have_distinct_metadata_and_string_rules(sourced: bool) -> None:
    rows = [" /trimmed ", {"url": " /untrimmed ", "path": 9, "depth": "2"}, {"url": ""}]
    injected = {"source": "sitemap", "available": False, "pages": rows} if sourced else rows
    profile = {"keep": "unchanged"}
    _projection._apply_site_structure(profile, injected, {"sitemap", "menu"})
    expected_page = {"url": " /untrimmed "}
    if sourced:
        expected_page.update(path="9", depth=2)
    assert list(profile) == ["keep", "site_structure"]
    assert list(profile["site_structure"].items()) == [
        ("available", not sourced), ("source", "sitemap"),
        ("pages", [{"url": "/trimmed"}, expected_page]),
    ]


@pytest.mark.parametrize("injected", [None, [], ["", {}], {"source": "untrusted", "pages": ["/x"]}])
def test_absent_or_untrusted_structure_does_not_publish(injected: object) -> None:
    profile = {}
    _projection._apply_site_structure(profile, injected, {"sitemap", "menu"})
    assert profile == {}


def test_explicit_unavailable_structure_is_not_absence() -> None:
    profile = {}
    _projection._apply_site_structure(profile, {"source": "menu", "pages": []}, {"menu"})
    assert profile == {"site_structure": {"available": False, "source": "menu"}}


def test_depth_conversion_failure_boundary_is_not_broadened() -> None:
    profile = {}
    _projection._apply_site_structure(
        profile, {"source": "menu", "pages": [{"url": "/x", "depth": "bad"}]}, {"menu"},
    )
    assert profile["site_structure"]["pages"] == [{"url": "/x"}]

    inf_profile = {}
    _projection._apply_site_structure(
        inf_profile, {"source": "menu", "pages": [{"url": "/x", "depth": float("inf")}]}, {"menu"},
    )
    assert inf_profile["site_structure"]["pages"] == [{"url": "/x"}]

    class _FailingDepth:
        def __int__(self) -> int:
            raise RuntimeError("depth provider failed")

    with pytest.raises(RuntimeError):
        _projection._apply_site_structure(
            {}, {"source": "menu", "pages": [{"url": "/x", "depth": _FailingDepth()}]}, {"menu"},
        )
