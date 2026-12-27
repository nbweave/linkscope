"""Source-bound HOST inference policy; no transport, scoring or model execution.

Families are candidate context, never automatic labels or ownership proof. A
retained link-network offer repeated with a distinctive path on three donor
roots permits a host to make a review-required inference. Ordinary syndication,
shared software, spam and DR do not satisfy that admission rule.
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import hashlib
import ipaddress
import json
import re
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit


def _digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


POLICY_ID = "vendor-host-evidence-v3"
_GENERIC_PATH_WORDS = frozenset({
    "article", "articles", "blog", "blogs", "category", "categories", "content",
    "default", "directory", "html", "index", "listing", "news", "page", "pages",
    "php", "post", "posts", "profile", "search", "tag", "tags", "thread", "topic",
})
_NETWORK_PATTERN = r"\b(?:private blog network|pbn backlinks?|our (?:private )?network of (?:sites|blogs))\b"
_OFFER_PATTERN = r"\b(?:buy|order|purchase|sell|for sale|paid)\b"
_LINK_PATTERN = r"\b(?:backlinks?|link placements?|dofollow links?)\b"
_REFERENCE_PRODUCT_PATTERN = r"(?:books?|e-?books?|textbooks?|manuals?|courses?|tutorials?|lessons?|guides?|(?:reference|training) materials?)"
_NEGATIVE_PATTERN = (
    r"\b(?:never|not|don't|do not|avoid|against|warn(?:s|ed|ing)?|"
    r"critic(?:ism|ize|izes|ised|ized)|risk(?:s|y)?|"
    r"discuss(?:es|ed|ing|ion)?|explain(?:s|ed|ing)?|research|study|studies|"
    r"history of|guide to|what is|what are|definition|example|quotes?|quoted|"
    r"advertisement|advertising|sponsored ad|article (?:about|on)|"
    r"editorial (?:about|on|warns|discusses)|"
    r"(?:buy|order|purchase|sell|for sale|paid)\s+"
    r"(?:(?:a|an|the|our|this|these|your|new|complete|digital|printed|reference|training)\s+){0,3}"
    + _REFERENCE_PRODUCT_PATTERN + r"|"
    + _REFERENCE_PRODUCT_PATTERN + r"\s+(?:about|on|covering|teaching|describing|detailing|exploring|examining|for sale))\b"
)
_URL_LINK_PATTERN = r"\b(?:backlinks?|link building|link placements?|dofollow links?)\b"
_URL_PURCHASE_PATTERN = r"\b(?:buy(?:ing)?|bought|purchas(?:e|ed|ing)|order(?:ed|ing)?|paid|sell(?:ing)?)\b"
_URL_USE_PATTERN = r"\b(?:i|we)\s+(?:tried|used|use)\b"
_URL_SERVICE_PATTERN = r"\b(?:affordable|service|services|provider|package|packages|placements)\b"
_URL_CONTRARY_PATTERN = (
    r"\b(?:avoid|never|not|dont|don't|against|warn\w*|risk\w*|regret\w*|"
    r"books?|ebooks?|textbooks?|manuals?|courses?|tutorials?|guides?|lessons?|"
    r"reference|research|studies|study|definition|editorial|quoted?|"
    r"advertisement|sponsored ad|syndicat\w*|reprint\w*|republished|copied from)\b"
)
_PLACEMENT_PREDICATE_PATTERN = (
    r"(?:(?:is|are|was|were|isn't|aren't|wasn't|weren't|"
    r"(?:has|have|had)\s+(?:not\s+)?been)\s+(?:(?:not|never)\s+)?"
    r"(?:(?:already|currently|directly|only|just|merely|actually)\s+)?"
    r"(?:(?:placed|located|posted|embedded|displayed|inserted|included|"
    r"published|listed|added|rendered|shown|positioned)\s+)?|"
    r"(?:(?:do|does|did)\s+(?:not\s+)?)(?:sit|appear)\s+|"
    r"(?:sits?|appears?)\s+)"
)
_PLACEMENT_MODIFIER_PATTERN = (
    r"(?:(?:a|an|the|this|that|user|visitor|reader|member|author|guest|"
    r"affiliate|sponsored|[a-z]+['\u2019]s)\s+){0,4}"
)
_PLACEMENT_SOURCE_SUBJECT_PATTERN = (
    r"(?:(?:this|that|it)|(?:(?:the|this|that|a|an)\s+)?"
    r"(?:(?:syndicated|reprinted|republished|copied|affiliate|service|commercial)\s+){0,4}"
    r"(?:pages?|articles?|content|text|publications?|promotions?|advertisements?|reports?))"
)
_PLACEMENT_CONTRARY_PATTERN = (
    r"\b(?:(?P<link_subject>backlinks?|links?|placements?)\s+" + _PLACEMENT_PREDICATE_PATTERN
    + r"(?:(?:in|inside|within|from|on|as|under|beside)\s+)?"
    + _PLACEMENT_MODIFIER_PATTERN
    + r"(?:profiles?|comments?|repl(?:y|ies)|signatures?|widgets?|navigation|"
    r"footers?|advertisements?|ads?|editorial\s+(?:citations?|references?)|"
    r"syndicated|reprinted|republished|copied)|"
    r"(?P<source_subject>" + _PLACEMENT_SOURCE_SUBJECT_PATTERN + r")\s+"
    + _PLACEMENT_PREDICATE_PATTERN
    + _PLACEMENT_MODIFIER_PATTERN
    + r"(?:syndicated|reprinted|republished|copied|"
    r"affiliate advertisement|affiliate promotion))\b"
)
_PLACEMENT_SENTENCE_PATTERN = r"[.!?;\n]"
_PLACEMENT_CLAUSE_PATTERN = r"\b(?:and|but|however|yet)\b"
_PLACEMENT_ELIDED_PATTERN = r"^\s*(?:also\s+)?(?=" + _PLACEMENT_PREDICATE_PATTERN + r")"
_PLACEMENT_OUTER_NEGATION_PATTERN = (
    r"\b(?:not|never|isn't|wasn't)\s+(?:the\s+)?(?:case|true)\b.{0,120}$|"
    r"\b(?:did|do|does|have|has)\s+not\s+"
    r"(?:claim|state|assert|report|confirm)\b.{0,120}$|"
    r"\b(?:didn't|don't|doesn't|haven't|hasn't)\s+"
    r"(?:claim|state|assert|report|confirm)\b.{0,120}$"
)
_PLACEMENT_NEGATED_PREFIX_PATTERN = (
    r"\b(?:no|neither)\s+(?:(?:a|an|the|this|that)\s+)?$|"
    r"\b(?:no|without)\s+(?:retained\s+)?(?:evidence|indication|proof)\b.{0,120}$|"
    + _PLACEMENT_OUTER_NEGATION_PATTERN
)
_PLACEMENT_HYPOTHETICAL_PATTERN = (
    r"\b(?:if|whether|unless|suppose|supposing|hypothetically)\b.{0,120}$"
)
_PLACEMENT_NONASSERTIVE_PATTERN = (
    r"\b(?:discuss\w*|describ\w*|explain\w*|examples?)\b[^,]{0,120}$"
)
_PLACEMENT_NEGATED_PATTERN = r"\b(?:not(?!\s+(?:only|just|merely)\b)|never)\b|n['\u2019]t\b"
_WEAK_PRODUCT_CONTRARY_PATTERN = (
    r"\b(?:warn\w*|risk\w*|references?|books?|e-?books?|textbooks?|manuals?|"
    r"courses?|tutorials?|lessons?|guides?|research|study|studies|history of|"
    r"definition|editorial|discuss\w*|explain\w*|quotes?|quoted|"
    r"advertisement|sponsored ad|"
    r"(?:not|never|avoid|do not|don't|against)\s+(?:\w+\s+){0,3}"
    r"(?:buy\w*|order\w*|purchas\w*|paid|sell\w*|use|using))\b"
)
_CONTEXT_TYPES = (
    "/article", "/article/story", "/article/news_update",
    "/article/tutorial_or_guide", "/article/product_or_brand_review",
    "/article/opinion_piece",
    "/user_generated_content/reviews", "/landing_page/service_page",
    "/core_page/services_page",
)
_CONTEXT_TOPICS = (
    "/internet_and_telecom/web_services/search_engine_optimization_and_marketing",
    "/business_and_industrial/advertising_and_marketing",
)
_PATH_PLACEMENT_SEGMENTS = frozenset({
    "profile", "profiles", "member", "members", "user", "users", "comment",
    "comments", "thread", "threads", "discussion", "advertisement", "sponsored-ad",
})
_NAMING_GENERIC_WORDS = frozenset({
    *_GENERIC_PATH_WORDS, "example", "test", "domain", "publisher", "publishers",
    "network", "business", "global", "online", "marketing", "agency", "service",
    "services", "backlinks", "links", "hosting", "country", "international",
    "seo", "brand", "company", "corporate", "branch", "office", "regional",
    "state", "city", "county", "east", "west", "uae", "com", "net", "org",
    "united", "kingdom", "emirates", "arab", "south", "north", "africa",
    "australia", "guatemala", "kazakhstan", "kazahstan", "belarus", "ukraine",
    "russia", "germany", "canada", "singapore",
})
_ROUTE_SIGNALS = {
    "retained_vendor_offer": ["repeated_distinctive_path", "repeated_link_network_offer"],
    "retained_url_promotion": ["repeated_distinctive_path", "retained_url_link_promotion",
                               "compatible_same_row_page_context"],
    "structural_naming_path": ["generated_naming_variation", "repeated_distinctive_path",
                               "compatible_same_row_page_context"],
}
POLICY = {
    "id": POLICY_ID, "version": 3, "family_semantic_version": 2,
    "new_label_status": "inferred_unverified", "needs_human_review": True,
    "confidence_calibration": "NOT_MEASURED", "deterministic_pbn_score": "preserve",
    "family_min_distinct_roots": 3, "family_max_summaries": 64,
    "family_max_per_donor": 3, "family_max_witnesses": 6,
    "family_max_members": 700, "path_min_chars": 24, "path_max_chars": 200,
    "path_min_distinct_words": 2, "path_generic_words": sorted(_GENERIC_PATH_WORDS),
    "network_pattern": _NETWORK_PATTERN, "offer_pattern": _OFFER_PATTERN,
    "link_pattern": _LINK_PATTERN, "negative_context_pattern": _NEGATIVE_PATTERN,
    "quoted_offer": "abstain_on_quoted_or_quote_ambiguous_network_text",
    "required_signals": ["repeated_distinctive_path", "repeated_link_network_offer"],
    "route_signals": _ROUTE_SIGNALS,
    "url_link_pattern": _URL_LINK_PATTERN, "url_purchase_pattern": _URL_PURCHASE_PATTERN,
    "url_use_pattern": _URL_USE_PATTERN, "url_service_pattern": _URL_SERVICE_PATTERN,
    "url_contrary_pattern": _URL_CONTRARY_PATTERN,
    "placement_contrary_pattern": _PLACEMENT_CONTRARY_PATTERN,
    "placement_sentence_pattern": _PLACEMENT_SENTENCE_PATTERN,
    "placement_clause_pattern": _PLACEMENT_CLAUSE_PATTERN,
    "placement_elided_pattern": _PLACEMENT_ELIDED_PATTERN,
    "placement_outer_negation_pattern": _PLACEMENT_OUTER_NEGATION_PATTERN,
    "placement_hypothetical_pattern": _PLACEMENT_HYPOTHETICAL_PATTERN,
    "placement_scope": "inherit_explicit_subject_for_coordinated_predicates_within_sentence; preserve_outer_scopes",
    "placement_negated_prefix_pattern": _PLACEMENT_NEGATED_PREFIX_PATTERN,
    "placement_nonassertive_pattern": _PLACEMENT_NONASSERTIVE_PATTERN,
    "placement_negated_pattern": _PLACEMENT_NEGATED_PATTERN,
    "weak_product_contrary_pattern": _WEAK_PRODUCT_CONTRARY_PATTERN,
    "context_types": list(_CONTEXT_TYPES), "context_topics": list(_CONTEXT_TOPICS),
    "path_placement_segments": sorted(_PATH_PLACEMENT_SEGMENTS),
    "lexical_url_view": "decode_ascii_unreserved_once; never_reserved_delimiters",
    "naming_pattern": r"([a-z][a-z-]{7,}?)(?:-?([0-9]{1,8}(?:-[0-9]{1,8})?)|-([a-z]{3,16}|[a-z][0-9]{1,8}))",
    "naming_generic_words": sorted(_NAMING_GENERIC_WORDS),
    "naming_min_distinct_labels": 3,
    "structural_path_identity": "numeric_runs_only; preserve_raw_percent_escape_tokens",
    "insufficient_alone": ["spam", "domain_rating", "cms", "shared_hosting", "one_url",
                           "generic_template", "ordinary_syndication"],
    "public_evidence": "retained_inputs_only_no_new_reads",
}
POLICY_SHA256 = _digest(POLICY)
_NETWORK = re.compile(_NETWORK_PATTERN, re.IGNORECASE)
_OFFER = re.compile(_OFFER_PATTERN, re.IGNORECASE)
_LINK = re.compile(_LINK_PATTERN, re.IGNORECASE)
_NEGATIVE = re.compile(_NEGATIVE_PATTERN, re.IGNORECASE)
_URL_LINK = re.compile(_URL_LINK_PATTERN, re.IGNORECASE)
_URL_PURCHASE = re.compile(_URL_PURCHASE_PATTERN, re.IGNORECASE)
_URL_USE = re.compile(_URL_USE_PATTERN, re.IGNORECASE)
_URL_SERVICE = re.compile(_URL_SERVICE_PATTERN, re.IGNORECASE)
_URL_CONTRARY = re.compile(_URL_CONTRARY_PATTERN, re.IGNORECASE)
_PLACEMENT_CONTRARY = re.compile(_PLACEMENT_CONTRARY_PATTERN, re.IGNORECASE)
_PLACEMENT_SENTENCE = re.compile(_PLACEMENT_SENTENCE_PATTERN, re.IGNORECASE)
_PLACEMENT_CLAUSE = re.compile(_PLACEMENT_CLAUSE_PATTERN, re.IGNORECASE)
_PLACEMENT_ELIDED = re.compile(_PLACEMENT_ELIDED_PATTERN, re.IGNORECASE)
_PLACEMENT_OUTER_NEGATION = re.compile(_PLACEMENT_OUTER_NEGATION_PATTERN, re.IGNORECASE)
_PLACEMENT_HYPOTHETICAL = re.compile(_PLACEMENT_HYPOTHETICAL_PATTERN, re.IGNORECASE)
_PLACEMENT_NEGATED_PREFIX = re.compile(_PLACEMENT_NEGATED_PREFIX_PATTERN, re.IGNORECASE)
_PLACEMENT_NONASSERTIVE = re.compile(_PLACEMENT_NONASSERTIVE_PATTERN, re.IGNORECASE)
_PLACEMENT_NEGATED = re.compile(_PLACEMENT_NEGATED_PATTERN, re.IGNORECASE)
_WEAK_PRODUCT_CONTRARY = re.compile(_WEAK_PRODUCT_CONTRARY_PATTERN, re.IGNORECASE)
_NAMING = re.compile(POLICY["naming_pattern"], re.IGNORECASE)
_QUOTE_MARKS = frozenset({'"', "\u201c", "\u201d", "'", "\u2018", "\u2019"})
_APOSTROPHES = frozenset({"'", "\u2018", "\u2019"})


def descriptor() -> dict[str, Any]:
    return {"id": POLICY_ID, "version": 3, "sha256": POLICY_SHA256,
            "inference_status": "inferred_unverified", "needs_human_review": True}


def _retained_policy_parameters(value):
    """Exact source reconstruction only; this never authorizes historical labels.

    These two policies differ solely in the same-row page-type whitelist. The
    digest check fails closed if any shared policy parameter changes later.
    No runtime globals are changed while reconstructing either version.
    """
    from linkscope.pipeline._vendor_classification_context import require

    historical_types = (
        "/article", "/article/story", "/article/news_update",
        "/user_generated_content/reviews", "/landing_page/service_page",
        "/core_page/services_page",
    )
    current_types = (
        *historical_types[:3], "/article/tutorial_or_guide",
        "/article/product_or_brand_review", "/article/opinion_piece",
        *historical_types[3:],
    )
    known = (
        ("694badb0f381a1729b7793ec9542b01a206c3fa8cb5de8857978ca654d8309c1", historical_types),
        ("815160648287b8d9c6003616b65d239fcee004d5dbf5a15c02f83ff4fe6de1d9", current_types),
    )
    require(type(value) is dict and type(value.get("version")) is int
            and type(value.get("needs_human_review")) is bool)
    for sha256, context_types in known:
        expected = {"id": POLICY_ID, "version": 3, "sha256": sha256,
                    "inference_status": "inferred_unverified", "needs_human_review": True}
        if value == expected:
            require(_digest(dict(POLICY, context_types=list(context_types))) == sha256)
            return context_types, sha256
    require(False)


def _path_signature(value: Any) -> str | None:
    if type(value) is not str:
        return None
    if re.search(r"[\x00-\x20\x7f]", value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    # Keep the exact path. No URL normalization, numeric wildcard or suffix
    # grouping may manufacture a network from generic /article/123 pages.
    path = parsed.path
    words = {word.casefold() for word in re.findall(r"[A-Za-z]{4,}", path)} - _GENERIC_PATH_WORDS
    if not (POLICY["path_min_chars"] <= len(path) <= POLICY["path_max_chars"]
            and len(words) >= POLICY["path_min_distinct_words"]):
        return None
    return path


def _quote_ambiguous(text: str) -> bool:
    """Unmatched or cross-snippet quotes abstain; within-word apostrophes do not."""
    for index, char in enumerate(text):
        if char not in _QUOTE_MARKS:
            continue
        if char in _APOSTROPHES and 0 < index < len(text) - 1 \
                and text[index - 1].isalnum() and text[index + 1].isalnum():
            continue
        return True
    return False


def _offer_quote(text: Any) -> str | None:
    if type(text) is not str:
        return None
    # A negated warning, explanatory article, or quoted advertisement is not
    # an affirmative network offer by the source. These are conservative
    # abstentions; the bounded source snippet cannot disambiguate authorship.
    if _NEGATIVE.search(text) or not _LINK.search(text):
        return None
    if _quote_ambiguous(text):
        return None
    for network in _NETWORK.finditer(text):
        for offer in _OFFER.finditer(text):
            for link in _LINK.finditer(text):
                start = min(network.start(), offer.start(), link.start())
                end = max(network.end(), offer.end(), link.end())
                if end - start <= 200:
                    return text[start:end]
    return None


def _signals(row: Mapping[str, Any], *, context_types=None) -> list[tuple[str, str, str]]:
    path = _path_signature(row["fields"].get("url_from"))
    if path is None:
        return []
    sides = row["context"]["sides"]
    snippet_contrary = any(wrapper.get("status") == "present"
           and (_NEGATIVE.search(wrapper.get("text") or "")
                or _observed_placement_contrary(wrapper.get("text") or "")
                or _quote_ambiguous(wrapper.get("text") or ""))
           for wrapper in sides.values())
    found = []
    if not snippet_contrary:
        for side in ("left", "right"):
            wrapper = sides[side]
            quote = _offer_quote(wrapper.get("text")) if wrapper.get("status") == "present" else None
            if quote:
                found.append((path, "snippet_" + side, quote))
    view = _path_view(path)
    if view is not None and _new_source_allowed(row) and _page_context(row, context_types=context_types) and not _contrary_placement(row, view):
        text = re.sub(r"[-_/]+", " ", view)
        if _URL_LINK.search(text) and not _URL_CONTRARY.search(text) and (
                _URL_PURCHASE.search(text) or (_URL_USE.search(text) and _URL_SERVICE.search(text))):
            found.append((path, "url_from", path))
        naming = _naming_quote(row)
        if naming:
            found.append((path, "root_name_source", naming))
    return found


def _path_view(path):
    """A bounded lexical view; raw parsed path remains identity and citation."""
    if re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|20|2f|3f|23|5c|22|27|25|7f)|[\\\x00-\x20\x7f]", path, re.IGNORECASE):
        return None
    if re.search(r"%(?![0-9a-fA-F]{2})", path):
        return None
    def unreserved(match):
        char = chr(int(match[1], 16))
        return char if char.isascii() and (char.isalnum() or char in "-._~") else match[0]
    return re.sub(r"%([0-9a-fA-F]{2})", unreserved, path)


def _page_context(row, *, context_types=None):
    """Return exact same-row metadata quotes, not inferred page text."""
    fields = row["fields"]
    page_type, topic = fields.get("page_type_source"), fields.get("page_category_source")
    if type(page_type) is not str or type(topic) is not str:
        return []
    types = [item.strip() for item in page_type.split(",")]
    allowed_types = _CONTEXT_TYPES if context_types is None else context_types
    if not types or any(item.casefold() not in allowed_types for item in types):
        return []
    for item in topic.split(","):
        value = item.strip()
        for prefix in _CONTEXT_TOPICS:
            if value.casefold() == prefix or value.casefold().startswith(prefix + "/"):
                return [("page_type_source", types[0]), ("page_category_source", value[:len(prefix)])]
    return []


def _contrary_placement(row, view):
    if set(view.casefold().split("/")) & _PATH_PLACEMENT_SEGMENTS:
        return True
    text = re.sub(r"[-_/]+", " ", view)
    if _URL_CONTRARY.search(text):
        return True
    return any(side.get("status") == "present" and _weak_context_contrary(side.get("text") or "")
               for side in row["context"]["sides"].values())


def _scope_prefix(prefix, pattern, fallback):
    return prefix if pattern.search(prefix) else fallback


def _placement_clauses(text):
    """Resolve only explicit coordinated subjects; commas retain outer scope."""
    for sentence in _PLACEMENT_SENTENCE.split(text):
        subject, conditional, denial = None, "", ""
        for clause in _PLACEMENT_CLAUSE.split(sentence):
            elided = _PLACEMENT_ELIDED.match(clause)
            if subject and elided:
                clause = denial + subject + " " + clause[elided.end():]
            match = _PLACEMENT_CONTRARY.search(clause)
            if match:
                subject = match["link_subject"] or match["source_subject"]
                prefix = clause[:match.start()]
                conditional = _scope_prefix(prefix, _PLACEMENT_HYPOTHETICAL, conditional)
                denial = _scope_prefix(prefix, _PLACEMENT_OUTER_NEGATION, "")
            yield conditional + clause


def _observed_placement_contrary(text):
    """Require a local affirmative placement statement, not a topic mention."""
    return any(not _PLACEMENT_NONASSERTIVE.search(clause[:match.start()])
               and not _PLACEMENT_HYPOTHETICAL.search(clause[:match.start()])
               and not _PLACEMENT_NEGATED_PREFIX.search(clause[:match.start()])
               and not _PLACEMENT_NEGATED.search(match[0])
               for clause in _placement_clauses(text)
               for match in _PLACEMENT_CONTRARY.finditer(clause))


def _without_negated_placements(clause):
    return _PLACEMENT_CONTRARY.sub(
        lambda match: "" if (_PLACEMENT_NEGATED.search(match[0])
                            or _PLACEMENT_HYPOTHETICAL.search(clause[:match.start()])
                            or _PLACEMENT_NEGATED_PREFIX.search(clause[:match.start()]))
        else match[0], clause)


def _weak_context_contrary(text):
    """Placement statements outrank hypotheses; bare topic nouns do not."""
    if (_URL_LINK.search(text) or _NETWORK.search(text)) and _quote_ambiguous(text):
        return True
    if _observed_placement_contrary(text):
        return True
    # A negated placement must not become an editorial/ad product warning
    # merely because its predicate contains those nouns. Actual educational
    # discussion of the link product still supplies contrary context.
    text = " ".join(_without_negated_placements(clause) for clause in _placement_clauses(text))
    # Keep warning/reference/quoted-ad controls tied to the link product.
    # Negating a profile placement is not a warning against the service.
    return bool((_URL_LINK.search(text) or _NETWORK.search(text))
                and _WEAK_PRODUCT_CONTRARY.search(text))


def _source_root(row):
    """Count bound vendor registrable-root identities, never host/subdomain IDs."""
    value = row["fields"].get("root_name_source")
    if type(value) is not str:
        return None
    root = value.strip().casefold().removeprefix("www.").rstrip(".")
    try:
        host = (urlsplit(row["fields"]["url_from"]).hostname or "").casefold().rstrip(".")
    except ValueError:
        return None
    try:
        ipaddress.ip_address(root)
    except ValueError:
        pass
    else:
        return None
    if len(root.split(".")) < 2 or not (host == root or host.endswith("." + root)):
        return None
    return root


def _new_source_allowed(row):
    from linkscope.modules.classify_rules import is_free_or_platform_host

    root = _source_root(row)
    host = urlsplit(row["fields"]["url_from"]).hostname or ""
    return root is not None and not any(is_free_or_platform_host(value) for value in (root, host))


def _naming_quote(row):
    from linkscope.modules.classify_rules import is_free_or_platform_host

    root = _source_root(row)
    if root is None or is_free_or_platform_host(root):
        return None
    label = root.split(".", 1)[0]
    if label.startswith("xn--"):
        return None
    match = _NAMING.fullmatch(label)
    if match is None:
        return None
    stem = match[1].rstrip("-")
    if match[3] and (len(stem.split("-")) < 2 or match[3] in _NAMING_GENERIC_WORDS):
        return None
    words = {word for word in stem.split("-") if len(word) >= 3} - _NAMING_GENERIC_WORDS
    if not words or len(set(stem.replace("-", ""))) < 4:
        return None
    raw = row["fields"]["root_name_source"]
    offset = raw.casefold().find(stem)
    return raw[offset:offset + len(stem)] if offset >= 0 else None


def _signal_basis(field):
    return {"url_from": "retained_url_promotion", "root_name_source": "structural_naming_path"}.get(
        field, "retained_vendor_offer")


def _path_identity(path, basis):
    if basis != "structural_naming_path":
        return path
    # URL parsing and lexical qualification precede this relational signature.
    # Escapes stay atomic: %31 never joins literal numeric spelling, and no
    # decoded reserved delimiter can manufacture a path/template boundary.
    return re.sub(r"%[0-9a-fA-F]{2}|[0-9]+",
                  lambda match: match[0] if match[0].startswith("%") else "#", path)


def _binding(donor: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, str]:
    return {"donor_id": donor["donor_id"], "subject_domain": donor["subject_domain"],
            "donor_domain": donor["donor_domain"], "row_id": row["row_id"],
            "row_sha256": _digest(row), "source_sha256": _digest(row["context"]["source"])}


def _member_binding(donor, row):
    return dict(_binding(donor, row), source_root=_source_root(row))


def _network_groups(donors: list[Mapping[str, Any]], *, context_types):
    """Retain the first stable source identity for each donor and signal pair."""
    groups: dict[tuple[str, str, str], dict[str, tuple[Any, Any, str, str]]] = defaultdict(dict)
    for donor in donors:
        for row in donor["rows"]:
            for path, field, quote in _signals(row, context_types=context_types):
                if _source_root(row) is None:
                    continue
                basis = _signal_basis(field)
                key = (_path_identity(path, basis), basis, quote.casefold())
                candidate = (donor, row, field, quote)
                old = groups[key].get(donor["donor_id"])
                if old is None or (row["row_id"], field) < (old[1]["row_id"], old[2]):
                    groups[key][donor["donor_id"]] = candidate
    return groups


def _network_family(path, normalized_quote, members, roots, *, context_types, policy_sha256) -> dict[str, Any]:
    """Build one source-bound summary with distinct-root witness selection."""
    bindings = [_member_binding(donor, row) for donor, row, _, _ in members]
    basis = _signal_basis(members[0][2])
    # A witness cap limits copied source data, never family membership.
    # Use the same bound source roots as eligibility, not platform tenants or
    # subject-specific donor identities, for both witnesses and omissions.
    witnesses, seen_roots = [], set()
    for member in members:
        root = _source_root(member[1])
        if root not in seen_roots:
            witnesses.append(member)
            seen_roots.add(root)
        if len(witnesses) == POLICY["family_max_witnesses"]:
            break
    evidence = []
    for donor, row, field, quote in witnesses:
        bound = _binding(donor, row)
        actual_path = _path_signature(row["fields"]["url_from"])
        evidence.extend([dict(bound, field="url_from", quote=actual_path),
                         dict(bound, field=field, quote=quote)])
        if basis != "retained_vendor_offer":
            evidence.extend(dict(bound, field=name, quote=value)
                            for name, value in _page_context(row, context_types=context_types))
    body = {
        "contract": {"id": "vendor-network-family", "version": 2},
        "policy_id": POLICY_ID, "policy_sha256": policy_sha256,
        "member_donor_ids": [donor["donor_id"] for donor, *_ in members],
        "distinct_donor_roots": len(roots), "members_sha256": _digest(bindings),
        "member_bindings": bindings, "signal_basis": basis,
        "path_signature": path, "path_basis": "numeric_template" if basis == "structural_naming_path" else "exact",
        "signal_signature": normalized_quote,
        "signals": list(_ROUTE_SIGNALS[basis]), "pbn_inference_eligible": True,
        "evidence_class": "source_bound_network_context",
        "inference_status": "inferred_unverified", "needs_human_review": True,
        "not_verified": ["common_ownership", "network_membership", "purchase", "current_href", "dom_placement"],
        "witnesses_omitted": max(0, len(roots) - len(seen_roots)), "evidence": evidence,
    }
    if basis == "retained_vendor_offer":
        body["offer_signature"] = normalized_quote
    body["family_id"] = "f:" + _digest(body)
    body["summary_sha256"] = _digest(body)
    return body


def network_families(donors: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Bounded summaries built once from complete available donor groups.

Stable sorted source identities, not arrival order or shard layout, determine
membership and witness selection. Every included member has both signals;
unrelated sites that happen to share a CMS never enter a family.
"""
    return _network_families(donors, context_types=_CONTEXT_TYPES, policy_sha256=POLICY_SHA256)


