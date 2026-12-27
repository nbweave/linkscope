# -*- coding: utf-8 -*-
"""Implementer tests for contract 13.2: the producer parses in exactly the normalized form it hashes."""

from __future__ import annotations

from tests import donor_read_session_fakes as fakes
from tests.donor_read_session_fakes import html

BODY = html('<div class="comment"><a href="child">them</a></div>')


def _read(final_url: str) -> dict:
    return fakes.dom().read_whole_document(BODY, "https://s.example/post", [], subject="client.example",
                                           final_url=final_url, transport_encoding=None, left=lambda: 60.0)


def test_exact_key_aliased_bases_give_the_same_parse_and_hash() -> None:
    first, second = _read("https://client.example/a/%2e%2e"), _read("https://client.example/")
    assert first["context_sha256"] == second["context_sha256"]
    assert [n["link_key"] for n in first["nodes"]] == [n["link_key"] for n in second["nodes"]]
    assert [n["link_key"] for n in first["nodes"]] == ["https://client.example/child"]


def test_a_genuinely_different_base_still_resolves_differently() -> None:
    assert [n["link_key"] for n in _read("https://client.example/a/")["nodes"]] == ["https://client.example/a/child"]
