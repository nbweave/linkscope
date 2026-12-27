#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Experimental, offline: where on a donor page does the backlink to the target sit?

Two separate layers, so each can be audited on its own:

* extract_link_evidence reads one HTML document that is already on disk. The
  document is parsed by html5lib, a spec HTML5 tree builder, in a child
  process with wall-clock, CPU and memory limits. For every anchor whose href
  is the same resource as a target URL (strict identity, see exact_key) it
  records the location of that exact link: its ancestor tags, the roles its
  ancestors declare through a closed vocabulary of class, id, itemprop and
  itemtype tokens, the landmarks around it, the unlabelled regions between it
  and its nearest labelled container, noscript or template context, its
  rel tokens, whether it is a declared microdata property of that container,
  and the innermost schema.org card item around it (type, repetition beside
  items of its type, place signal, enclosing editorial text). Anchors that only carry a target inside a query parameter (a
  redirect wrapper) are kept apart as indirect. Anchors that differ from a
  target only by scheme, www, a trailing dot or slash, a port or a query are
  kept apart as near matches with their differences, never as exact evidence.
  Page-level metadata (lang, JSON-LD types and microdata itemtypes from a
  closed set, an addressCountry) is recorded apart and never counts as link
  location.
* categorize maps exact evidence to a hypothesis with a closed rule table.
  Conflicting, truncated, indirect, noscript, near-only or missing evidence
  gives unknown. The result is a hypothesis with its basis, never a gold label
  or a published category, and it never infers geography.

No network code exists here: this module never fetches a page, a robots file
or a redirect. Page text is not kept, only counts and closed tokens. Class
names are chosen by the page author, so they are weak evidence by nature.
classification rules edge cases: a comment under an article is crowd, a listing a submit.
"""

from __future__ import annotations

import base64
import codecs
import importlib.util
import ipaddress
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

if __name__ == "__main__":
    # -I deliberately ignores inherited environment flags. Parser children
    # must not create bytecode beside the actual, module-relative source.
    sys.dont_write_bytecode = True

EVIDENCE_VERSION = 8  # 7 is taken by the unmerged P1 experiment branch
MAX_INPUT_BYTES = 2_000_000
MAX_OCCURRENCES = 20
MAX_ANCESTOR_TAGS = 12
MAX_DEPTH = 512
PARSE_TIME_LIMIT_S = 10.0
PARSE_MEMORY_LIMIT_BYTES = 1 << 30
# Internal, opt-in (extract_dom_provenance only): the whole-capture DOM record of contract C1-DOM v2, section 2.1.
DOM_PROVENANCE_VERSION = 1
MAX_SUBJECT_ANCHORS = 64
_MODULE = Path(__file__).resolve()

# Closed vocabulary. A class or id token counts only when it equals an entry or
# starts with an entry followed by "-" or "_"; any other token is counted, never
# kept, so no free page text reaches the evidence. Tokens and other attributes on
# <html> or <body> give no role: they describe the whole page (a layout with a
# sidebar, a post template), and would otherwise decide every link on it.
_ROLE_TOKENS: Mapping[str, str] = {
    "comment": "comment", "comments": "comment", "commentlist": "comment", "reply": "comment",
    "widget": "widget", "sidebar": "widget", "blogroll": "widget", "footer": "widget",
    "site-footer": "widget", "menu": "widget",
    "entry-content": "editorial", "post-content": "editorial", "article-body": "editorial",
    "article-content": "editorial",
    "listing": "listing", "company-card": "listing", "business-card": "listing",
    "profile": "profile", "author-bio": "profile", "user-profile": "profile",
}
_ITEMPROP_ROLE = {"articlebody": "editorial"}
# An <article> element gives no role: comments and cards are articles too.
_LANDMARK_ROLE = {"aside": "widget", "footer": "widget", "nav": "widget"}
_LANDMARKS = ("article", "main", "aside", "footer", "nav", "header", "section")
_ITEMTYPE_ROLE = {"comment": "comment", "usercomments": "comment", "discussionforumposting": "comment"}
# Items that yield: schema.org names checked against the vocabulary file read
# 2026-09-27 (release 30.1). Answer and Question are subclasses of Comment, but
# schema.org also uses them for FAQ documents, so they are crowd only on a
# QAPage (see _answer). CorrectionComment is a publisher's correction and gives
# no role. LocalBusiness is a subclass of Organization; other subclasses are not
# listed and give no role. Such an item gives its role only when it is nobody's
# property (itemprop absent, a list-entry property, or for a question or answer
# its place in a question: mainEntity, acceptedAnswer, suggestedAnswer), is not on <html> or
# <body>, does not itself carry a comment or widget role, and sits outside
# editorial text: an author, publisher, manufacturer or a company named in an
# article is part of what encloses it, not a card.
_ITEM_ROLE = {"answer": "answer", "question": "answer",
              "organization": "listing", "localbusiness": "listing", "person": "profile"}
_LIST_ENTRY_PROPS = frozenset({"itemlistelement", "item"})
# A question is its page's main entity and an answer its question's, in schema.org's QAPage markup.
_QA_PROPS = _LIST_ENTRY_PROPS | {"mainentity", "acceptedanswer", "suggestedanswer"}
_PAGE_WIDE_TAGS = frozenset({"html", "body"})
# classification rules place markup inside a listing card; a card holding it needs market binding.
_PLACE_ITEMPROPS = frozenset({"address", "addresscountry"})
# WebPage types that describe the page wherever they are declared.
_QA_PAGES = frozenset({"qapage", "faqpage"})
# Page-level schema.org types kept by name; all others are only counted. Only
# JSON-LD counts as page level: an itemtype belongs to one element, possibly the
# link's own container, so it may give a role but never corroborates one.
_SCHEMA_READING = {"article": "editorial", "blogposting": "editorial", "newsarticle": "editorial",
                   "localbusiness": "listing", "profilepage": "profile"}
_KNOWN_SCHEMA = frozenset(_SCHEMA_READING) | frozenset(_ITEMTYPE_ROLE) | frozenset(_ITEM_ROLE) | _QA_PAGES
# Exact Ahrefs page_type_source values that corroborate a location reading. Ahrefs
# documents the field only as "AI-predicted hierarchical page type paths", with no
# published vocabulary, so the table lists the values observed in the sealed
# 2026-09-04 rows and the 2026-09-25 live read (29 values), each reviewed against
# Classification rules: every article format is the site's own editorial text (§3.2) except
# /Article/Wiki, which is community-edited; of the listings only a business card
# is a submit (§3.3); product, service, event, property and location listings,
# core, landing, tool, collection and forum pages corroborate nothing. Any value
# not listed, including a new one or a directory or profile type, gives no
# reading until it is observed and reviewed; a profile is corroborated only by
# JSON-LD ProfilePage.
PAGE_TYPE_READINGS: dict[str, str] = {
    **{value: "editorial" for value in (
        "/Article", "/Article/Comparisons", "/Article/Definitions", "/Article/How_to", "/Article/Listicle",
        "/Article/News_Update", "/Article/Opinion_Piece", "/Article/Product_or_Brand_Review", "/Article/Roundup",
        "/Article/Story", "/Article/Study_or_Research_Findings", "/Article/Thought_Leadership",
        "/Article/Tutorial_or_Guide")},
    "/Listing/Business": "listing",
}
_HYPOTHESIS = {"editorial": "articles", "listing": "submits", "profile": "submits"}
# Between the link and its labelled container, any element with a class or id
# outside the vocabulary, or any sectioning or table-cell element, is an
# unlabelled region, whatever its tag.
_REGION_TAGS = frozenset({"article", "section", "aside", "nav", "td", "th", "table"})
# Element names of the HTML standard; any other name is reported by kind only,
# since a custom element name is chosen by the page author.
_HTML_TAGS = frozenset("""
a abbr address area article aside audio b base bdi bdo blockquote body br button canvas caption cite
code col colgroup data datalist dd del details dfn dialog div dl dt em embed fieldset figcaption figure
footer form h1 h2 h3 h4 h5 h6 head header hgroup hr html i iframe img input ins kbd label legend li link
main map mark menu meta meter nav noscript object ol optgroup option output p picture pre progress q rp
rt ruby s samp script search section select slot small source span strong style sub summary sup table
tbody td template textarea tfoot th thead time title tr track u ul var video wbr center font marquee
nobr big tt strike frame frameset noframes
""".split())
_FOREIGN = {"{http://www.w3.org/2000/svg}": "foreign:svg", "{http://www.w3.org/1998/Math/MathML}": "foreign:math"}
# Contexts where a link is not shown as ordinary page content.
_CONTEXT_TAGS = ("noscript", "template")
_NUMERIC_HOST = re.compile(r"(?i)^(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+))*$")
_JSON_LD_TYPE = re.compile(r'"@type"\s*:\s*(?:"([^"]+)"|\[([^\]]*)\])')
# Scoped JSON-LD reading. A page's genre comes from its top-level nodes (the root, items of a
# root array, items of @graph) and what they name as mainEntity. Types nested as property values
# describe related entities (a publisher, an author, an employer), not the page. A top-level node
# is set aside as an entity only when an independent top-level node reaches it through identity
# properties; a node that is a mainEntity or what the page is about (nested or by @id), carries
# mainEntityOfPage, shares its @id with another node, or sits in an unanchored reference cycle
# stays page level, so genuine conflicts remain. Anything that does not parse, repeats a key or
# exceeds the bounds is read as before (every type counts at page level).
_JSON_LD_IDENTITY = frozenset({"publisher", "author", "creator", "provider", "brand", "sourceorganization",
                               "copyrightholder", "funder", "sponsor", "manufacturer", "seller", "organizer",
                               "contributor", "editor", "worksfor", "parentorganization", "memberof", "affiliation"})
# What a page-level node names as its mainEntity or what it is about is page level too.
_JSON_LD_PAGE_PROPS = frozenset({"mainentity", "about"})
_JSON_LD_LIMITS = {"max_nodes": 5000, "max_depth": 32}
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
# WHATWG URL percent-encode sets beyond C0 controls and non-ASCII.
_PATH_ENCODE = frozenset(' "#<>?`{}')
_QUERY_ENCODE = frozenset(" \"#<>'")
_DEFAULT_PORT = {"http": 80, "https": 443}
# The URL standard trims only C0 controls and space; str.strip() would also drop
# U+00A0 and other Unicode spaces, which a browser keeps as part of the URL.
_C0_OR_SPACE = "".join(chr(code) for code in range(0x21))

# Candidate occurrence-local rules (integrator seq 277): off unless extract_link_evidence(candidate=True)
# records their features and categorize(candidate=True) reads them, so the default output stays version 8.
# No class name or host is listed: the signals are structure and text amounts.
# * user_record: an unlocated link in running text inside one of at least two same-signature sibling
#   records (tag and class tokens) that each hold text. A group whose parent is the page body, or one of whose
#   members itself holds such a group (columns or cells around posts), is layout. dt/dd fields are never
#   records. Only the page's main record group counts: the one holding the most text outside widgets and
#   the header, and alone in holding it (a tie abstains), so a related-topics or directory block beside a
#   larger thread is not posts. A tokenised comment list still competes: a link in it reads as comment anyway. Crowd only on a discussion page: JSON-LD DiscussionForumPosting, or the caller's own statement
#   (categorize(discussion_page=True); the callers here use the classifier's URL-only verdict on the page URL).
#   This module never computes that statement.
# * dom_single_article: an editorial link in running text inside the page's only <article> that holds an h1
#   and is no comment or widget, with the page's only editorial container holding a body of text, and no
#   widget or comment around the link; it corroborates articles only when the page has no vendor page type and no
#   schema.org type of any kind (a type the tables do not map is a signal too). Other articles
#   without an h1 (related-post teasers) do not matter; a blog index (no article with an h1) never holds.
CANDIDATE_RULES = "occurrence-local-5"  # 1 failed review (seq 280); 2 was reported in seq 282; 3 and 4 were reviewed
_RECORD_TAGS = frozenset({"li", "article", "section", "div", "tr", "td"})  # no dt/dd: name-value fields
_BLOCK_TAGS = frozenset({"p", "div", "li", "td", "dd", "blockquote", "section", "article"})
_TEXT_SKIP = frozenset({"script", "style", "noscript", "template"})
RECORD_TEXT_MIN = 100  # characters a record, and the block around the link, must hold
RUNNING_TEXT_RATIO = 3  # the block around the link holds at least this many times the link's own text
ARTICLE_BODY_MIN = 1_000  # characters in the single article's editorial container
_DISCUSSION_SCHEMA = frozenset({"discussionforumposting"})


class EvidenceError(RuntimeError):
    """The isolated parser failed for a reason other than a resource limit."""


SETUP_MESSAGE = (
    "html5lib is not installed: it is an exact runtime dependency, pinned identically in the content-evidence "
    "dependency group. Run: uv sync --frozen --group content-evidence"
)


def require_html5lib() -> None:
    """Fail with the setup step instead of a parser crash when the group is missing."""
    if importlib.util.find_spec("html5lib") is None:
        raise EvidenceError(SETUP_MESSAGE)


# ---- target safety ---------------------------------------------------------

def _canonical_host(host: str) -> str | None:
    """Lower-case ASCII host, or None when IDNA would remap it.

    Python's IDNA codec follows IDNA2003, which maps some characters (ß to ss,
    full-width digits to ASCII) where IDNA2008 would not; such a host is
    ambiguous, so it never matches and a target with it awaits review.
    """
    lowered = host.lower()
    if lowered.isascii():
        return lowered
    try:
        encoded = lowered.encode("idna").decode("ascii")
        if encoded.encode("ascii").decode("idna") != lowered.rstrip("."):
            return None
    except UnicodeError:
        return None
    return encoded + ("." if lowered.endswith(".") and not encoded.endswith(".") else "")


def _brackets_ok(netloc: str, host: str) -> bool:
    """A bracketed host must be a plain IPv6 address: no IPvFuture form, no zone id."""
    if "[" not in netloc and "]" not in netloc:
        return True
    try:
        return "%" not in host and isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        return False


def target_safety(url: str) -> str | None:
    """Why a target URL must be excluded pending review, or None when it may be used.

    A format rule, not a list of secret names: a usable target is an http(s)
    URL with a public host, no userinfo, no query and no fragment. Anything
    else waits for a person, since a query can carry a token and can also
    select another page; nothing is stripped to make a URL usable.
    """
    text = url.strip(_C0_OR_SPACE)
    try:
        parts = urlsplit(text)
        raw_host = parts.hostname or ""
        parts.port  # noqa: B018 - a malformed port raises here
    except ValueError:
        return "an unparsable URL"
    if not _brackets_ok(parts.netloc, raw_host):
        return "an unparsable URL"
    if parts.scheme.lower() not in {"http", "https"} or not raw_host:
        return "not an http(s) URL with a host"
    if parts.username is not None or parts.password is not None:
        return "credentials in the URL"
    if parts.query or parts.fragment or "?" in text or "#" in text:
        return "a query or fragment"
    canonical = _canonical_host(raw_host)
    if canonical is None:
        return "a host that IDNA remaps"
    host = canonical.rstrip(".")
    if not re.fullmatch(r"[a-z0-9.:\[\]-]+", host):
        return "a host with characters outside letters, digits, dots and hyphens"
    if _NUMERIC_HOST.match(host) or ":" in host:
        try:
            return None if ipaddress.ip_address(host).is_global else "a non-public address"
        except ValueError:
            return "a numeric host that is not a plain address"
    if host == "localhost" or host.endswith((".local", ".localhost", ".internal")) or "." not in host:
        return "a local host name"
    return None


# ---- strict resource identity ----------------------------------------------

def _encode_component(text: str, encode_set: frozenset[str]) -> str | None:
    """RFC 3986 §6.2.2 and the WHATWG URL serializer: escape hex upper-cased,
    escapes of unreserved characters decoded, other characters percent-encoded
    as UTF-8 where the URL standard encodes them. None for a lone surrogate."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        escape = text[index + 1:index + 3]
        if char == "%" and len(escape) == 2 and all(c in "0123456789abcdefABCDEF" for c in escape):
            decoded = chr(int(escape, 16))
            out.append(decoded if decoded in _UNRESERVED else "%" + escape.upper())
            index += 3
            continue
        if ord(char) < 0x21 or ord(char) > 0x7E or char in encode_set:
            try:
                out.append(quote(char, safe=""))
            except UnicodeEncodeError:
                return None
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _remove_dot_segments(path: str) -> str:
    output: list[str] = []
    segments = path.split("/")
    for segment in segments:
        if segment == "..":
            if len(output) > 1:
                output.pop()
        elif segment != ".":
            output.append(segment)
    if segments[-1] in {".", ".."}:
        output.append("")
    return "/".join(output)