def _network_families(donors, *, context_types, policy_sha256):
    groups = _network_groups(donors, context_types=context_types)
    candidates = []
    for (path, basis, normalized_quote), by_donor in sorted(groups.items()):
        members = [by_donor[key] for key in sorted(by_donor)]
        roots = sorted({_source_root(row) for _, row, _, _ in members})
        if len(roots) < POLICY["family_min_distinct_roots"]:
            continue
        if basis == "structural_naming_path" and len({root.split(".", 1)[0] for root in roots}) < POLICY["naming_min_distinct_labels"]:
            continue
        if len(members) > POLICY["family_max_members"]:
            raise ValueError("Vendor family membership exceeds policy bounds.")
        candidates.append(_network_family(path, normalized_quote, members, roots,
                                           context_types=context_types, policy_sha256=policy_sha256))
    counts: dict[str, int] = defaultdict(int)
    result = []
    for family in sorted(candidates, key=lambda item: item["family_id"]):
        members = family["member_donor_ids"]
        if any(counts[member] >= POLICY["family_max_per_donor"] for member in members):
            continue
        result.append(family)
        for member in members:
            counts[member] += 1
        if len(result) == POLICY["family_max_summaries"]:
            break
    return result


def families_for_donors(families: list[Mapping[str, Any]], donor_ids: Iterable[str]
                       ) -> list[dict[str, Any]]:
    """Retain exact summaries, including foreign witnesses, for owned donors."""
    selected = set(donor_ids)
    return [deepcopy(family) for family in families if selected.intersection(family["member_donor_ids"])]


