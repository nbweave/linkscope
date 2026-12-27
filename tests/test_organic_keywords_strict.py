"""Organic keywords: an empty result must stay distinguishable from a bad body.

raw.schema.json keeps client.organic_keywords optional and lets module 6 fall
back to the site structure. The shared inner_list helper maps a missing key,
an error body or a non-list value to [], which would record such a response
as a client with no visibility. The keywords call therefore reads its body
strictly; generic inner_list callers are unchanged.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.base import SourceResponseError, inner_list
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, block_sockets
from tests.test_collect import AHREFS_DAY, CLIENT, RIVALS3, _form, _run

KEYWORDS_PATH = "/v3/site-explorer/organic-keywords"
ROW = {
    "keyword": "логистический запрос",
    "best_position": 7,
    "best_position_url": "https://client.example/permit/",
    "volume": 1300,
    "sum_traffic": 40,
    "is_branded": False,
}


def _source(body: Any) -> tuple[AhrefsSource, FakeTransport]:
    transport = FakeTransport.for_case("healthy")
    transport.override("GET", KEYWORDS_PATH, body=body)
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
    )
    return source, transport


def _keywords(body: Any):
    source, _ = _source(body)
    with block_sockets():
        return source.organic_keywords(CLIENT, country="ru", on=date(2026, 8, 17), limit=25)


def test_an_explicit_empty_array_is_an_empty_result() -> None:
    assert _keywords({"keywords": []}) == ()


def test_well_formed_rows_parse_as_before() -> None:
    (row,) = _keywords({"keywords": [ROW]})
    assert row.keyword == "логистический запрос"
    assert (row.best_position, row.volume, row.sum_traffic) == (7, 1300, 40)
    assert row.is_branded is False


def test_integral_floats_and_unselected_extra_fields_are_accepted() -> None:
    body = {"keywords": [{**ROW, "best_position": 7.0, "keyword_country": "RU"}]}
    (row,) = _keywords(body)
    assert row.best_position == 7


NULL_ROW = {
    "keyword": None,
    "best_position": None,
    "best_position_url": None,
    "volume": None,
    "sum_traffic": None,
    "is_branded": None,
}


def test_vendor_nulls_are_kept_as_returned() -> None:
    (row,) = _keywords({"keywords": [NULL_ROW]})
    assert (row.keyword, row.best_position, row.best_position_url) == (None, None, None)
    assert (row.volume, row.sum_traffic, row.is_branded) == (None, None, None)


@pytest.mark.parametrize("field", [name for name in NULL_ROW if name != "keyword"])
def test_each_optional_field_may_be_null_or_absent(field: str) -> None:
    nulled = {**ROW, field: None}
    absent = {name: value for name, value in ROW.items() if name != field}
    assert len(_keywords({"keywords": [nulled, absent]})) == 2


BAD_ENVELOPES = {
    "missing key": {},
    "null list": {"keywords": None},
    "object instead of list": {"keywords": {}},
    "list body": [],
    "error field": {"keywords": [], "error": "invalid target"},
}

BAD_ROWS = {
    "row not an object": ["пропуск"],
    "keyword key absent": [{"best_position": 3}],
    "keyword not a string": [{**ROW, "keyword": 5}],
    "position zero": [{**ROW, "best_position": 0}],
    "position as text": [{**ROW, "best_position": "3"}],
    "position as bool": [{**ROW, "best_position": True}],
    "position fractional": [{**ROW, "best_position": 3.5}],
    "negative volume": [{**ROW, "volume": -1}],
    "traffic as text": [{**ROW, "sum_traffic": "40"}],
    "url not a string": [{**ROW, "best_position_url": 7}],
    "branded not a bool": [{**ROW, "is_branded": "yes"}],
    "one bad row among good ones": [ROW, {**ROW, "volume": "many"}],
}


@pytest.mark.parametrize("body", BAD_ENVELOPES.values(), ids=BAD_ENVELOPES.keys())
def test_a_malformed_envelope_is_not_an_empty_result(body: Any) -> None:
    with pytest.raises(SourceResponseError):
        _keywords(body)


@pytest.mark.parametrize("rows", BAD_ROWS.values(), ids=BAD_ROWS.keys())
def test_a_malformed_row_is_not_dropped_silently(rows: list[Any]) -> None:
    with pytest.raises(SourceResponseError):
        _keywords({"keywords": rows})


def test_the_generic_helper_stays_permissive_for_its_other_callers() -> None:
    assert inner_list({}, "keywords") == []
    assert inner_list({"keywords": None}, "keywords") == []
    assert inner_list([], "keywords") == []


def _collect(body: Any, tmp_path: Path, *, sample_limit: int = 5):
    source, _ = _source(body)
    out = tmp_path / "raw.json"
    # The fixture holds five donors per subject. Asking for five keeps the
    # classification sample complete, so its own partial-data note (raw
    # diagnostics keep the first detail per code) does not mask this one.
    settings = {**_form(), "backlink_sample_limit": sample_limit}
    result = _run(
        domain=CLIENT, competitors=list(RIVALS3), source=source, out_path=out,
        settings=settings,
    )
    return result, out


def _partial(document: dict[str, Any]) -> dict[str, Any] | None:
    for item in document.get("diagnostics") or []:
        if item.get("code") == "API_PARTIAL_DATA":
            return item
    return None


def test_collection_saves_an_explicit_empty_array_without_a_note(tmp_path: Path) -> None:
    result, out = _collect({"keywords": []}, tmp_path)
    assert result.status is not ResultStatus.FAILED
    assert out.exists()
    assert result.document["client"]["organic_keywords"] == []
    assert _partial(result.document) is None


INCOMPLETE_ROWS = [
    ROW,
    {**ROW, "keyword": None},  # skipped by module 6
    {**ROW, "best_position_url": None},  # skipped by module 6
    {**ROW, "keyword": ""},  # skipped by module 6
    {**ROW, "best_position": None},  # kept by module 6 without a position
    {**ROW, "volume": None},  # kept, volume unknown
]


def test_collection_discloses_null_fields_and_the_rows_module_6_skips(tmp_path: Path) -> None:
    result, _ = _collect({"keywords": INCOMPLETE_ROWS}, tmp_path)
    assert len(result.document["client"]["organic_keywords"]) == 6
    note = _partial(result.document)
    assert note is not None
    assert note["subjects"] == [CLIENT]
    assert note["detail"] == (
        "organic_keywords: 0 of 6 rows omit a selected field, 4 carry a vendor null; "
        "3 lack a keyword or ranking URL and cannot select a page"
    )


def test_a_null_field_alone_is_disclosed_too(tmp_path: Path) -> None:
    result, _ = _collect({"keywords": [ROW, {**ROW, "volume": None}]}, tmp_path)
    note = _partial(result.document)
    assert note is not None
    assert note["detail"] == (
        "organic_keywords: 0 of 2 rows omit a selected field, 1 carry a vendor null; "
        "0 lack a keyword or ranking URL and cannot select a page"
    )


def test_a_keyword_only_row_is_not_complete_data(tmp_path: Path) -> None:
    result, _ = _collect({"keywords": [ROW, {"keyword": "только ключ"}]}, tmp_path)
    saved = result.document["client"]["organic_keywords"]
    assert saved[1] == {"keyword": "только ключ"}
    note = _partial(result.document)
    assert note is not None and note["subjects"] == [CLIENT]
    assert note["detail"] == (
        "organic_keywords: 1 of 2 rows omit a selected field, 0 carry a vendor null; "
        "1 lack a keyword or ranking URL and cannot select a page"
    )


def test_an_omitted_optional_field_alone_is_disclosed(tmp_path: Path) -> None:
    omitted = {name: value for name, value in ROW.items() if name != "sum_traffic"}
    result, _ = _collect({"keywords": [ROW, omitted]}, tmp_path)
    note = _partial(result.document)
    assert note is not None
    assert note["detail"] == (
        "organic_keywords: 1 of 2 rows omit a selected field, 0 carry a vendor null; "
        "0 lack a keyword or ranking URL and cannot select a page"
    )


def test_raw_keeps_an_explicit_vendor_null_apart_from_an_omitted_field(tmp_path: Path) -> None:
    nulled = {**ROW, "volume": None}
    omitted = {name: value for name, value in ROW.items() if name != "volume"}
    result, _ = _collect({"keywords": [nulled, omitted]}, tmp_path)
    first, second = result.document["client"]["organic_keywords"]
    assert "volume" in first and first["volume"] is None
    assert "volume" not in second
    assert first["best_position"] == second["best_position"] == 7


def test_the_request_still_selects_the_same_columns() -> None:
    from linkscope.sources import ahrefs
    from linkscope.sources.base import ORGANIC_KEYWORD_FIELDS

    assert ahrefs.SELECT_KEYWORDS == (
        "keyword,best_position,best_position_url,volume,sum_traffic,is_branded"
    )
    assert tuple(ahrefs.SELECT_KEYWORDS.split(",")) == ORGANIC_KEYWORD_FIELDS


def test_rows_module_6_skips_match_the_note(tmp_path: Path) -> None:
    from linkscope.plan.inputs import _extract_keywords

    result, _ = _collect({"keywords": INCOMPLETE_ROWS}, tmp_path)
    assert len(_extract_keywords(result.document)) == 6 - 3


def test_an_earlier_partial_note_keeps_the_client_flagged(tmp_path: Path) -> None:
    # Default sample limit 100 against five fixture donors writes the sample
    # note first; its detail wins, the client stays in the entry's subjects.
    result, _ = _collect({"keywords": INCOMPLETE_ROWS}, tmp_path, sample_limit=100)
    note = _partial(result.document)
    assert note is not None
    assert CLIENT in note["subjects"]
    assert result.document["client"]["organic_keywords"][1]["keyword"] is None


@pytest.mark.parametrize("body", [{}, {"keywords": [{"volume": 10}]}], ids=["no key", "bad row"])
def test_collection_stops_instead_of_saving_a_malformed_body_as_empty(
    body: Any, tmp_path: Path
) -> None:
    result, out = _collect(body, tmp_path)
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not out.exists()
    assert "organic_keywords" in (result.error or "")