def _clean(url: str) -> str:
    """WHATWG pre-processing: trim C0 controls and space, and read a backslash
    as a slash before the query of an http(s) URL. urlsplit itself drops tab
    and newline."""
    text = url.strip(_C0_OR_SPACE)
    head, mark, rest = text.partition("?")
    head, hash_mark, fragment = head.partition("#") if not mark else (head, "", "")
    return head.replace("\\", "/") + hash_mark + fragment + mark + rest


def exact_key(url: str) -> str | None:
    """The resource an http(s) URL names, or None when it cannot be compared safely.

    Only standards-equivalent forms are merged: scheme and host case, IDNA
    A-label form, the scheme's default port, an empty path as "/", dot
    segments, escape case, escapes of unreserved characters and the URL
    standard's percent-encoding of other characters. The fragment is dropped
    because it is never sent to the server. Scheme, www, a trailing dot, a
    trailing slash, the query and its order all stay significant. A URL with
    userinfo never has a key.
    """
    text = _clean(url)
    try:
        parts = urlsplit(text)
        raw_host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORT or not raw_host or "@" in parts.netloc:
        return None
    if not _brackets_ok(parts.netloc, raw_host):
        return None
    host = _canonical_host(raw_host)
    path = _encode_component(parts.path or "/", _PATH_ENCODE)
    has_query = "?" in text.split("#", 1)[0]
    query = _encode_component(parts.query, _QUERY_ENCODE) if has_query else ""
    if host is None or path is None or query is None:
        return None
    path = _remove_dot_segments(path if path.startswith("/") else "/" + path)
    host = f"[{host}]" if ":" in host else host  # an IPv6 literal keeps its brackets
    netloc = host if port in (None, _DEFAULT_PORT[scheme]) else f"{host}:{port}"
    return f"{scheme}://{netloc}{path}" + (f"?{query}" if has_query else "")


