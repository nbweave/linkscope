# -*- coding: utf-8 -*-
"""Negation frames and semantic-control scans for narrative validation."""

from __future__ import annotations

import re
import unicodedata

from linkscope.narrative._validate_patterns import (
    _AFFIRMATIVE_PREDICATE_RE,
    _BARE_AND_RE,
    _BUT_NOT_ABOUT_RE,
    _CHAIN_JOIN_RE,
    _COORDINATED_NEGATION_RE,
    _DISCLAIMER_PREFIX_RE,
    _DOUBLE_NEGATION_RE,
    _FOLLOWING_CONTAINER_DISCLAIMER_RE,
    _FOLLOWING_PASSIVE_DISCLAIMER_RE,
    _GENITIVE_DATA_PREFIX_RE,
    _LATIN_LOOKALIKES,
    _LEADERSHIP_RE,
    _LEFT_EMBEDDING_RE,
    _LEFT_INVERSION_RE,
    _LEFT_OPENER_RE,
    _LIST_MARKER_RE,
    _MARKET_DEMAND_RE,
    _NEGATION_TOKEN_RE,
    _SEMANTIC_CHECKS,
    _SEMANTIC_DIRECT_NEGATION_RE,
    _STRICT_DISCLAIMER_PREFIX_RE,
    _STRICT_FOLLOWING_CONTAINER_RE,
    _STRICT_FOLLOWING_PASSIVE_RE,
    _STRICT_SENTENCE_END_RE,
    _SUFFIX_BLOCK_RE,
    _TARIFF_GAP_CLOSURE_RE,
    _WITHOUT_CLAIMS_RE,
    _fail,
    _inspection_lines,
    _inspection_text,
)
from linkscope.narrative.constants import CAVEAT_POSITION_HINT


def _is_negated(
    text: str,
    match_start: int,
    match_end: int | None = None,
    *,
    is_market_demand: bool = False,
) -> bool:
    prefix = text[:match_start]
    last_clause = re.split(
        r"[,.!?;\n]\s*(?:но|а|однако|хотя|зато)\b|[.!?;\n]",
        prefix,
        flags=re.IGNORECASE,
    )[-1]
    if not _DOUBLE_NEGATION_RE.search(last_clause):
        if (
            _SEMANTIC_DIRECT_NEGATION_RE.search(last_clause)
            or _DISCLAIMER_PREFIX_RE.search(last_clause)
        ):
            return True

    if is_market_demand and match_end is not None and match_end <= len(text):
        return _following_disclaimer(last_clause, text[match_end:])
    return False


def _following_disclaimer_strict(clause: str, suffix: str) -> bool:
    """ "Органический спрос не измерялся в этом отчете.": the disclaimer is the whole rest."""
    if _GENITIVE_DATA_PREFIX_RE.search(clause):
        return bool(_STRICT_FOLLOWING_CONTAINER_RE.match(suffix))
    if _AFFIRMATIVE_PREDICATE_RE.search(clause):
        return False
    return bool(_STRICT_FOLLOWING_PASSIVE_RE.match(suffix))


def _following_disclaimer(last_clause: str, suffix: str) -> bool:
    """A closed market-demand disclaimer after the trigger: "... не измерялся"."""
    clause_suffix = re.split(
        r"[,.!?;:\n]|\b(?:но|а|однако|хотя|зато)\b",
        suffix,
        flags=re.IGNORECASE,
    )[0]
    if _DOUBLE_NEGATION_RE.search(clause_suffix):
        return False
    if _GENITIVE_DATA_PREFIX_RE.search(last_clause):
        return bool(_FOLLOWING_CONTAINER_DISCLAIMER_RE.search(clause_suffix))
    if _AFFIRMATIVE_PREDICATE_RE.search(last_clause):
        return False
    return bool(_FOLLOWING_PASSIVE_DISCLAIMER_RE.search(clause_suffix))