def validate_packet_policy(packet: Mapping[str, Any]) -> None:
    """Rebuild full-source summaries once; authenticate subset seams explicitly."""
    from linkscope.pipeline._vendor_classification_context import require

    require(packet.get("evidence_policy") == descriptor())
    if "shard_scope" not in packet:
        require(packet.get("network_families") == network_families(packet["donors"]))
        return
    scope = packet["shard_scope"]
    require(type(scope) is dict and scope == {"id": "vendor-classification-shard-context", "version": 1}
            and type(scope["version"]) is int)
    # Only coordinator-created subsets may use this marker. Their exact bytes
    # are checked by the job packet hash before dispatch, validation and freeze.
    families = packet.get("network_families")
    require(type(families) is list and len(families) <= POLICY["family_max_summaries"])
    require(len({family["family_id"] for family in families}) == len(families))
    owned = {donor["donor_id"] for donor in packet["donors"]}
    require(all(owned.intersection(family["member_donor_ids"]) for family in families))
    for family in families:
        _family_integrity(family)
        for donor in packet["donors"]:
            if donor["donor_id"] in family["member_donor_ids"]:
                require(bool(_qualified_rows(donor, family)))


def _family_integrity(family):
    from linkscope.pipeline._vendor_classification_context import require

    required = {"contract", "policy_id", "policy_sha256", "signal_basis", "signals",
                "pbn_inference_eligible", "member_bindings", "member_donor_ids",
                "distinct_donor_roots", "members_sha256", "summary_sha256", "family_id"}
    require(type(family) is dict and required <= set(family))
    require(family["contract"] == {"id": "vendor-network-family", "version": 2}
            and type(family["contract"]["version"]) is int)
    require(family["policy_id"] == POLICY_ID and family["policy_sha256"] == POLICY_SHA256)
    basis = family["signal_basis"]
    require(basis in _ROUTE_SIGNALS and family["signals"] == _ROUTE_SIGNALS[basis])
    require(family["pbn_inference_eligible"] is True)
    members = family["member_bindings"]
    require(type(members) is list and 0 < len(members) <= POLICY["family_max_members"])
    keys = {"donor_id", "subject_domain", "donor_domain", "row_id", "row_sha256", "source_sha256", "source_root"}
    require(all(type(member) is dict and set(member) == keys
                and all(type(value) is str and bool(value) for value in member.values()) for member in members))
    ids = [member["donor_id"] for member in members]
    require(ids == sorted(set(ids)) == family["member_donor_ids"])
    roots = {member["source_root"] for member in members}
    require(type(family["distinct_donor_roots"]) is int
            and family["distinct_donor_roots"] == len(roots) >= POLICY["family_min_distinct_roots"])
    require(family["members_sha256"] == _digest(members))
    require(family["summary_sha256"] == _digest({key: value for key, value in family.items()
                                               if key != "summary_sha256"}))
    require(family["family_id"] == "f:" + _digest({key: value for key, value in family.items()
                                                 if key not in {"summary_sha256", "family_id"}}))


