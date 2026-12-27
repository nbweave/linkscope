# -*- coding: utf-8 -*-
"""Validate a narrative response against the evidence packet. Fail closed.

A {fact_id} placeholder renders a complete code-owned subject/unit clause.
Model-authored sentences are inspected with finite lexical, Unicode and scope
checks. These checks close known counterexamples; they do NOT prove arbitrary
prose true or make contradictions/causation impossible. Human proofreading is
mandatory before client delivery.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

from jsonschema import Draft202012Validator

from linkscope.modules.texts import (
    TextRenderError,
    assert_no_guarantee,
    assert_numbers_from_identifiers,
)
from linkscope.narrative._copy_scope import (
    _allowed_hosts as _allowed_hosts,
    _assert_copy_ownership,
    _assert_model_quantities,
    _assert_no_readiness as _assert_no_readiness,
    _check_hosts as _check_hosts,
    _check_scope,
)
from linkscope.narrative._disclaimer_scan import (
    _assert_semantic_controls as _assert_semantic_controls,
)
from linkscope.narrative._validate_patterns import (
    _APPROVAL_RE as _APPROVAL_RE,
    _BARE_HOST_RE as _BARE_HOST_RE,
    _BRACE_RE,
    _PLACEHOLDER_RE,
    _SEMANTIC_CHECKS as _SEMANTIC_CHECKS,
    _SENTENCE_END_RE,
    _fail,
    _inspection_text,
    _model_authored,
    _placeholders,
)
from linkscope.narrative.constants import (
    NARRATIVE_MAX_BLOCK_CHARS,
    NARRATIVE_MAX_RESPONSE_BYTES,
    REQUIRED_BLOCKS,
    code_owned_reserve,
)
from linkscope.narrative.errors import StaleNarrativeError
from linkscope.narrative.evidence import FACT_BY_ID, FROZEN_FACTS, facts_by_id
from linkscope.narrative.io import EVIDENCE_SCHEMA_PATH, RESPONSE_SCHEMA_PATH, load_json


def _load_response_schema() -> dict[str, Any]:
    return load_json(RESPONSE_SCHEMA_PATH)


def _payload_bytes(response: Mapping[str, Any]) -> bytes:
    return json.dumps(dict(response), ensure_ascii=False).encode("utf-8")


def _schema_validate(response: Mapping[str, Any]) -> None:
    schema = _load_response_schema()
    errors = sorted(
        Draft202012Validator(schema).iter_errors(response),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.absolute_path) or "$"
        _fail(f"schema error at {location}: {first.message}")


def _match_identity(
    response: Mapping[str, Any],
    packet: Mapping[str, Any],
    identity: Mapping[str, Any],
) -> None:
    run_id = identity.get("run_id")
    evidence_sha = identity.get("evidence_sha256")
    if response.get("run_id") != run_id or packet.get("run_id") != run_id:
        raise StaleNarrativeError("run_id does not match identity/packet")
    if response.get("evidence_sha256") != evidence_sha:
        raise StaleNarrativeError("evidence_sha256 does not match identity")


def _validate_packet_contract(packet: Mapping[str, Any]) -> None:
    """Persisted or hand-built evidence cannot widen the current fact contract."""
    errors = list(Draft202012Validator(load_json(EVIDENCE_SCHEMA_PATH)).iter_errors(packet))
    if errors:
        _fail(f"evidence schema error: {errors[0].message}")
    items = packet["facts"]
    ids = [item["id"] for item in items]
    if len(set(ids)) != len(ids) or set(ids) != set(FACT_BY_ID):
        _fail("evidence fact contract requires the closed canonical fact set")
    for spec in FROZEN_FACTS:
        fact = next(item for item in items if item["id"] == spec.id)
        for key in ("owning_stage", "subject", "unit", "provenance", "blocks"):
            expected = list(spec.blocks) if key == "blocks" else getattr(spec, key)
            if fact[key] != expected:
                _fail(f"evidence fact {spec.id} has noncanonical {key}")


def _assert_placeholder_spacing(name: str, text: str, match: re.Match[str]) -> None:
    before = text[: match.start()]
    after = text[match.end() :]
    if before and not before[-1].isspace():
        _fail(f"placeholder in block {name} must be separated by whitespace")
    if after and not after[0].isspace() and after[0] not in ".!?":
        _fail(f"placeholder in block {name} must be separated by whitespace")


def _assert_standalone_placeholders(name: str, text: str) -> None:
    """Keep labels inside clauses and require readable sentence separation."""
    for match in _PLACEHOLDER_RE.finditer(text):
        _assert_placeholder_spacing(name, text, match)
        before = _PLACEHOLDER_RE.sub(".", text[: match.start()])
        after = text[match.end() :]
        if before.strip() and not _SENTENCE_END_RE.search(before):
            _fail(
                f"placeholder {{{match.group(1)}}} in block {name} must start its own "
                "sentence"
            )
        tail = after.lstrip()
        if not tail:
            continue
        head = tail[0]
        if head in ".!?" or head == "{":
            continue
        if head.isalpha() and head.isupper():
            continue
        _fail(
            f"placeholder {{{match.group(1)}}} in block {name} must end its own "
            "sentence"
        )


def _substitute(text: str, clauses: Mapping[str, str]) -> str:
    def _replace(match: re.Match[str]) -> str:
        fact_id = match.group(1)
        if fact_id not in clauses:
            _fail(f"unresolved placeholder {{{fact_id}}}")
        return str(clauses[fact_id])

    rendered = _PLACEHOLDER_RE.sub(_replace, text)
    leftover = _BRACE_RE.findall(rendered)
    if leftover:
        _fail(f"unresolved placeholder {leftover[0]}")
    return rendered


def _require_fact_in_block(
    fact_id: str,
    name: str,
    facts: Mapping[str, Mapping[str, Any]],
) -> None:
    fact = facts.get(fact_id)
    if fact is None:
        _fail(f"unknown fact id {fact_id!r}")
    spec = FACT_BY_ID.get(fact_id)
    if spec is None or name not in spec.blocks or name not in (fact.get("blocks") or []):
        _fail(f"fact {fact_id!r} is not allowed in block {name}")


def _listed_fact_ids(
    name: str,
    block: Mapping[str, Any],
    facts: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    listed = block.get("fact_ids")
    if not isinstance(listed, list):
        _fail(f"block {name} must have text and fact_ids")
    listed_ids = [str(item) for item in listed]
    for fact_id in listed_ids:
        _require_fact_in_block(fact_id, name, facts)
    return listed_ids


def _used_fact_ids(
    name: str,
    text: str,
    listed_ids: list[str],
    facts: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    used_names = _placeholders(text)
    for fact_id in used_names:
        if fact_id not in listed_ids:
            _fail(f"placeholder {{{fact_id}}} is not listed on block {name}")
        _require_fact_in_block(fact_id, name, facts)
    return used_names


def _block_clauses(
    listed_ids: list[str],
    facts: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    clauses: dict[str, str] = {}
    for fact_id in listed_ids:
        fact = facts.get(fact_id)
        if fact is None:
            continue
        clause = fact.get("clause")
        if not isinstance(clause, str) or not clause.strip():
            _fail(f"fact {fact_id!r} has no code-owned clause in the packet")
        clauses[fact_id] = clause
    return clauses


def _render_block(
    name: str,
    text: str,
    listed_ids: list[str],
    facts: Mapping[str, Mapping[str, Any]],
) -> tuple[str, dict[str, str]]:
    _assert_model_quantities(name, _model_authored(text))
    _assert_standalone_placeholders(name, text)
    clauses = _block_clauses(listed_ids, facts)
    rendered = _substitute(text, clauses)
    # Check BEFORE finalize adds boilerplate: whitespace, invisible characters
    # and punctuation alone must not become a successful editorial block.
    if not any(char.isalnum() for char in _inspection_text(rendered)):
        _fail(f"block {name} has no meaningful rendered content")
    budget = NARRATIVE_MAX_BLOCK_CHARS - code_owned_reserve(name)
    if len(rendered) > budget:
        _fail(f"block {name} exceeds {budget} characters before code-owned clauses")
    try:
        assert_numbers_from_identifiers(rendered, clauses)
        assert_no_guarantee(rendered)
    except TextRenderError as exc:
        _fail(str(exc))
    return rendered, clauses


def _validate_block(
    name: str,
    block: Mapping[str, Any],
    facts: Mapping[str, Mapping[str, Any]],
    packet: Mapping[str, Any],
) -> tuple[str, list[str]]:
    text = block.get("text")
    if not isinstance(text, str):
        _fail(f"block {name} must have text and fact_ids")
    listed_ids = _listed_fact_ids(name, block, facts)
    used_names = _used_fact_ids(name, text, listed_ids, facts)
    rendered, _clauses = _render_block(name, text, listed_ids, facts)
    _check_scope(name, _model_authored(text), packet)
    _assert_copy_ownership(name, text)
    return rendered, used_names


def validate_narrative_response(
    response: Mapping[str, Any],
    packet: Mapping[str, Any],
    *,
    identity: Mapping[str, Any],
) -> dict[str, Any]:
    """Return substituted blocks. Never accepts invalid output because time is low."""
    if not isinstance(response, Mapping):
        _fail("response must be an object")
    if len(_payload_bytes(response)) > NARRATIVE_MAX_RESPONSE_BYTES:
        _fail("oversized response")
    _schema_validate(response)
    _match_identity(response, packet, identity)
    _validate_packet_contract(packet)
    facts = facts_by_id(packet)
    blocks_in = response.get("blocks")
    if not isinstance(blocks_in, Mapping):
        _fail("blocks must be an object")
    substituted: dict[str, str] = {}
    used: list[str] = []
    seen_used: set[str] = set()
    for name in REQUIRED_BLOCKS:
        block = blocks_in.get(name)
        if not isinstance(block, Mapping):
            _fail(f"missing block {name}")
        rendered, names = _validate_block(name, block, facts, packet)
        substituted[name] = rendered
        for fact_id in names:
            if fact_id not in seen_used:
                seen_used.add(fact_id)
                used.append(fact_id)
    return {
        "blocks": substituted,
        "fact_ids_used": used,
        "run_id": identity.get("run_id"),
        "evidence_sha256": identity.get("evidence_sha256"),
        "prompt_sha256": identity.get("prompt_sha256"),
        "schema_sha256": identity.get("schema_sha256"),
    }
