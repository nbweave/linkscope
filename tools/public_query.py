# -*- coding: utf-8 -*-
"""Optional reader policy: an exact acquisition url_from may carry a public query string (Codex seq 303).

Policy "public-query-v2". content_evidence.target_safety refuses every query, because a query can carry a token
and can select another resource; nothing is ever stripped to make a URL usable. A delivered-sample row's url_from
is the vendor's own indexed address of a public page, and a few carry a plain query (13 of 700 in the 2026-09-04
sample: a page number, an article id). This policy admits such a URL for a read-only GET, exactly as it is, when
BOTH layers agree:

1. **Review.** The exact URL (its exact_key) is listed in a reviewed query list: one JSON document per run, every
   entry naming the URL, who reviewed it and why it is a public page read with no credential and no side effect.
   No format can see an ordinary-looking secret ("password=hunter2", "api_key=k29fj3") or a side effect
   ("action=unsubscribe"), and no list of words is kept for them: a person reads these few URLs instead. The
   list's sha256 is bound into the run's plan, so it is reviewed once with the plan, never per request.
2. **Format.** Even a reviewed URL is refused when:
   - target_safety refuses it for any other reason (the same URL with its query removed is checked);
   - it has a fragment, an empty query ("?" alone) or a ";" in the query (a separator some servers split on);
   - the query is longer than MAX_QUERY_CHARS or has more than MAX_PARAMETERS parameters;
   - any name or value, as written, with "+" read as a space or kept, or percent-decoded once or twice, holds a
     token-shaped run (credential_like): a JSON Web Token, 24 or more hexadecimal digits, a base64-style run of 20
     or more characters mixing upper case, lower case and digits, or 24 or more letters and digits with no
     separator, at least 4 of each, with high character entropy;
   - any name or value holds an "@".

Scope. Only the URL handed to Fetcher.fetch_page (the row's url_from) is judged here. A redirect target keeps
target_safety, so a query arriving by redirect is refused, reviewed or not.

redacted(url) is for anything written out: it masks the userinfo, the whole fragment and every query name or value
the format layer refuses, with the fixed text "REDACTED" (no hash, so nothing can be recovered by trying values).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

from tools.content_evidence import _C0_OR_SPACE, exact_key, target_safety

POLICY = "public-query-v2"
MAX_QUERY_CHARS = 512
MAX_PARAMETERS = 16
MASK = "REDACTED"
_TOKEN = re.compile(r"[A-Za-z0-9_~+/=-]{20,}")
_RUN = re.compile(r"[A-Za-z0-9]{24,}")
_HEX = re.compile(r"[0-9A-Fa-f]{24,}")
_JWT = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")


class ReviewError(ValueError):
    """The reviewed query list is malformed; nothing is admitted from it."""


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _forms(text: str) -> set[str]:
    once = unquote(text)
    return {text, text.replace("+", " "), once, unquote_plus(text), unquote(once)}


def _token_run(form: str) -> bool:
    if _JWT.search(form) or _HEX.search(form):
        return True
    for run in _TOKEN.findall(form):
        if re.search(r"[A-Z]", run) and re.search(r"[a-z]", run) and re.search(r"[0-9]", run):
            return True
    for run in _RUN.findall(form):
        if (len(re.findall(r"[0-9]", run)) >= 4 and len(re.findall(r"[A-Za-z]", run)) >= 4
                and _entropy(run) >= 3.5):
            return True
    return False


def credential_like(text: str) -> bool:
    """Any form of text holds a run shaped like a secret (see the module docstring); a slug, a path, a domain name
    or a page number does not."""
    return any(_token_run(form) for form in _forms(text))


def _format_refusal(name: str, value: str) -> str | None:
    if credential_like(name) or credential_like(value):
        return "a credential-like query value"
    if any("@" in form for form in _forms(name) | _forms(value)):
        return "an address-like query value"
    return None


def _pairs(query: str) -> list[tuple[str, str]]:
    return [(piece.partition("=")[0], piece.partition("=")[2]) for piece in query.split("&")]


def format_rule(url: str) -> str | None:
    """The format layer alone: None when url's query passes it, or why not (target_safety's reasons included)."""
    reason = target_safety(url)
    text = url.strip(_C0_OR_SPACE)
    if reason != "a query or fragment" or "?" not in text.split("#", 1)[0]:
        return reason  # anything but a query is judged exactly as target_safety judges it
    parts = urlsplit(text)
    if parts.fragment or "#" in text:
        return "a fragment"
    if not parts.query:
        return "an empty query"
    if ";" in parts.query or "%3b" in parts.query.lower():
        return "a ';' in the query"
    other = target_safety(urlunsplit(parts._replace(query="", fragment="")))
    if other is not None:
        return other
    if len(parts.query) > MAX_QUERY_CHARS:
        return "a query longer than the policy admits"
    pairs = _pairs(parts.query)
    if len(pairs) > MAX_PARAMETERS:
        return "more query parameters than the policy admits"
    for name, value in pairs:
        refused = _format_refusal(name, value)
        if refused is not None:
            return refused
    return None


@dataclass(frozen=True)
class Review:
    url: str
    reviewer: str
    reason: str
    date: str


def load_reviews(path: Path) -> tuple[dict[str, Review], bytes]:
    """The reviewed query list ({"policy": POLICY, "entries": [{url, reviewer, reason, date}]}) keyed by exact_key,
    and its bytes (for the plan's sha256). A malformed list, a duplicate or an entry the format layer refuses is an
    error: nothing is admitted from a list that is not wholly sound. So one entry the format layer refuses (even a
    false refusal, such as a long mixed-case path value) stops the whole list until it is taken out."""
    data = path.read_bytes()
    try:
        document = json.loads(data)
    except ValueError as error:
        raise ReviewError("the reviewed query list is not JSON") from error
    if not isinstance(document, Mapping) or document.get("policy") != POLICY or not isinstance(
            document.get("entries"), list):
        raise ReviewError(f"the reviewed query list must be {{'policy': '{POLICY}', 'entries': [...]}}")
    reviews: dict[str, Review] = {}
    for entry in document["entries"]:
        if not isinstance(entry, Mapping) or set(entry) != {"url", "reviewer", "reason", "date"} or not all(
                isinstance(v, str) and v.strip() for v in entry.values()):
            raise ReviewError("every entry needs exactly a non-empty url, reviewer, reason and date")
        key = exact_key(entry["url"])
        refused = format_rule(entry["url"])
        if key is None or refused is not None or "?" not in entry["url"]:
            raise ReviewError(f"a listed URL is not a query URL the format layer admits: {refused or 'no query'}")
        if key in reviews:
            raise ReviewError("a URL is listed twice")
        reviews[key] = Review(**entry)
    return reviews, data


def reviewed_rule(reviews: Mapping[str, Review]) -> Callable[[str], str | None]:
    """The page rule for Fetcher.page_url_rule: target_safety for a URL without a query; for one with a query, the
    format layer AND the review."""
    def rule(url: str) -> str | None:
        refused = format_rule(url)
        if refused is not None or "?" not in url.split("#", 1)[0]:
            return refused
        if exact_key(url) not in reviews:
            return "a query not on the reviewed list"
        return None
    return rule


def redacted(url: str) -> str:
    """url for writing out: the userinfo, the fragment and every query name or value the format layer refuses are
    masked; a URL the format layer admits is unchanged."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return MASK
    netloc = parts.netloc
    if "@" in netloc:
        netloc = MASK + "@" + netloc.rsplit("@", 1)[1]
    query = parts.query
    if query:
        kept = []
        for piece in query.split("&"):
            name, sep, value = piece.partition("=")
            semicolon = ";" in piece or "%3b" in piece.lower()
            if _format_refusal(name, value) is None and not semicolon:
                kept.append(piece)
            elif credential_like(name) or any("@" in form for form in _forms(name)) or ";" in name \
                    or "%3b" in name.lower():
                kept.append(MASK + (sep + MASK if sep else ""))
            else:
                kept.append(name + sep + MASK)
        query = "&".join(kept)
    fragment = MASK if parts.fragment or url.endswith("#") else ""
    return urlunsplit(parts._replace(netloc=netloc, query=query, fragment=fragment))


def redacted_unless_reviewed(url: str, reviews: Mapping[str, Review]) -> str:
    """For a reader's outputs: redacted(url), and in addition every query value masked unless the URL is on the
    reviewed list (an unlisted query may hold an ordinary-looking secret no format can see)."""
    out = redacted(url)
    parts = urlsplit(out)
    if not parts.query or exact_key(url) in reviews:
        return out
    pieces = [piece.partition("=") for piece in parts.query.split("&")]
    query = "&".join(name + sep + (MASK if sep else "") for name, sep, _ in pieces)
    return urlunsplit(parts._replace(query=query))


def reviews_summary(reviews: Mapping[str, Review]) -> list[dict[str, Any]]:
    """The list as a plan records it: each URL with its reviewer, reason and date."""
    return [{"url": r.url, "reviewer": r.reviewer, "reason": r.reason, "date": r.date}
            for _, r in sorted(reviews.items())]