def _qualified_rows(donor, family):
    """The family-selected actual row is the only local citation authority."""
    member = next((item for item in family["member_bindings"] if item["donor_id"] == donor["donor_id"]), None)
    return [row for row in donor["rows"] if member == _member_binding(donor, row)
            and any(_path_identity(path, family["signal_basis"]) == family["path_signature"]
                    and _signal_basis(field) == family["signal_basis"]
                    and quote.casefold() == family["signal_signature"] for path, field, quote in _signals(row))]


def validate_network_ref(ref: Any, donor: Mapping[str, Any], packet: Mapping[str, Any]) -> None:
    """Validate a reference to the coordinator's source-bound packet summary.

The packet is producer-authenticated by the canonical packet hash. A shard
must receive unchanged summaries from that packet; foreign witness rows are
not donor-local evidence and cannot be used through evidence_refs.
"""
    from linkscope.pipeline._vendor_classification_context import require

    require(type(ref) is dict and set(ref) == {"family_id", "summary_sha256"})
    families = {item["family_id"]: item for item in packet.get("network_families", [])}
    require(type(ref["family_id"]) is str and ref["family_id"] in families)
    family = families[ref["family_id"]]
    require(packet.get("evidence_policy") == descriptor())
    _family_integrity(family)
    require(family["summary_sha256"] == ref["summary_sha256"])
    require(donor["donor_id"] in family["member_donor_ids"])
    require(bool(_qualified_rows(donor, family)))