def _loose_parts(key: str) -> tuple[str, str]:
    """Host without www or a trailing dot, and path without a trailing slash, of an exact key."""
    parts = urlsplit(key)
    host = (parts.hostname or "").rstrip(".")
    return (host[4:] if host.startswith("www.") else host), (parts.path.rstrip("/") or "/")


def _differences(href_key: str, target_key: str) -> list[str]:
    href, target = urlsplit(href_key), urlsplit(target_key)
    href_host, target_host = href.hostname or "", target.hostname or ""
    found = []
    if href.scheme != target.scheme:
        found.append("scheme")
    if href_host.rstrip(".").startswith("www.") != target_host.rstrip(".").startswith("www."):
        found.append("www")
    if href_host.endswith(".") != target_host.endswith("."):
        found.append("trailing_dot")
    if href.port != target.port:
        found.append("port")
    if href.path.endswith("/") != target.path.endswith("/") and href.path != target.path:
        found.append("trailing_slash")
    if href_key.partition("?")[1] or target_key.partition("?")[1]:
        found.append("query")
    return found


# ---- isolated tree building -------------------------------------------------

def _item_type(element: Any) -> str | None:
    """The yielding item type an element declares, unless it is page-wide or another item's property."""
    if element.tag in _PAGE_WIDE_TAGS:
        return None
    name = next((name for name in map(_schema_name, (element.get("itemtype") or "").split())
                 if name in _ITEM_ROLE), None)
    allowed = _QA_PROPS if _ITEM_ROLE.get(name or "") == "answer" else _LIST_ENTRY_PROPS
    return None if set((element.get("itemprop") or "").lower().split()) - allowed else name


def _frame_roles(attrs: Mapping[str, str]) -> tuple[set[str], int]:
    roles: set[str] = set()
    unknown = 0
    for token in (attrs.get("class") or "").split() + (attrs.get("id") or "").split():
        lowered = token.lower()
        role = next((r for name, r in _ROLE_TOKENS.items()
                     if lowered == name or lowered.startswith((name + "-", name + "_"))), None)
        if role:
            roles.add(role)
        else:
            unknown += 1
    for itemprop in (attrs.get("itemprop") or "").lower().split():
        if itemprop in _ITEMPROP_ROLE:
            roles.add(_ITEMPROP_ROLE[itemprop])
    for itemtype in (attrs.get("itemtype") or "").split():
        name = itemtype.rstrip("/").rsplit("/", 1)[-1].lower()
        if name in _ITEMTYPE_ROLE:
            roles.add(_ITEMTYPE_ROLE[name])
    return roles, unknown


def _schema_name(name: str) -> str:
    return name.strip().rstrip("/").rsplit("/", 1)[-1].lower()


def _ld_types(node: Mapping[str, Any]) -> list[str]:
    value = node.get("@type")
    values = value if isinstance(value, list) else [value]
    return [v for v in values if isinstance(v, str)]


def _ld_walk(data: Any) -> list[dict[str, Any]] | None:
    """Every JSON object in the document, or None past the node or depth bound."""
    found: list[dict[str, Any]] = []
    stack = [(data, 0)]
    count = 0
    while stack:
        value, depth = stack.pop()
        count += 1
        if count > _JSON_LD_LIMITS["max_nodes"] or depth > _JSON_LD_LIMITS["max_depth"]:
            return None
        if isinstance(value, dict):
            found.append(value)
            stack.extend((v, depth + 1) for v in value.values())
        elif isinstance(value, list):
            stack.extend((v, depth + 1) for v in value)
    return found