_STRICT_TAILS: dict[str, frozenset[str]] = {
    "leadership": frozenset({"или на рынке", "и на рынке", "или в нише"}),
    "demand": frozenset({"в нише", "в тематике", "на рынке", "в сегменте", "в отрасли",
                         "в этой нише", "в этой тематике",
                         # nouns after the adjective "среднерыночных"
                         "показателях", "показателей", "значениях", "значений", "ценах", "цен",
                         "уровне", "уровня", "спросе", "спроса"}),
    "gap": frozenset({"до средних", "до средних значений", "до средних показателей",
                      "до средних показателей ниши", "с выборкой", "с ней", "с конкурентами",
                      "со средними конкурентами", "со средними"}),
}


def _trigger_chains(pattern: re.Pattern[str], text: str) -> list[tuple[int, int, bool]]:
    """Matches joined only by "и" or "или" form one span: "о лидерах ниши и лидерах рынка"."""
    chains: list[tuple[int, int, bool]] = []
    for match in pattern.finditer(text):
        if chains and _CHAIN_JOIN_RE.match(text[chains[-1][1]:match.start()]):
            chains[-1] = (chains[-1][0], match.end(), True)
        else:
            chains.append((match.start(), match.end(), False))
    return chains


def _segment_end(text: str, position: int) -> int:
    """Where the sentence after position stops. A line break alone does not end it."""
    mark = _STRICT_SENTENCE_END_RE.search(text, position)
    return mark.start() if mark else len(text)


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """The sentence around a trigger, across line breaks in both directions."""
    left = 0
    for mark in _STRICT_SENTENCE_END_RE.finditer(text):
        if mark.start() >= start:
            break
        left = mark.end()
    return left, _segment_end(text, end)


def _last_clause(prefix: str) -> str:
    return re.split(
        r"[,.!?;\n]\s*(?:но|а|однако|хотя|зато)\b|[.!?;\n]", prefix, flags=re.IGNORECASE
    )[-1]


def _coordinated_negation(rest: str) -> bool:
    return (
        bool(_COORDINATED_NEGATION_RE.match(rest))
        and not _BARE_AND_RE.search(rest)
        and not _SUFFIX_BLOCK_RE.search(rest)
    )


def _suffix_allowed(suffix: str, tails: frozenset[str]) -> bool:
    """The right edge: nothing, a closed tail, or "и не ..." after either."""
    rest = suffix.strip().rstrip(")").strip()
    lowered = rest.lower()
    if not rest or lowered in tails or _coordinated_negation(rest):
        return True
    return any(
        lowered.startswith(tail)
        and lowered[len(tail):len(tail) + 1].isspace()
        and _coordinated_negation(rest[len(tail):].strip())
        for tail in tails
    )


_Anchor = tuple[int, int, frozenset[str]]


def _continues_earlier_caveat(text: str, left: int, start: int, anchors: list[_Anchor]) -> bool:
    """ "не X [tail] и не Y": Y's own frame follows an earlier checked trigger X by "и не"."""
    earlier = [(end, tails) for begin, end, tails in anchors if left <= begin and end <= start]
    if not earlier:
        return False
    anchor_end, anchor_tails = earlier[-1]
    between = text[anchor_end:start]
    lead = between.strip().lower()
    for tail in anchor_tails:
        if lead.startswith(tail) and lead[len(tail):len(tail) + 1].isspace():
            between = between.strip()[len(tail):]
            break
    return (
        _coordinated_negation(between.strip())
        and len(_NEGATION_TOKEN_RE.findall(between)) == 1
        and bool(_SEMANTIC_DIRECT_NEGATION_RE.search(between) or _STRICT_DISCLAIMER_PREFIX_RE.search(between))
    )


def _mixed_script(sentence: str) -> bool:
    """A word mixing Cyrillic with another script can hide a denied word: "якoбы"."""
    for word in re.findall(r"[^\W\d_]+", sentence):
        cyrillic = {"CYRILLIC" in unicodedata.name(char, "") for char in word}
        if len(cyrillic) > 1:
            return True
    return False