def web3_supported(donor: Mapping[str, Any], taxonomy: str) -> bool:
    """Consume the deterministic owner's lists and bounded gateway predicate."""
    from linkscope.modules import classify_rules as rules
    from linkscope.modules.classify import extract_features

    hosts = {donor["donor_domain"]}
    for row in donor["rows"]:
        try:
            parsed = urlsplit(row["fields"]["url_from"])
            host = parsed.hostname or ""
            hosts.add(host)
        except ValueError:
            continue
        if taxonomy == rules.TAXONOMY_CORE and parsed.scheme in {"http", "https"} and host:
            # Reuse the owner's normalized path, but require actual HTTP(S)
            # authority. Feature host fallback must not manufacture a gateway.
            features = extract_features(row["fields"], donor["donor_domain"])
            if rules._tza_gateway(host, features.path):
                return True
    if taxonomy == rules.TAXONOMY_EXTENDED:
        return any(rules.host_matches(host, rules.WEB3_B501_HOSTS | rules.WEB3_B501_PROPOSED_HOSTS)
                   for host in hosts)
    if taxonomy != rules.TAXONOMY_CORE:
        return False
    return any(rules.host_matches(host, rules.WEB3_CORE_HOSTS)
               or rules._tza_gateway(host)
               or any(host.endswith(suffix) or host == suffix.lstrip(".") for suffix in rules.WEB3_CORE_TLDS)
               for host in hosts)