def _ld_refs(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [v["@id"] for v in values if isinstance(v, dict) and isinstance(v.get("@id"), str)]


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("a repeated key is ambiguous")  # json.loads would silently keep the last one
    return dict(pairs)


def _ld_top(roots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The root objects, or the items of their @graph (a list or a single object) plus the root
    itself when it has a type of its own."""
    top: list[dict[str, Any]] = []
    for root in roots:
        graph = root.get("@graph")
        items = graph if isinstance(graph, list) else [graph] if isinstance(graph, dict) else None
        if items is None:
            top.append(root)
        else:
            top.extend(([root] if _ld_types(root) else []) + [g for g in items if isinstance(g, dict)])
    return top


def _scoped_json_ld(text: str) -> tuple[list[str], list[str]] | None:
    """(page-level type names, entity type names) of one JSON-LD script, or None to fall back."""
    try:
        data = json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        return None
    nodes = _ld_walk(data)
    if nodes is None:
        return None
    top = _ld_top([r for r in (data if isinstance(data, list) else [data]) if isinstance(r, dict)])
    ids = [n.get("@id") if isinstance(n.get("@id"), str) else None for n in top]
    by_id: dict[str, list[int]] = {}
    for i, node_id in enumerate(ids):
        if node_id is not None:
            by_id.setdefault(node_id, []).append(i)
    edges = {i: {t for key, value in top[i].items() if key.lower() in _JSON_LD_IDENTITY
                 for ref in _ld_refs(value) for t in by_id.get(ref, [])} for i in range(len(top))}
    page_ids = {ref for n in nodes for key, value in n.items() if key.lower() in _JSON_LD_PAGE_PROPS
                for ref in _ld_refs(value)}
    # nodes named by page_ids are added to the genre below, top level or nested alike
    protected = {i for i, n in enumerate(top) if any(k.lower() == "mainentityofpage" for k in n)}
    protected |= {i for i, node_id in enumerate(ids) if node_id is not None and len(by_id[node_id]) > 1}
    referenced = {t for targets in edges.values() for t in targets}
    anchors = [i for i in range(len(top)) if i not in referenced]
    reached: set[int] = set()
    frontier = list(anchors)
    while frontier:
        for target in edges[frontier.pop()]:
            if target not in reached:
                reached.add(target)
                frontier.append(target)
    genre = [top[i] for i in range(len(top)) if i not in reached or i in protected]
    genre += [n for n in nodes if isinstance(n.get("@id"), str) and n["@id"] in page_ids]  # nested by @id
    pending = list(genre)  # what a page-level node names as mainEntity or is about, nested, is page level, transitively
    seen = {id(n) for n in genre}
    while pending:
        for key, value in pending.pop().items():
            if key.lower() in _JSON_LD_PAGE_PROPS:
                for item in value if isinstance(value, list) else [value]:
                    if isinstance(item, dict) and id(item) not in seen:
                        seen.add(id(item))
                        genre.append(item)
                        pending.append(item)
    genre_ids = {id(n) for n in genre}
    page = [t for n in genre for t in _ld_types(n)]
    entity = [t for n in nodes if id(n) not in genre_ids for t in _ld_types(n)]
    return page, entity


def _page_metadata(root: Any, elements: list[Any]) -> tuple[dict[str, Any], str | None]:
    schema: set[str] = set()
    entities: set[str] = set()
    itemtypes: set[str] = set()
    other = scripts = unparsed = 0
    address = False
    generator = False
    base = None
    for element in elements:
        tag = element.tag
        if tag == "meta" and (element.get("name") or "").lower() == "generator":
            generator = True
        elif tag == "base" and base is None and element.get("href"):
            base = element.get("href").strip(_C0_OR_SPACE)
        elif tag == "script" and (element.get("type") or "").strip().lower() == "application/ld+json":
            data = element.text or ""
            scripts += 1
            try:
                scoped = _scoped_json_ld(data)
            except (TypeError, AttributeError):  # an unexpected shape is read as before, never lost
                scoped = None
            if scoped is None:
                unparsed += 1
                scoped = ([name for single, many in _JSON_LD_TYPE.findall(data)
                           for name in ([single] if single else re.findall(r'"([^"]+)"', many))], [])
            for names, bucket in ((scoped[0], schema), (scoped[1], entities)):
                for name in names:
                    if _schema_name(name) in _KNOWN_SCHEMA:
                        bucket.add(_schema_name(name))
                    else:
                        other += 1
            address = address or '"addressCountry"' in data
        for itemtype in (element.get("itemtype") or "").split():
            if _schema_name(itemtype) in _KNOWN_SCHEMA:
                itemtypes.add(_schema_name(itemtype))
            else:
                other += 1
        address = address or (element.get("itemprop") or "").lower() == "addresscountry"
    primary = (root.get("lang") or "").split("-")[0].lower()
    return {
        "lang": primary if re.fullmatch(r"[a-z]{2,3}", primary) else None,
        "generator_present": generator,
        "schema_types": sorted(schema),
        # Types seen only as related entities (a publisher, an author, an employer); audit only.
        "schema_entity_types": sorted(entities - schema),
        "json_ld_scripts": scripts,
        "json_ld_unparsed": unparsed,
        "itemtypes": sorted(itemtypes),
        "schema_other_types": other,
        "address_country_present": address,
    }, base


def _tag_name(tag: str) -> str:
    """The element name from the HTML standard, or only its kind."""
    if tag in _HTML_TAGS:
        return tag
    for prefix, kind in _FOREIGN.items():
        if tag.startswith(prefix):
            return kind
    return "custom-element" if "-" in tag else "unknown-element"


def _elements(parent: Any) -> list[Any]:
    return [child for child in parent if isinstance(child.tag, str)]


def _card(chain: list[Any], cards: list[int]) -> dict[str, Any] | None:
    """The innermost card around the link: its type, how many cards of its type repeat beside it
    (as siblings, or as cousins under one wrapper each) and whether it holds place markup."""
    if not cards:
        return None
    index = cards[-1]
    card = chain[index]
    name = _item_type(card)
    repeated = 1
    if index >= 1:
        repeated = max(repeated, sum(1 for e in _elements(chain[index - 1]) if _item_type(e) == name))
    if index >= 2:
        repeated = max(repeated, sum(1 for wrapper in _elements(chain[index - 2]) for e in _elements(wrapper)
                                     if _item_type(e) == name))
    place = name == "localbusiness"
    for element in card.iter():
        if place:
            break
        if isinstance(element.tag, str):
            place = bool(set((element.get("itemprop") or "").lower().split()) & _PLACE_ITEMPROPS
                         or "postaladdress" in map(_schema_name, (element.get("itemtype") or "").split()))
    return {"type": name, "repeated": repeated, "place_bound": place}


def _item_property(chain: list[Any], anchor: Any, nearest: int | None) -> bool:
    """The link is a declared microdata property of the item that is its nearest labelled container."""
    if nearest is None or not (anchor.get("itemprop") or "").strip() or "itemscope" in anchor.attrib:
        return False
    owner = next((i for i in range(len(chain) - 1, -1, -1) if "itemscope" in chain[i].attrib), None)
    return owner == nearest


def _location(chain: list[Any], anchor: Any, key: str, via: str, fragment: bool) -> dict[str, Any]:
    frames: list[tuple[str, set[str], int]] = []
    cards: list[int] = []
    in_editorial = False
    for index, element in enumerate(chain):
        tag = _tag_name(element.tag)
        roles, unknown = _frame_roles(element.attrib)
        if element.tag in _PAGE_WIDE_TAGS:
            roles = set()  # page-wide attributes describe the page's layout, never a container around the link
        roles |= {_LANDMARK_ROLE[tag]} if tag in _LANDMARK_ROLE else set()
        item = _item_type(element)
        if item and not in_editorial and not roles & {"comment", "widget"}:
            roles.add(_ITEM_ROLE[item])
            cards += [index] if _ITEM_ROLE[item] != "answer" else []
        in_editorial = in_editorial or "editorial" in roles
        frames.append((tag, roles, unknown))
    tags = [tag for tag, _, _ in frames]
    nearest = next((i for i in range(len(frames) - 1, -1, -1) if frames[i][1]), None)
    inner = frames[nearest + 1:] if nearest is not None else frames
    outer = {role for _, roles, _ in frames[:nearest or 0] for role in roles}
    return {
        "target": key,
        "via": via,
        "fragment_present": fragment,
        "ancestor_tags": tags[-MAX_ANCESTOR_TAGS:],
        "landmarks": {name: tags.count(name) for name in _LANDMARKS if name in tags},
        "context": [name for name in _CONTEXT_TAGS if name in tags],
        # The nearest labelled container decides; an enclosing comment or widget
        # outranks a card (see _reading).
        "nearest_roles": sorted(frames[nearest][1]) if nearest is not None else [],
        "outer_roles": sorted(outer),
        "unlabelled_regions_between": sum(1 for tag, _, unknown in inner if unknown or tag in _REGION_TAGS),
        "unknown_class_tokens": sum(unknown for _, _, unknown in frames),
        # Google accepts rel values as a space- or comma-separated list; recorded only, no rule reads it
        "rel": sorted(set(re.split(r"[\s,]+", (anchor.get("rel") or "").lower())) & {"nofollow", "ugc", "sponsored"}),
        "item_property": _item_property(chain, anchor, nearest),
        "card": _card(chain, cards),
    }


def _text_map(root: Any) -> dict[Any, int]:
    """Characters of text under every element, in one pass: whitespace collapsed, script, style, noscript and
    template left out, an element's own tail not counted."""
    order, stack = [], [root]
    while stack:
        node = stack.pop()
        order.append(node)
        if isinstance(node.tag, str) and node.tag not in _TEXT_SKIP:
            stack.extend(node)
    chars: dict[Any, int] = {}
    for node in reversed(order):  # every child before its parent
        if not isinstance(node.tag, str) or node.tag in _TEXT_SKIP:
            chars[node] = 0  # a comment node, or a subtree that is never shown as text
            continue
        total = len(" ".join((node.text or "").split()))
        for child in node:
            total += chars.get(child, 0) + len(" ".join((child.tail or "").split()))
        chars[node] = total
    return chars


def _signature(element: Any) -> tuple[str, tuple[str, ...]]:
    return element.tag, tuple(sorted((element.get("class") or "").split()))


def _record_group(siblings: list[Any], chars: Mapping[Any, int]) -> bool:
    """At least two record-tag siblings of one signature each hold text."""
    counts: dict[tuple[str, tuple[str, ...]], int] = {}
    for element in siblings:
        if element.tag in _RECORD_TAGS and chars.get(element, 0) >= RECORD_TEXT_MIN:
            key = _signature(element)
            counts[key] = counts.get(key, 0) + 1
            if counts[key] >= 2:
                return True
    return False


class _Structure:
    """What the candidate rules read from one document, computed once (see CANDIDATE_RULES)."""

    def __init__(self, root: Any, elements: list[Any], parent: Mapping[Any, Any]) -> None:
        self.chars = _text_map(root)
        # holds_records: a record group sits somewhere inside the element (its children or deeper)
        self.holds_records: dict[Any, bool] = {}
        for element in reversed(elements):
            children = _elements(element)
            self.holds_records[element] = _record_group(children, self.chars) or any(
                self.holds_records.get(child, False) for child in children)

        def enclosed(element: Any) -> set[str]:
            roles, node = set(), element
            while node in parent:
                node = parent[node]
                roles |= _own_roles(node)
            return roles
        articles = [e for e in elements if e.tag == "article"
                    and not (_own_roles(e) | enclosed(e)) & {"comment", "widget"}]
        headed = [e for e in articles if any(True for _ in e.iter("h1"))]
        editorial = [e for e in elements if "editorial" in _own_roles(e) and "editorial" not in enclosed(e)]
        self.single = headed[0] if len(headed) == 1 else None
        # aside: a group inside a widget or the header never competes for the main group
        self.aside: dict[Any, bool] = {}
        for element in elements:  # document order: a parent before its children
            self.aside[element] = self.aside.get(parent.get(element), False) or element.tag == "header" or (
                "widget" in _own_roles(element))
        self.groups = self._groups(elements)
        main = [chars for (key, _), chars in self.groups.items() if not self.aside_by_id.get(key, False)]
        self.main_group_chars = max(main, default=0)
        self.main_group_count = main.count(self.main_group_chars) if main else 0
        self.page = {"articles": len(articles), "articles_with_h1": len(headed),
                     "editorial_containers": len(editorial)}

    def _groups(self, elements: list[Any]) -> dict[tuple[int, tuple[str, tuple[str, ...]]], int]:
        """Text held by every record group that is not layout, keyed by its parent and signature."""
        groups: dict[tuple[int, tuple[str, tuple[str, ...]]], int] = {}
        self.aside_by_id: dict[int, bool] = {}
        for element in elements:
            if element.tag in _PAGE_WIDE_TAGS:
                continue
            self.aside_by_id[id(element)] = self.aside.get(element, False)
            members: dict[tuple[str, tuple[str, ...]], list[Any]] = {}
            for child in _elements(element):
                if child.tag in _RECORD_TAGS:
                    members.setdefault(_signature(child), []).append(child)
            for key, same in members.items():
                holding = [self.chars.get(e, 0) for e in same if self.chars.get(e, 0) >= RECORD_TEXT_MIN]
                if len(holding) >= 2 and not any(self.holds_records.get(e, False) for e in same):
                    groups[(id(element), key)] = sum(holding)
        return groups

    def text_record(self, chain: list[Any]) -> dict[str, Any] | None:
        """The nearest ancestor that is one of at least two same-signature siblings that hold text, in the page's
        main record group. A group whose parent is the page itself, or one of whose members holds a record group,
        is page layout and is never recorded in self.groups (_groups), so it is no record."""
        for index in range(len(chain) - 1, max(0, len(chain) - 1 - MAX_ANCESTOR_TAGS), -1):
            element = chain[index]
            if element.tag not in _RECORD_TAGS:
                continue
            same = [e for e in _elements(chain[index - 1]) if _signature(e) == _signature(element)]
            sizes = [self.chars.get(e, 0) for e in same]
            if sum(1 for size in sizes if size >= RECORD_TEXT_MIN) < 2:
                continue
            # a layout group (columns or cells around records) is never recorded in self.groups, so it holds 0;
            # a smaller group beside the page's main one is related topics or a directory block
            group_chars = self.groups.get((id(chain[index - 1]), _signature(element)), 0)
            if group_chars < max(self.main_group_chars, 1) or self.main_group_count != 1:
                return None  # not the one main group: a smaller group, or a tie
            return {"tag": element.tag, "repeats": len(same), "levels_up": len(chain) - index,
                    "member_chars": sorted(sizes, reverse=True)[:MAX_OCCURRENCES], "group_chars": group_chars,
                    "record_groups": len(self.groups)}
        return None

    def occurrence(self, chain: list[Any], anchor: Any) -> dict[str, Any]:
        block = next((e for e in reversed(chain) if e.tag in _BLOCK_TAGS), None)
        block_chars = self.chars.get(block, 0) if block is not None else 0
        link_chars = self.chars.get(anchor, 0)
        nearest = next((e for e in reversed(chain) if _own_roles(e)), None)
        editorial = nearest is not None and "editorial" in _own_roles(nearest)
        return {"text_record": self.text_record(chain),
                "running_text": block_chars >= RECORD_TEXT_MIN and block_chars >= RUNNING_TEXT_RATIO * max(link_chars, 1),
                "link_chars": link_chars, "block_chars": block_chars,
                "header": any(e.tag == "header" for e in chain),
                "in_single_article": self.single is not None and any(e is self.single for e in chain),
                "editorial_chars": self.chars.get(nearest, 0) if editorial else None}


def _own_roles(element: Any) -> set[str]:
    if element.tag in _PAGE_WIDE_TAGS:
        return set()
    roles = _frame_roles(element.attrib)[0]
    return roles | ({_LANDMARK_ROLE[element.tag]} if element.tag in _LANDMARK_ROLE else set())


def _nested_key(value: str) -> str | None:
    try:
        return exact_key(urljoin("https:", value))
    except ValueError:
        return None


def _match(absolute: str, exact: set[str], loose: Mapping[tuple[str, str], str]
           ) -> tuple[str, str, str] | None:
    """(kind, target key, via) for an absolute href: exact, near or indirect."""
    key = exact_key(absolute)
    if key in exact:
        return "exact", key, "href"
    try:
        values = [v for _, v in parse_qsl(urlsplit(absolute).query)
                  if v.lower().startswith(("http://", "https://", "//"))]
    except ValueError:
        values = []
    nested = sorted(k for v in values if (k := _nested_key(v)) in exact)
    if nested:
        return "exact", nested[0], "query_parameter"
    if key is not None and _loose_parts(key) in loose:
        return "near", loose[_loose_parts(key)], "href"
    return None


def _resolve(base: str, href: str) -> str:
    """urljoin, keeping an empty query that urljoin would drop: "?" names another resource."""
    absolute = urljoin(base, href)
    wanted = "?" in href.split("#", 1)[0]
    head, hash_mark, fragment = absolute.partition("#")
    if wanted and "?" not in head:
        absolute = head + "?" + hash_mark + fragment
    return absolute


def _parse_worker(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Runs in the child process: build the tree and read the exact target links."""
    import html5lib

    parser = html5lib.HTMLParser(tree=html5lib.getTreeBuilder("etree"), namespaceHTMLElements=False)
    if "document_b64" in payload:
        # Bytes, so html5lib applies the BOM, the transport encoding and <meta charset>.
        root = parser.parse(base64.b64decode(payload["document_b64"]), scripting=False,
                            transport_encoding=payload.get("transport_encoding"),
                            default_encoding=payload["default_encoding"], useChardet=False)
    else:
        root = parser.parse(payload["document_text"], scripting=False)
    elements = [element for element in root.iter() if isinstance(element.tag, str)]
    parent = {child: element for element in elements for child in element}
    depth = {root: 0}
    for element in elements:  # document order: a parent is always seen before its children
        if element is not root:
            depth[element] = depth[parent[element]] + 1
            if depth[element] > MAX_DEPTH:
                return {"status": "input_too_deep"}
    page, base_href = _page_metadata(root, elements)
    structure = None
    if payload.get("candidate"):
        structure = _Structure(root, elements, parent)
        page["candidate"] = structure.page
    base = payload["page_url"]
    if base_href:
        try:
            base = urljoin(base, base_href)
        except ValueError:  # a browser falls back to the document URL
            base = payload["page_url"]
    exact = set(payload["exact"])
    loose = {tuple(pair): key for key, pair in payload["loose"]}
    occurrences: list[dict[str, Any]] = []
    occurrence_anchors: list[Any] = []  # parallel to occurrences: read only by the opt-in provenance below
    near: list[dict[str, Any]] = []
    matches = anchors = 0
    for anchor in root.iter("a"):
        href = anchor.get("href")
        if href is None:
            continue
        anchors += 1
        try:
            absolute = _resolve(base, _clean(href))
        except ValueError:
            continue
        found = _match(absolute, exact, loose)
        if found is None:
            continue
        if found[0] == "exact":
            matches += 1
        if len(near if found[0] == "near" else occurrences) >= MAX_OCCURRENCES:
            continue  # counted, not located: past the cap nothing is read
        chain = []
        node = anchor
        while node in parent:
            node = parent[node]
            chain.append(node)
        chain.reverse()
        location = _location(chain, anchor, found[1], found[2], "#" in href)
        if structure is not None:
            location["candidate"] = structure.occurrence(chain, anchor)
        if found[0] == "near":
            own = exact_key(absolute) or ""
            near.append({"target": found[1], "differences": _differences(own, found[1]),
                         "nearest_roles": location["nearest_roles"]})
        else:
            occurrences.append(location)
            occurrence_anchors.append(anchor)
    return _with_provenance(payload, {"status": "found" if occurrences else "absent", "occurrences": occurrences,
                                      "matches": matches, "near_matches": near, "anchors_seen": anchors, "page": page},
                            (parser, root, elements, parent, base, occurrence_anchors))


# ---- the opt-in whole-capture DOM record (extract_dom_provenance; contract C1-DOM v2, section 2.1) ------------

def _with_provenance(payload: Mapping[str, Any], result: dict[str, Any], parse: tuple[Any, ...]) -> dict[str, Any]:
    """The worker's result as built, plus one key only when the payload asks for provenance."""
    if "provenance" in payload:
        result["dom_provenance"] = _dom_provenance(payload, *parse)
    return result


def _chain(anchor: Any, parent: Mapping[Any, Any]) -> list[Any]:
    chain, node = [], anchor
    while node in parent:
        node = parent[node]
        chain.append(node)
    chain.reverse()
    return chain


def _under(host: str | None, subject: str) -> bool:
    return host is not None and (host == subject or host.endswith("." + subject))


def _absolute_host(absolute: str) -> str | None:
    try:
        raw_host = urlsplit(absolute).hostname
    except ValueError:
        return None
    return _canonical_host(raw_host) if raw_host else None


def _nested_subject(absolute: str, subject: str) -> str | None:
    """The first query value (a redirect wrapper's) whose key has the subject's host, as _match reads values."""
    try:
        values = [v for _, v in parse_qsl(urlsplit(absolute).query)
                  if v.lower().startswith(("http://", "https://", "//"))]
    except ValueError:
        return None
    return next((k for v in values if (k := _nested_key(v)) and _under(_absolute_host(k), subject)), None)


_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"


def _anchor_href(element: Any) -> tuple[str | None, bool]:
    """(href or xlink:href, foreign) of an element whose local name is a, in any namespace; (None, False) else."""
    if element.tag.rsplit("}", 1)[-1] != "a":
        return None, False
    href = element.get("href")
    return (href if href is not None else element.get(_XLINK_HREF)), element.tag != "a"


def _raw_host(absolute: str) -> str | None:
    try:
        return urlsplit(absolute).hostname
    except ValueError:
        return None


_SPECIAL_AUTHORITY = re.compile(r"(?i)https?:[/\\]*([^/\\?#]*)")


def _special_host(href: str) -> str | None:
    """Rule (b) of section 10.11: the first authority of an http(s) href read as the WHATWG parser reads a special
    scheme (any number of slashes or backslashes after the scheme, or none), without userinfo or port."""
    match = _SPECIAL_AUTHORITY.match(_clean(href))
    if match is None:
        return None
    host = match.group(1).rsplit("@", 1)[-1]
    host = host.split("]", 1)[0] + "]" if host.startswith("[") else host.split(":", 1)[0]
    return host.lower() or None


def _host_forms(raw: str) -> tuple[list[str], bool]:
    """A host as a browser may normalize it (sections 10.10 and 10.11 rule a): percent-decoded, then the IDNA codec's
    mapping, and NFKC with casefold, alone and then IDNA-mapped; and whether the IDNA mapping failed."""
    text = unquote(raw)
    forms, failed = [], False
    folded = unicodedata.normalize("NFKC", text).casefold()
    for value in (text, folded):
        try:
            forms.append(value.encode("idna").decode("ascii").lower())
        except UnicodeError:
            failed = failed or value is text
    return [*forms, folded], failed


def _subject_anchor(href: str, base: str, subject: str) -> dict[str, Any] | None:
    """One anchor's subject reading: exact, unreadable or indirect, or None when it is not a subject anchor
    (contract C1-DOM v2.1, sections 10.7, 10.10 and 10.11). Its hosts are the resolved URL's and the first authority
    of an http(s) href in any slash form; a host that normalizes under the subject but that the extractor's own
    resolution cannot read as an exact link is unreadable; so is an href naming the subject whose host cannot be
    normalized. A host that normalizes outside the subject is not counted. Approximate by design (section 10.11)."""
    try:
        absolute = _resolve(base, _clean(href))
    except ValueError:
        unresolved = subject in href.lower()
        return {"kind": "unreadable", "key": None, "reason": "an href that does not resolve"} if unresolved else None
    raw = _raw_host(absolute)
    found = [_host_forms(h) for h in dict.fromkeys(h for h in (raw, _special_host(href)) if h)]
    if any(_under(form.rstrip("."), subject) for forms, _failed in found for form in forms):
        host = _absolute_host(absolute) if raw else None
        if host is None or "%" in raw or not _under(host.rstrip("."), subject):
            return {"kind": "unreadable", "key": None, "reason": "a subject host the extractor cannot read"}
        key = exact_key(absolute)
        why = "a trailing dot" if host.endswith(".") else (
            target_safety(absolute) or (None if key else "a URL that cannot be compared"))
        if why:
            return {"kind": "unreadable", "key": None, "reason": why}
        return {"kind": "exact", "key": key, "reason": None, "url": absolute}
    if any(failed for _forms, failed in found) and subject in href.lower():
        return {"kind": "unreadable", "key": None, "reason": "a host that cannot be normalized"}
    nested = _nested_subject(absolute, subject)
    return {"kind": "indirect", "key": nested, "reason": None} if nested else None


def _base_record(payload: Mapping[str, Any], elements: list[Any], preorder: Mapping[Any, int],
                 base: str) -> dict[str, Any]:
    """The <base> elements, the one _page_metadata reads (the first with an href), and the URL links resolve
    against; fallback when urljoin raised and the document URL was used."""
    bases = [e for e in elements if e.tag == "base"]
    used = next((e for e in bases if e.get("href")), None)
    href = used.get("href").strip(_C0_OR_SPACE) if used is not None else None
    fallback = False
    if href:
        try:
            urljoin(payload["page_url"], href)
        except ValueError:
            fallback = True
    return {"count": len(bases), "href": href, "preorder": preorder[used] if used is not None else None,
            "used": base, "fallback": fallback}


def _dom_provenance(payload: Mapping[str, Any], parser: Any, root: Any, elements: list[Any],
                    parent: Mapping[Any, Any], base: str, occurrence_anchors: list[Any]) -> dict[str, Any]:
    """The DOM record of one parse: preorder positions in `elements`, the occurrences' anchors, and every subject
    anchor classified, with each exact subject anchor of another key located as an additional occurrence."""
    import html5lib

    subject, cap = payload["provenance"]["subject"], payload["provenance"]["cap"]
    exact = set(payload["exact"])
    preorder = {element: index for index, element in enumerate(elements)}
    occurrence_of = {id(anchor): index for index, anchor in enumerate(occurrence_anchors)}
    anchors: list[dict[str, Any]] = []
    additional: list[dict[str, Any]] = []
    additional_preorder: list[int] = []
    total = additional_matches = 0
    for anchor in elements:  # every local name a, in any namespace (HTML, SVG, MathML), with href or xlink:href
        href, foreign = _anchor_href(anchor)
        found = _subject_anchor(href, base, subject) if href is not None else None
        if found is None:
            continue
        if foreign:  # the extractor reads HTML anchors only: a foreign subject anchor is never read
            found = {"kind": "unreadable", "key": None, "reason": "an anchor in a foreign namespace"}
        total += 1
        extra = None
        if found["kind"] == "exact" and found["key"] not in exact:
            additional_matches += 1
            if len(additional) < MAX_OCCURRENCES:
                extra = len(additional)
                additional.append(_location(_chain(anchor, parent), anchor, found["key"], "href", "#" in href))
                additional_preorder.append(preorder[anchor])
        if total <= cap:
            anchors.append({"preorder": preorder[anchor], **found, "occurrence": occurrence_of.get(id(anchor)),
                            "additional": extra})
    return {"version": DOM_PROVENANCE_VERSION, "html5lib": html5lib.__version__,
            "encoding": parser.documentEncoding, "elements": len(elements),
            "base": _base_record(payload, elements, preorder, base),
            "occurrence_preorder": [preorder[anchor] for anchor in occurrence_anchors],
            "subject_anchors": anchors, "subject_anchors_total": total, "subject_anchors_capped": total > cap,
            "additional_occurrences": additional, "additional_preorder": additional_preorder,
            "additional_matches": additional_matches}


def _limits(memory_limit: int, cpu_seconds: int) -> None:  # pragma: no cover - runs in the child
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))


def _process_backend() -> Any:
    """Load the trusted sibling even in an isolated, script-mode Python child."""
    name = "_bp_parser_process"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _MODULE.with_name("_parser_process.py"))
        if spec is None or spec.loader is None:
            raise EvidenceError("contained parser backend unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
    return sys.modules[name]


def parser_backend_capability() -> dict[str, Any]:
    """Private admission evidence; each Windows launch still proves exact containment."""
    return _process_backend().capability()


def _worker_argv(time_limit: float, memory_limit: int) -> list[str]:
    worker = "--worker-windows" if _process_backend().selected_backend() == "windows-job" else "--worker"
    return [sys.executable, "-I", str(_MODULE), worker, str(memory_limit), str(int(time_limit) + 1)]


def _parse_isolated(payload: Mapping[str, Any], time_limit: float, memory_limit: int) -> dict[str, Any]:
    def spawn(argv: Any, **arguments: Any) -> Any:
        policy = arguments.pop("_parser_policy")
        return _process_backend().spawn(argv, arguments, **policy)

    return _parse_owned(payload, time_limit, memory_limit, spawn=spawn, release=lambda _proc: None)


def _parse_owned(payload: Mapping[str, Any], time_limit: float, memory_limit: int, *,
                 spawn: Any, release: Any) -> dict[str, Any]:
    """_parse_isolated for a caller that owns its parser children (live donor reads, contract 11.1): the child is
    created by spawn(argv, **popen_arguments), which returns the subprocess.Popen it made or None when its owner is
    closed (then nothing is started), and is always waited for here and handed back through release(proc). The
    owner may kill the child at any time: that reads as a signal limit, as with _parse_isolated."""
    backend = _process_backend()
    started = backend.monotonic()
    try:
        backend.validate_bounds(time_limit, memory_limit)
        selected = backend.selected_backend()
        proc = spawn(_worker_argv(time_limit, memory_limit), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE, env={},
                     _parser_policy={"backend": selected, "memory_limit": memory_limit,
                                     "cpu_seconds": int(time_limit) + 1, "time_limit": time_limit,
                                     "deadline": started + time_limit})
    except backend.ParserBackendError as exc:
        error = EvidenceError(str(exc))
        error._parser_cleanup_confirmed = exc.cleanup_confirmed
        raise error from exc
    if proc is None:
        return {"status": "input_too_complex", "limit": "cancelled"}
    try:
        try:
            encoded = json.dumps(payload).encode("utf-8")
            remaining = time_limit - (backend.monotonic() - started)
            if remaining <= 0:
                return {"status": "input_too_complex", "limit": "time"}
            stdout, _ = proc.communicate(encoded, timeout=remaining)
            if backend.monotonic() >= started + time_limit:
                return {"status": "input_too_complex", "limit": "time"}
        except subprocess.TimeoutExpired:
            return {"status": "input_too_complex", "limit": "time"}
        except Exception as exc:
            if isinstance(proc, backend.JobProcess) and proc.termination_reason is not None:
                return {"status": "input_too_complex", "limit": proc.termination_reason}
            raise EvidenceError("contained parser exchange failed") from exc
    finally:
        if not backend.finish(proc):
            error = EvidenceError("parser cleanup unconfirmed")
            error._parser_cleanup_confirmed = False
            raise error
        release(proc)
    if isinstance(proc, backend.JobProcess) and proc.termination_reason is not None:
        return {"status": "input_too_complex", "limit": proc.termination_reason}
    return _worker_result(proc.returncode, stdout, posix_signals=selected == "posix-resource")


def _worker_result(returncode: int, stdout: bytes, *, posix_signals: bool = True) -> dict[str, Any]:
    if posix_signals and returncode < 0:
        return {"status": "input_too_complex", "limit": "signal"}
    try:
        result = json.loads(stdout.decode("utf-8"))
    except ValueError:
        result = None
    if returncode == 0 and isinstance(result, dict):
        return result
    if isinstance(result, dict) and result.get("status") == "input_too_complex":
        return result
    # Only the exception type is reported: a message can quote author text from the page.
    kind = result.get("error") if isinstance(result, dict) else None
    raise EvidenceError(f"content parser failed with exit {returncode}: {kind or 'no output'}")


def _worker_main(memory_limit: int, cpu_seconds: int, *, windows_job: bool = False) -> int:  # pragma: no cover
    if windows_job:
        # No JSON or untrusted stdin body is read before membership/limits acknowledgement.
        try:
            _process_backend().child_admission(memory_limit, sys.stdin.buffer, sys.stdout.buffer)
        except Exception:
            os.write(1, b'{"error":"ParserAdmissionError"}')
            return 4
    else:
        _limits(memory_limit, cpu_seconds)
    # Encoded before parsing, so a refusal can still be written once memory runs out.
    refusals = {kind: json.dumps({"status": "input_too_complex", "limit": kind}).encode("utf-8")
                for kind in ("memory", "recursion")}
    try:
        output = json.dumps(_parse_worker(json.loads(sys.stdin.buffer.read().decode("utf-8")))).encode("utf-8")
    except MemoryError:
        os.write(1, refusals["memory"])
        return 3
    except RecursionError:
        os.write(1, refusals["recursion"])
        return 3
    except Exception as error:  # noqa: BLE001 - reported by type only, then raised by the parent
        os.write(1, json.dumps({"error": type(error).__name__}).encode("utf-8"))
        return 4
    view = memoryview(output)
    while view:
        view = view[os.write(1, view):]
    return 0


def extract_link_evidence(
    document: bytes | str, page_url: str, target_urls: Sequence[str],
    *, final_url: str | None = None, max_bytes: int = MAX_INPUT_BYTES,
    transport_encoding: str | None = None, default_encoding: str = "utf-8",
    time_limit: float = PARSE_TIME_LIMIT_S, memory_limit: int = PARSE_MEMORY_LIMIT_BYTES,
    candidate: bool = False,
) -> dict[str, Any]:
    """Location evidence of each target backlink on one local HTML document.

    page_url is the URL the document was requested as and final_url the URL it
    was served from after redirects, when they differ; relative links resolve
    against final_url (or a <base>). Excluded targets are named only by reason,
    since the URL itself may hold a secret. Bytes are decoded by html5lib from
    the BOM, transport_encoding (the Content-Type charset, when known) or
    <meta charset>, and default_encoding only when none of them says (html5lib's
    own windows-1252 fallback and charset guessing are not used); a str is
    taken as already decoded. candidate=True also records the features of the candidate rules
    (CANDIDATE_RULES); categorize reads them only with candidate=True.
    """
    raw = document.encode("utf-8", "replace") if isinstance(document, str) else document
    if len(raw) > max_bytes:
        return {"version": EVIDENCE_VERSION, "status": "input_too_large", "bytes": len(raw)}
    require_html5lib()
    reasons = [target_safety(url) or (None if exact_key(url) else "a URL that cannot be compared")
               for url in target_urls]
    exact = sorted({exact_key(url) or "" for url, why in zip(target_urls, reasons) if why is None})
    excluded = sorted(why for why in reasons if why)
    if not exact:
        return {"version": EVIDENCE_VERSION, "status": "excluded_pending_review", "excluded": excluded}
    payload: dict[str, Any] = {"page_url": final_url or page_url, "exact": exact,
                               "loose": [[key, list(_loose_parts(key))] for key in exact]}
    if candidate:
        payload["candidate"] = True
    if isinstance(document, str):
        payload["document_text"] = document
    else:
        payload["document_b64"] = base64.b64encode(document).decode("ascii")
        payload["transport_encoding"] = transport_encoding
        payload["default_encoding"] = default_encoding
    result = _parse_isolated(payload, time_limit, memory_limit)
    if result["status"] not in {"found", "absent"}:
        return {"version": EVIDENCE_VERSION, **result, "excluded": excluded}
    evidence = {
        "version": EVIDENCE_VERSION,
        **result,
        "truncated": result["matches"] > len(result["occurrences"]),
        "excluded": excluded,
        "page_redirected": final_url is not None and exact_key(final_url) != exact_key(page_url),
    }
    if candidate:
        evidence["candidate"] = CANDIDATE_RULES
    return evidence


def extract_dom_provenance(
    document: bytes, page_url: str, target_urls: Sequence[str], *, subject: str, final_url: str | None = None,
    transport_encoding: str | None = None, default_encoding: str = "utf-8", max_bytes: int = MAX_INPUT_BYTES,
    time_limit: float = PARSE_TIME_LIMIT_S, memory_limit: int = PARSE_MEMORY_LIMIT_BYTES,
    runner: Any = None,
) -> dict[str, Any]:
    """Internal, opt-in (contract C1-DOM v2, section 2.1): what extract_link_evidence returns for the same bytes and
    targets (candidate rules off), plus "dom_provenance" when the parse found or did not find the targets. Bytes only.
    runner defaults to _parse_isolated, looked up when called. With no usable target the document is still parsed
    (an empty target set, status absent): the subject anchors are the record's purpose; extract_link_evidence would
    not parse at all and says excluded_pending_review."""
    if not isinstance(document, bytes):
        raise TypeError("extract_dom_provenance takes the document's bytes")
    canonical = _canonical_host(subject)
    if canonical is None:
        raise ValueError("a subject host that IDNA remaps has no provenance")
    if len(document) > max_bytes:
        return {"version": EVIDENCE_VERSION, "status": "input_too_large", "bytes": len(document)}
    require_html5lib()
    reasons = [target_safety(url) or (None if exact_key(url) else "a URL that cannot be compared")
               for url in target_urls]
    exact = sorted({exact_key(url) or "" for url, why in zip(target_urls, reasons) if why is None})
    excluded = sorted(why for why in reasons if why)
    payload: dict[str, Any] = {"page_url": final_url or page_url, "exact": exact,
                               "loose": [[key, list(_loose_parts(key))] for key in exact],
                               "document_b64": base64.b64encode(document).decode("ascii"),
                               "transport_encoding": transport_encoding, "default_encoding": default_encoding,
                               "provenance": {"subject": canonical.rstrip("."), "cap": MAX_SUBJECT_ANCHORS}}
    result = dict((runner or _parse_isolated)(payload, time_limit, memory_limit))
    if result.get("status") not in {"found", "absent"}:
        return {"version": EVIDENCE_VERSION, **result, "excluded": excluded}
    provenance = result.pop("dom_provenance", None)
    return {"version": EVIDENCE_VERSION, **result, "truncated": result["matches"] > len(result["occurrences"]),
            "excluded": excluded,
            "page_redirected": final_url is not None and exact_key(final_url) != exact_key(page_url),
            "dom_provenance": provenance}


# ---- encoding: html5lib 1.1's decision for a document's first bytes (from tools/stream_packet.py, f3ec21b) ----

PRESCAN_BYTES = 1024


def decide_encoding(prefix: bytes, transport_encoding: str | None, default_encoding: str) -> tuple[str, str, int]:
    """(webencodings name, source, BOM length) for a document starting with `prefix`, as html5lib 1.1 decides it
    with useChardet=False: BOM, transport encoding, meta prescan of the first 1,024 bytes, default."""
    from html5lib._inputstream import EncodingParser, HTMLBinaryInputStream, lookupEncoding

    boms = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16le"), (codecs.BOM_UTF16_BE, "utf-16be"))
    stream = HTMLBinaryInputStream(prefix[:PRESCAN_BYTES], transport_encoding=transport_encoding,
                                   default_encoding=default_encoding, useChardet=False)
    name = stream.charEncoding[0].name
    for bom, label in boms:
        if prefix.startswith(bom) and lookupEncoding(label).name == name:
            return name, "bom", len(bom)
    if lookupEncoding(transport_encoding) is not None and lookupEncoding(transport_encoding).name == name:
        return name, "transport", 0
    meta = EncodingParser(prefix[:PRESCAN_BYTES]).getEncoding()
    if meta is not None:
        meta = lookupEncoding("utf-8") if meta.name in ("utf-16be", "utf-16le") else meta
        if meta.name == name:
            return name, "meta", 0
    return name, "default", 0


# ---- categorization: a closed, separately auditable rule table -------------

def _reading(occurrence: Mapping[str, Any]) -> str:
    """One occurrence's location: its nearest role, or a reason it has none."""
    if occurrence.get("via") != "href":
        return "indirect"
    if occurrence.get("context"):
        return occurrence["context"][0]
    roles = occurrence.get("nearest_roles") or []
    if len(roles) > 1:
        return "conflicting_container"
    role = roles[0] if roles else "unlocated"
    if _listing_text(occurrence):
        role = "listing"  # classification rules: a listing card's description is the listing, unless the page is an article
    if role in ("listing", "profile", "answer"):
        enclosing = {"comment", "widget"} & set(occurrence.get("outer_roles") or [])
        if len(enclosing) > 1:
            return "conflicting_container"
        if enclosing:
            return enclosing.pop()  # a card or answer inside a comment or a widget is that comment or widget
    return role


def _page_readings(evidence: Mapping[str, Any], page_type_source: str | None) -> set[str]:
    """Every reading a page-level signal supports: an exact reviewed page type or a JSON-LD type."""
    values = [value.strip() for value in (page_type_source or "").split(",")]
    readings = {PAGE_TYPE_READINGS[value] for value in values if value in PAGE_TYPE_READINGS}
    schema = (evidence.get("page") or {}).get("schema_types") or []
    return readings | {_SCHEMA_READING[name] for name in schema if name in _SCHEMA_READING}


def _listing_text(occurrence: Mapping[str, Any]) -> bool:
    """Editorial text whose enclosing card is an Organization item: a listing's description or an article."""
    card = occurrence.get("card") or {}
    return occurrence.get("nearest_roles") == ["editorial"] and _ITEM_ROLE.get(card.get("type") or "") == "listing"


def _directory_context(occurrences: Sequence[Mapping[str, Any]]) -> bool:
    """Every occurrence sits in an Organization card repeated beside cards of its type: a business listing."""
    return all(_ITEM_ROLE.get((o.get("card") or {}).get("type") or "") == "listing"
               and o["card"].get("repeated", 0) >= 2 for o in occurrences)


def _place_bound(evidence: Mapping[str, Any], occurrences: Sequence[Mapping[str, Any]]) -> bool:
    page = evidence.get("page") or {}
    return bool(any((o.get("card") or {}).get("place_bound") for o in occurrences)
                or "localbusiness" in (page.get("schema_types") or []) + (page.get("schema_entity_types") or [])
                or page.get("address_country_present"))


def _candidate_reading(occurrence: Mapping[str, Any]) -> str:
    """The location under the candidate rules: an unlocated link in a text record is a user record."""
    reading = _reading(occurrence)
    found = occurrence.get("candidate") or {}
    if reading == "unlocated" and found.get("text_record") and found.get("running_text") and not found.get("header"):
        return "user_record"
    return reading


def _user_record(evidence: Mapping[str, Any], discussion_page: bool) -> dict[str, Any]:
    basis = ["location:user_record"]
    if discussion_page:
        return {"hypothesis": "crowd", "basis": [*basis, "page:discussion_stated"], "conflicts": []}
    if _DISCUSSION_SCHEMA & set((evidence.get("page") or {}).get("schema_types") or []):
        return {"hypothesis": "crowd", "basis": [*basis, "page:discussion_schema"], "conflicts": []}
    return {"hypothesis": "unknown", "basis": [*basis, "uncorroborated"], "conflicts": []}


def _no_page_signal(evidence: Mapping[str, Any], page_type_source: str | None) -> bool:
    """No vendor page type and no schema.org type of any kind, mapped or not: only then may the DOM corroborate."""
    page = evidence.get("page") or {}
    return not (page_type_source or "").strip() and not (
        page.get("schema_types") or page.get("schema_entity_types") or page.get("itemtypes")
        or page.get("schema_other_types"))


def _dom_article(evidence: Mapping[str, Any], occurrences: Sequence[Mapping[str, Any]]) -> bool:
    """dom_single_article holds for every occurrence (see CANDIDATE_RULES)."""
    page = (evidence.get("page") or {}).get("candidate") or {}
    if page.get("editorial_containers") != 1:
        return False
    return all((o.get("candidate") or {}).get("in_single_article") and (o.get("candidate") or {}).get("running_text")
               and ((o.get("candidate") or {}).get("editorial_chars") or 0) >= ARTICLE_BODY_MIN
               and not {"comment", "widget"} & set(o.get("outer_roles") or []) for o in occurrences)


def _corroborated(reading: str, occurrences: Sequence[Mapping[str, Any]], page: set[str],
                  evidence: Mapping[str, Any], dom_rule: bool = False) -> dict[str, Any]:
    basis = [f"location:{reading}"]
    # A card's own properties may sit in any markup of the card; any other link needs a clean path.
    scoped = reading in ("listing", "profile")
    if any(o.get("unlabelled_regions_between") and not (scoped and o.get("item_property")) for o in occurrences):
        return {"hypothesis": "unknown", "basis": [*basis, "unlabelled_region_between"], "conflicts": []}
    if reading == "listing" and page == {"editorial"} and all(map(_listing_text, occurrences)):
        reading, basis = "editorial", ["location:editorial"]  # an article page: the card wraps the article
    support = ["page:corroborated"] if page else []
    # Repeated business cards are a business directory: a submit or, bound to the target
    # market, a regional directory (classification rules). Without that binding it never becomes submits.
    directory = reading == "listing" and _directory_context(occurrences)
    if directory:
        page, support = page | {"listing"}, [*support, "context:repeated_cards"]
    if page == {reading}:
        if reading == "listing" and (directory or _place_bound(evidence, occurrences)):
            return {"hypothesis": "unknown", "basis": [*basis, *support, "market_binding_required"],
                    "conflicts": ["regional_directory", "submits"]}
        return {"hypothesis": _HYPOTHESIS[reading], "basis": [*basis, *support], "conflicts": []}
    if page:
        return {"hypothesis": "unknown", "basis": [*basis, "page_signals_disagree"], "conflicts": sorted(page)}
    if dom_rule and reading == "editorial" and _dom_article(evidence, occurrences):
        return {"hypothesis": "articles", "basis": [*basis, "page:dom_single_article"], "conflicts": []}
    return {"hypothesis": "unknown", "basis": [*basis, "uncorroborated"], "conflicts": []}


def _answer(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """An Answer or Question item is crowd on a page that declares QAPage and not FAQPage."""
    page = evidence.get("page") or {}
    declared = _QA_PAGES & set((page.get("schema_types") or []) + (page.get("itemtypes") or []))
    if declared == {"qapage"}:
        return {"hypothesis": "crowd", "basis": ["location:answer", "page:qa"], "conflicts": []}
    reason = "page_signals_disagree" if "faqpage" in declared else "uncorroborated"
    return {"hypothesis": "unknown", "basis": ["location:answer", reason], "conflicts": sorted(declared)}


def categorize(evidence: Mapping[str, Any], *, page_type_source: str | None = None,
               candidate: bool = False, discussion_page: bool = False) -> dict[str, Any]:
    """A hypothesis from location evidence of the exact target link.

    Near matches never count. comment -> crowd. editorial -> articles, listing
    or profile -> submits, each only when page-level signals support that
    reading and no other, and no unlabelled region sits between the link and
    its labelled container. widget, sidebar, footer or nav -> unknown, recorded
    as outside the editorial body. A link inside noscript or template is
    unknown. An <article> ancestor is never a role. Occurrences in different
    regions, a container declaring two roles, more occurrences than were read,
    indirect or absent links give unknown.

    Items (see _ITEM_ROLE; only when nobody's property, not page-wide, and
    outside editorial text): an Answer or Question is crowd only on a QAPage
    that is no FAQPage. An Organization, LocalBusiness or Person is a card. A
    card or answer inside a comment is the comment, inside a widget the
    widget. Editorial text inside an Organization card is the card's listing
    text (classification rules), unless page signals say article: then the card wraps it.
    A link that is a declared microdata property of its card needs no clean
    path through the card's markup. Regional directories need classification rules market
    binding, which this layer never does: repeated Organization cards (a
    business directory) and a corroborated listing with place markup stay
    unknown with market_binding_required rather than guessing submits.

    candidate=True applies CANDIDATE_RULES to evidence recorded with them; any other evidence is read as
    without the flag. discussion_page is the caller's page-level statement that the page is a discussion;
    only a candidate user record reads it.
    """
    status = evidence.get("status")
    if status != "found":
        basis = [f"status:{status}"] + (["near_matches_only"] if evidence.get("near_matches") else [])
        return {"hypothesis": "unknown", "basis": basis, "conflicts": []}
    if evidence.get("truncated"):
        return {"hypothesis": "unknown", "basis": ["occurrences_truncated"], "conflicts": []}
    occurrences = evidence.get("occurrences", [])
    candidate = candidate and evidence.get("candidate") == CANDIDATE_RULES
    distinct = sorted({(_candidate_reading if candidate else _reading)(o) for o in occurrences})
    if len(distinct) > 1:
        return {"hypothesis": "unknown", "basis": ["occurrences_disagree"], "conflicts": distinct}
    reading = distinct[0]
    if reading == "user_record":
        return _user_record(evidence, discussion_page)
    if reading == "comment":
        return {"hypothesis": "crowd", "basis": ["location:comment"], "conflicts": []}
    if reading == "answer":
        return _answer(evidence)
    if reading in _HYPOTHESIS:
        dom_rule = candidate and _no_page_signal(evidence, page_type_source)
        return _corroborated(reading, occurrences, _page_readings(evidence, page_type_source), evidence, dom_rule)
    basis = ["location:outside_editorial"] if reading == "widget" else [f"location:{reading}"]
    return {"hypothesis": "unknown", "basis": basis, "conflicts": []}


def main(argv: Iterable[str] | None = None) -> int:
    """Offline only: python tools/content_evidence.py [--transport-encoding CHARSET]
    PAGE.html PAGE_URL TARGET_URL [...]."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 3 and args[0] in ("--worker", "--worker-windows"):
        return _worker_main(int(args[1]), int(args[2]), windows_job=args[0] == "--worker-windows")
    encoding = None
    if args[:1] == ["--transport-encoding"] and len(args) > 1:
        encoding, args = args[1], args[2:]
    if len(args) < 3:
        print(main.__doc__, file=sys.stderr)
        return 1
    with open(args[0], "rb") as handle:
        evidence = extract_link_evidence(handle.read(), args[1], args[2:], transport_encoding=encoding)
    print(json.dumps({"evidence": evidence, "hypothesis": categorize(evidence)}, ensure_ascii=False, indent=1))
    return 0


# Initialize the trusted sibling under Python's module import lock, before two
# parser threads can race its private class/state initialization. No capability
# probe or optional HTML dependency is imported at module load.
_process_backend()


if __name__ == "__main__":
    raise SystemExit(main())