def _left_edge_refuses(prefix: str) -> bool:
    folded = _LIST_MARKER_RE.sub("", prefix.translate(_LATIN_LOOKALIKES), count=1)
    return bool(
        _LEFT_INVERSION_RE.search(folded)
        or _LEFT_EMBEDDING_RE.search(_LEFT_OPENER_RE.sub("", folded, count=1))
        or len(_NEGATION_TOKEN_RE.findall(folded)) > 1
    )


def _ends_block(text: str, right: int) -> bool:
    """The caveat is the block's final sentence: only whitespace follows it.

    Fact placeholders are already blanked out of the authored text, so their
    code-owned sentences may follow. A question does not qualify.
    """
    return not text.startswith("?", right) and not text[right + 1:].strip()


def _is_negated_strict(
    text: str, start: int, end: int, *, tails: frozenset[str], is_market_demand: bool,
    chained: bool = False, anchors: list[_Anchor] | None = None,
) -> bool:
    """The closed exemption for the leadership, demand and gap-closure checks."""
    left, right = _sentence_bounds(text, start, end)
    prefix, suffix = text[left:start], text[end:right]
    # A permitted caveat ends its block, so no later sentence can take it back;
    # this is a format rule, not a reading of what the text means.
    if not _ends_block(text, right) or _mixed_script(text[left:right]):
        return False
    if not chained and _continues_earlier_caveat(text, left, start, anchors or []):
        # Only the inverting words and embedded clauses: "и не" adds the one
        # negation the anchor path already counted.
        folded = _LIST_MARKER_RE.sub("", prefix.translate(_LATIN_LOOKALIKES), count=1)
        if _LEFT_INVERSION_RE.search(folded) or _LEFT_EMBEDDING_RE.search(
            _LEFT_OPENER_RE.sub("", folded, count=1)
        ):
            return False
        return _suffix_allowed(suffix, tails)
    # Two negations in the prefix, or an inverting word, already refuse every
    # form _DOUBLE_NEGATION_RE names ("нельзя не", "невозможно не", "не может не").
    if _left_edge_refuses(prefix):
        return False
    clause = _last_clause(prefix)
    # A bare "не" before a chain ("не лидеры ниши и лидеры рынка") may scope over
    # the first item only, so a chain needs a disclaimer verb.
    if (
        (_SEMANTIC_DIRECT_NEGATION_RE.search(clause) and not chained)
        or _STRICT_DISCLAIMER_PREFIX_RE.search(clause)
        or _BUT_NOT_ABOUT_RE.search(clause)
        or _WITHOUT_CLAIMS_RE.search(clause)
    ):
        return _suffix_allowed(suffix, tails)
    # A following disclaimer must be the whole rest of the sentence.
    return is_market_demand and _following_disclaimer_strict(clause, suffix)


def _assert_semantic_controls(name: str, model_text: str) -> None:
    text = _inspection_text(model_text)
    lines = _inspection_lines(model_text)
    strict = {_LEADERSHIP_RE: "leadership", _MARKET_DEMAND_RE: "demand", _TARIFF_GAP_CLOSURE_RE: "gap"}
    chains = {pattern: _trigger_chains(pattern, lines) for pattern in strict}
    # Every strict trigger must pass on its own, so an earlier one is a safe anchor.
    anchors = sorted(((start, end, _STRICT_TAILS[strict[pattern]])
                      for pattern, spans in chains.items() for start, end, _ in spans),
                     key=lambda anchor: anchor[:2])
    for pattern, error_suffix in _SEMANTIC_CHECKS:
        is_market_demand = pattern is _MARKET_DEMAND_RE
        if pattern in strict:
            tails = _STRICT_TAILS[strict[pattern]]
            for start, end, chained in chains[pattern]:
                if not _is_negated_strict(lines, start, end, tails=tails, chained=chained,
                                          is_market_demand=is_market_demand, anchors=anchors):
                    _fail(f"block {name} {error_suffix}; {CAVEAT_POSITION_HINT}")
            continue
        for match in pattern.finditer(text):
            if not _is_negated(
                text,
                match.start(),
                match.end(),
                is_market_demand=is_market_demand,
            ):
                _fail(f"block {name} {error_suffix}")
