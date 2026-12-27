# -*- coding: utf-8 -*-
"""Rule tables and host lists for module 2.

Public: apply_host_and_url_rules, compute_pbn_score, pick_primary,
  agency_platform_lookup, rule_count
  input:  LinkFeatures / host+url fields from classify
  output: Hit list, PBN score 0..1, primary category (CATEGORY_PRIORITY)

Two selectable taxonomy profiles (tza and b501). Lists live in classify_data/.
b501 (default, TZ 6.2а): WEB 3.0 = named self-serve hosts; mini-PBN
parked as submits/mini_pbn. tza: WEB 3.0 = decentralized chain platforms.
PBN scoring uses the anomaly-weighted formula. Standard projected donor fields supply none of its
complete terms; a versioned evidence sidecar can supply attributable observations.
Missing features contribute no weight and are not zero-valued observations.

Must not: hardcode proprietary host lists (custom catalog lookup defaults to None), add
mini_pbn as a seventh category, or raise other above a named hit.
"""

from __future__ import annotations

import base64
import binascii
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping
from urllib.parse import parse_qsl

RULES_VERSION = "0.1.4"
SCHEMA_VERSION = "1.0.0"

TAXONOMY_EXTENDED = "b501"
TAXONOMY_CORE = "tza"
DEFAULT_TAXONOMY = TAXONOMY_EXTENDED
TAXONOMIES = frozenset({TAXONOMY_EXTENDED, TAXONOMY_CORE})

CATEGORIES = (
    "crowd",
    "articles",
    "submits",
    "pbn",
    "web3",
    "regional_directory",
    "other",
)

# taxonomy-rule other is last: an unidentified hit must not override a signal.
CATEGORY_PRIORITY: tuple[str, ...] = (
    "pbn",
    "web3",
    "regional_directory",
    "crowd",
    "articles",
    "submits",
    "other",
)

# taxonomy-ext. On the MVP coverage will be low - the code still raises the warning.
OTHER_SHARE_THRESHOLD = 0.20
# taxonomy-rule / first-stage floor. Not the 90% acceptance bar.
COVERAGE_FLOOR = 0.50

# Opt-in page evidence (classify-page-evidence v1, default off): the categories a page reading names, its two
# scopes, and a provisional working confidence, not measured (TZ 6.4 / 15.2 NOT_MEASURED). It is below every rule's
# but one (the extended proposed web3 host, 0.55, which also asks for review) and at the review floor; a page hit always
# asks for review. It is no Rule: RULES is unchanged.
PAGE_EVIDENCE_CATEGORIES = ("crowd", "articles", "submits")
PAGE_EVIDENCE_SCOPES = ("whole", "partial")
PAGE_EVIDENCE_CONFIDENCE = 0.6
PAGE_EVIDENCE_RULE_ID = "page_evidence"

# taxonomy-rule
PBN_AUTO_THRESHOLD = 0.60
PBN_REVIEW_LOW = 0.40
PBN_WEIGHTS: dict[str, float] = {
    "high_DR_zero_traffic": 0.30,
    "shared_ip_cclass_cluster": 0.20,
    "whois_registrant_cluster": 0.15,
    "thin_templated_content": 0.10,
    "same_cms_theme_plugins": 0.10,
    "no_social_no_brand_search": 0.05,
    "cross_linking": 0.05,
    "shared_analytics_adsense_id": 0.05,
}
# taxonomy-rule: DR 50-70 at zero traffic. Below 50 we do not fire: precision over recall.
PBN_HIGH_DR = 50.0
PBN_NEAR_ZERO_TRAFFIC = 10.0
CLUSTER_MIN_SIZE = 2
SITEWIDE_PAGE_THRESHOLD = 3

# mini-PBN is folded into submits rather than a separate seventh category.
MINI_PBN_PARKED_AS = "submits"
MINI_PBN_SUBCATEGORY = "mini_pbn"

_DATA_DIR = Path(__file__).resolve().parent / "classify_data"

_BOTH = (TAXONOMY_EXTENDED, TAXONOMY_CORE)


def _load_hosts(name: str) -> frozenset[str]:
    path = _DATA_DIR / name
    hosts: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().lower()
        if not line or line.startswith("#"):
            continue
        hosts.append(line)
    return frozenset(hosts)


WEB3_CORE_HOSTS = _load_hosts("web3_core.txt")
WEB3_B501_HOSTS = _load_hosts("web3_extended.txt")
WEB3_B501_PROPOSED_HOSTS = _load_hosts("web3_proposed.txt")
MINI_PBN_B501_HOSTS = _load_hosts("mini_pbn.txt")
SOCIAL_HOSTS = _load_hosts("social_submits.txt")
def _load_host_markets(name: str) -> dict[str, str | None]:
    """Host and its market; a host listed without a market is never regional."""
    markets: dict[str, str | None] = {}
    for raw in (_DATA_DIR / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        host, *market = line.split()
        markets[host.lower()] = market[0].upper() if market else None
    return markets


REGIONAL_HOST_MARKETS = _load_host_markets("regional_directories.txt")
REGIONAL_HOSTS = frozenset(REGIONAL_HOST_MARKETS)
GLOBAL_SUBMIT_HOSTS = _load_hosts("global_submits.txt")
CROWD_QA_HOSTS = _load_hosts("crowd_qa.txt")
FREE_PLATFORM_HOSTS = _load_hosts("free_platforms.txt")

# taxonomy-rule blogspot.*, webnode.*, ucoz.*
FREE_PLATFORM_MARKERS: tuple[str, ...] = (".blogspot.", ".webnode.", ".ucoz.")
FREE_PLATFORM_SUFFIXES: tuple[str, ...] = (".blogspot.com",)

# taxonomy-rule crypto TLDs and gateways.
WEB3_CORE_TLDS: tuple[str, ...] = (
    ".eth",
    ".eth.limo",
    ".eth.link",
    ".crypto",
    ".nft",
    ".wallet",
)
WEB3_CORE_GATEWAY_SUFFIXES: tuple[str, ...] = (
    ".ipfs.dweb.link",
    ".ipfs.io",
    ".arweave.net",
)

# taxonomy-rule Pinterest is a social network. In extended taxonomy the same host is proposed WEB 3.0.
SOCIAL_TZA_ONLY_HOSTS: frozenset[str] = frozenset({"pinterest.com", "pinterest.ru"})

# taxonomy-rule / §4.3: a global directory with local mirrors.
GLOBAL_SUBMIT_PREFIXES: tuple[str, ...] = ("tuugo.",)

# taxonomy-rule: Medium is Web 2.0, not web3.
TZA_WEB2_ARTICLE_HOSTS: frozenset[str] = frozenset({"medium.com"})

# taxonomy-ext names that taxonomy-rule treats as submits / Web2 property.
TZA_WEB2_SUBMIT_HOSTS: frozenset[str] = WEB3_B501_HOSTS | frozenset(
    {"docs.google.com", "drive.google.com"}
)


@dataclass(frozen=True)
class Rule:
    """One logical cascade row, not one domain."""

    id: str
    category: str
    subcategory: str | None
    taxonomies: tuple[str, ...]
    source: str
    description: str
    extension: bool = False


RULES: tuple[Rule, ...] = (
    Rule(
        "web3_core_host",
        "web3",
        "blockchain_publishing",
        (TAXONOMY_CORE,),
        "taxonomy-rule",
        "Хост из перечня децентрализованных площадок",
    ),
    Rule(
        "web3_core_gateway",
        "web3",
        "blockchain_publishing",
        (TAXONOMY_CORE,),
        "taxonomy-rule",
        "IPFS/Arweave-шлюз в хосте",
    ),
    Rule(
        "web3_core_crypto_tld",
        "web3",
        "blockchain_publishing",
        (TAXONOMY_CORE,),
        "taxonomy-rule",
        "ENS / Unstoppable / Handshake TLD",
    ),
    Rule(
        "web3_b501_named",
        "web3",
        "self_serve_platform",
        (TAXONOMY_EXTENDED,),
        "taxonomy-ext",
        "Названные Notion / Google Sites / SlideShare",
    ),
    Rule(
        "web3_b501_proposed",
        "web3",
        "self_serve_platform",
        (TAXONOMY_EXTENDED,),
        "taxonomy-ext kind, вывод",
        "Вывод из вида (документы, доски). Только review",
    ),
    Rule(
        "mini_pbn_b501",
        MINI_PBN_PARKED_AS,
        MINI_PBN_SUBCATEGORY,
        (TAXONOMY_EXTENDED,),
        "taxonomy-ext",
        "Мини-PBN как тип в enum нет; парковка в submits",
    ),
    Rule(
        "web2_articles_tza",
        "articles",
        "web2_property",
        (TAXONOMY_CORE,),
        "taxonomy-rule",
        "Medium = articles/web2_property, не web3",
    ),
    Rule(
        "web2_pagebuilder_tza",
        "submits",
        "web2_property",
        (TAXONOMY_CORE,),
        "taxonomy-rule, §7.1",
        "Notion / Sites / SlideShare / Docs в core это не WEB 3.0",
    ),
    Rule(
        "social_host",
        "submits",
        "social",
        _BOTH,
        "taxonomy-rule",
        "Классическая соцсеть или видео/аудио",
    ),
    Rule(
        "global_submit_host",
        "submits",
        "business_directory",
        _BOTH,
        "taxonomy-rule, §4.3",
        "Глобальный каталог или документ-платформа",
    ),
    Rule(
        "regional_host",
        "regional_directory",
        "business_directory",
        _BOTH,
        "taxonomy-rule, taxonomy-ext",
        "Названный региональный каталог",
    ),
    Rule(
        "regional_cctld",
        "regional_directory",
        "business_directory",
        _BOTH,
        "taxonomy-rule",
        "Каталог, карточка или профиль в доменной зоне целевого рынка проекта",
    ),
    Rule(
        "regional_host_other_market",
        "submits",
        "directory",
        _BOTH,
        "taxonomy-rule, §5.2",
        "Названный региональный каталог другого рынка или без рынка проекта",
    ),
    Rule(
        "crowd_qa_host",
        "crowd",
        "qa",
        _BOTH,
        "taxonomy-rule, taxonomy-ext",
        "Q&A-площадка",
    ),
    Rule(
        "crowd_url",
        "crowd",
        "forum",
        _BOTH,
        "taxonomy-rule",
        "URL форума / треда / комментария",
    ),
    Rule(
        "crowd_engine",
        "crowd",
        "forum",
        _BOTH,
        "taxonomy-rule",
        "powered_by форумного движка",
    ),
    Rule(
        "crowd_page_type",
        "crowd",
        "forum",
        _BOTH,
        "taxonomy-rule, поле page_type_source",
        "Ahrefs page_type форума / Q&A / комментария",
    ),
    Rule(
        "crowd_comment_fragment",
        "crowd",
        "blog_comment",
        _BOTH,
        "taxonomy-rule, §5.2",
        "Якорь #comment-N: комментарий, не тело статьи",
    ),
    Rule(
        "articles_url",
        "articles",
        "guest_post",
        _BOTH,
        "taxonomy-rule",
        "URL статьи / блога / новости при is_content не false",
    ),
    Rule(
        "articles_page_type",
        "articles",
        "article",
        _BOTH,
        "taxonomy-rule",
        "page_type_source /Article|/Blog|/News",
    ),
    Rule(
        "submits_url",
        "submits",
        "listing",
        _BOTH,
        "taxonomy-rule",
        "URL сабмита / листинга / каталога",
    ),
    Rule(
        "submits_page_type",
        "submits",
        "listing",
        _BOTH,
        "taxonomy-rule, page_type_source",
        "page_type_source каталога / профиля / листинга",
    ),
    Rule(
        "submits_form",
        "submits",
        "profile_link",
        _BOTH,
        "taxonomy-rule",
        "link_type=form: ссылка в форме профиля",
    ),
    Rule(
        "profile_no_message",
        "submits",
        "profile_link",
        _BOTH,
        "taxonomy-rule",
        "Профиль без треда: не крауд",
    ),
    Rule(
        "pbn_score",
        "pbn",
        None,
        _BOTH,
        "taxonomy-rule",
        "Вероятностный score >= 0.6",
    ),
    Rule(
        "agency_platform_db",
        "other",
        None,
        _BOTH,
        "taxonomy-ext, taxonomy-ext",
        "Custom site catalog extension point (optional; miss when omitted)",
        extension=True,
    ),
    Rule(
        "project_geo_filter",
        "regional_directory",
        None,
        _BOTH,
        "taxonomy-rule",
        "Гео по содержимому (язык, адрес, телефон, LocalBusiness) не реализовано; "
        "сверка по справочнику и доменной зоне - regional_host и regional_cctld",
        extension=True,
    ),
)


RULE_BY_ID: dict[str, Rule] = {rule.id: rule for rule in RULES}


def rule_count(taxonomy: str | None = None) -> int:
    if taxonomy is None:
        return len(RULES)
    if taxonomy not in TAXONOMIES:
        raise ValueError(f"unknown taxonomy: {taxonomy}")
    return sum(1 for rule in RULES if taxonomy in rule.taxonomies)


def extension_rule_ids() -> tuple[str, ...]:
    return tuple(rule.id for rule in RULES if rule.extension)


# taxonomy-rule. Path components only; query evidence is parsed separately.
# A section with and without a trailing slash denotes the same URL signal.
CROWD_URL_SPECS: tuple[tuple[str, str], ...] = (
    (r"/forum(?:/|$)", "forum"),
    # 0.1.3: the plural section of the same §3.1(a) /forum/ signal.
    (r"/forums(?:/|$)", "forums"),
    (r"/threads?(?:/|$)", "thread"),
    (r"/viewtopic\.php(?:/|$)", "viewtopic.php"),
    (r"/showthread\.php(?:/|$)", "showthread.php"),
    (r"/forumdisplay\.php(?:/|$)", "forumdisplay.php"),
    (r"/topic(?:/|$)", "topic"),
    (r"/t/\d+(?:/|$)", "discourse_t"),
    (r"/comments?(?:-page)?(?:/|$)", "comment"),
    (r"/questions?(?:/|$)", "questions"),
    (r"/answers?(?:/|$)", "answers"),
    (r"/discussion(?:/|$)", "discussion"),
    (r"/board(?:/|$)", "board"),
    (r"/reply(?:/|$)", "reply"),
)

# 0.1.3, taxonomy-rule "профиль на форуме без сообщения -> Сабмиты". These tokens
# name a forum section, not a message: next to a profile marker they are no
# evidence of a discussion. Every other crowd URL token is message level.
CROWD_SECTION_TOKENS: frozenset[str] = frozenset({"forum", "forums", "forumdisplay.php", "board"})
CROWD_COMMENT_TOKENS: frozenset[str] = frozenset({"comment", "reply", "showComment"})

# Profile / member. Without a thread this is a submit (taxonomy-rule).
PROFILE_URL_SPECS: tuple[tuple[str, str], ...] = (
    (r"/members?(?:list)?\.php(?:/|$)", "member.php"),
    (r"/members?(?:/|$)", "members"),
    (r"/profiles?(?:/|$)", "profile"),
    (r"/users?(?:/|$)", "user"),
    (r"/u(?:/|$)", "u"),
    (r"/@[\w.]+(?:/|$)", "at_handle"),
)

ARTICLE_URL_SPECS: tuple[tuple[str, str], ...] = (
    (r"/blog(?:/|$)", "blog"),
    (r"/articles?(?:/|$)", "article"),
    (r"/news(?:/|$)", "news"),
    (r"/\d{4}/\d{2}(?:/|$)", "date_permalink"),
    (r"/insights?(?:/|$)", "insights"),
    (r"/resources?(?:/|$)", "resources"),
    (r"/story(?:/|$)", "story"),
    (r"/post(?:/|$)", "post"),
)

SUBMIT_URL_SPECS: tuple[tuple[str, str], ...] = (
    (r"/submit(?:/|$)", "submit"),
    (r"/add(?:-|_)?(?:site|url|link|listing|company)(?=[/.]|$)", "add_site"),
    (r"/listing(?:/|$)", "listing"),
    (r"/company(?:/|$)", "company"),
    (r"/business(?:/|$)", "business"),
    (r"/bookmark(?:/|$)", "bookmark"),
    (r"/directory(?:/|$)", "directory"),
    (r"/vcard(?:/|$)", "vcard"),
)

CROWD_ENGINES: frozenset[str] = frozenset(
    {
        "phpbb",
        "vbulletin",
        "xenforo",
        "discourse",
        "smf",
        "mybb",
        "discuz",
        "vanilla",
        "flarum",
        "nodebb",
        "bbpress",
        "question2answer",
        "invision",
        "ipb",
    }
)

CROWD_PAGE_PREFIXES: tuple[str, ...] = (
    "/forum",
    "/q&a",
    "/qa",
    "/questions",
    "/comments",
    "/discussion",
    "/thread",
)
# Ahrefs page types are hierarchical: forum and Q&A pages arrive under a parent,
# for example /User_Generated_Content/Forum_Thread, so the flat prefixes above
# never see them. Under that parent only a child whose leading underscore word
# is exactly one of the same crowd words counts; other user content such as
# Testimonials is not a discussion and stays unmatched.
CROWD_UGC_PAGE_PARENT = "/user_generated_content/"
CROWD_PAGE_WORDS: frozenset[str] = frozenset(prefix.lstrip("/") for prefix in CROWD_PAGE_PREFIXES)
QA_PAGE_WORDS: frozenset[str] = frozenset({"q&a", "qa", "questions"})
ARTICLE_PAGE_PREFIXES: tuple[str, ...] = ("/article", "/blog", "/news")
SUBMIT_PAGE_PREFIXES: tuple[str, ...] = (
    "/directory",
    "/profile",
    "/organization",
    "/listing",
)
CROWD_CATEGORY_MARKERS: tuple[str, ...] = ("/forums", "/forum")
SUBMIT_CATEGORY_MARKERS: tuple[str, ...] = ("/directories", "/directory")

HOMEPAGE_INDEX = re.compile(r"^/index\.[a-z0-9]+$", re.IGNORECASE)
HOMEPAGE_PATHS = frozenset({"", "/", "/home", "/home/"})
COMMENT_FRAGMENT = re.compile(r"(?:^|&)comment-\d+(?:$|&)", re.IGNORECASE)

_WWW = re.compile(r"^www\.", re.IGNORECASE)


@dataclass(frozen=True)
class Hit:
    category: str
    subcategory: str | None
    evidence: tuple[str, ...]
    confidence: float
    rule_id: str
    needs_review: bool = False


@dataclass(frozen=True)
class LinkFeatures:
    host: str
    donor_domain: str
    path: str
    query: str
    fragment: str
    url_from: str
    placement: str
    is_content: bool | None
    page_types: tuple[str, ...]
    page_categories: tuple[str, ...]
    powered_by: tuple[str, ...]
    link_type: str | None
    is_root_source: bool | None
    is_ugc: bool | None
    is_dofollow: bool | None
    is_form: bool


def strip_www(host: str) -> str:
    return _WWW.sub("", host.strip().lower()).rstrip(".")


def host_matches(host: str, listed: Iterable[str]) -> str | None:
    """Return the listed host that matched, or None."""
    host = strip_www(host)
    if not host:
        return None
    listed_set = listed if isinstance(listed, (set, frozenset)) else set(listed)
    if host in listed_set:
        return host
    for item in listed_set:
        if host.endswith("." + item):
            return item
    return None


def is_free_or_platform_host(host: str) -> bool:
    host = strip_www(host)
    if host_matches(host, FREE_PLATFORM_HOSTS):
        return True
    if any(marker in f".{host}." for marker in FREE_PLATFORM_MARKERS):
        return True
    return any(host.endswith(suffix) for suffix in FREE_PLATFORM_SUFFIXES)


def _compile_specs(
    specs: tuple[tuple[str, str], ...],
) -> tuple[tuple[re.Pattern[str], str], ...]:
    compiled: list[tuple[re.Pattern[str], str]] = []
    for pattern, token in specs:
        compiled.append((re.compile(pattern, re.IGNORECASE), token))
    return tuple(compiled)


CROWD_URL_RE = _compile_specs(CROWD_URL_SPECS)
PROFILE_URL_RE = _compile_specs(PROFILE_URL_SPECS)
ARTICLE_URL_RE = _compile_specs(ARTICLE_URL_SPECS)
SUBMIT_URL_RE = _compile_specs(SUBMIT_URL_SPECS)


def _haystack(features: LinkFeatures) -> str:
    """Path rules never inspect URLs quoted inside a query value or fragment."""
    return features.path or "/"


def _query_values(query: str) -> dict[str, set[str]] | None:
    """Decode bounded parameters while retaining every duplicate value."""
    values: dict[str, set[str]] = {}
    try:
        pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=1000)
    except ValueError:
        return None
    for key, value in pairs:
        values.setdefault(key.lower(), set()).add(value.lower())
    return values


def _query_exact(values: dict[str, set[str]], key: str, expected: str) -> bool:
    return values.get(key) == {expected}


def _query_numeric(values: dict[str, set[str]], key: str) -> bool:
    items = values.get(key, set())
    return len(items) == 1 and all(re.fullmatch(r"[0-9]+", value) for value in items)


def _query_tokens(features: LinkFeatures) -> tuple[list[str], list[str]]:
    """Known engine verbs, as actual parameters; duplicate conflicts abstain.

    SMF's index.php also separates parameters with semicolons. Split before
    decoding so an encoded separator inside a value cannot invent another key.
    """
    leaf = (features.path or "").rstrip("/").rsplit("/", 1)[-1].lower()
    query = features.query or ""
    if leaf == "index.php":
        query = query.replace(";", "&")
    values = _query_values(query)
    if values is None:
        return [], []
    crowd: list[str] = []
    profiles: list[str] = []
    if leaf == "index.php" and len(values.get("topic", ())) == 1 and "" not in values["topic"]:
        crowd.append("index.php?topic=")
    if leaf == "forum.php" and _query_exact(values, "mod", "viewthread"):
        crowd.append("discuz")
    if _query_numeric(values, "showcomment"):
        crowd.append("showComment")
    if _query_exact(values, "mode", "viewprofile"):
        profiles.append("viewprofile")
    if _query_exact(values, "action", "profile"):
        profiles.append("action_profile")
    if _query_numeric(values, "showuser"):
        profiles.append("showuser")
    if leaf == "home.php" and _query_exact(values, "mod", "space"):
        profiles.append("discuz_space")
    return crowd, profiles


def _match_specs(
    haystack: str, compiled: tuple[tuple[re.Pattern[str], str], ...]
) -> list[str]:
    return [token for regex, token in compiled if regex.search(haystack)]


def _page_prefix_hit(values: Iterable[str], prefixes: Iterable[str]) -> str | None:
    for value in values:
        lowered = value.lower()
        for prefix in prefixes:
            if lowered == prefix or lowered.startswith(prefix + "/"):
                return value
    return None


def _ugc_crowd_page_hit(values: Iterable[str]) -> str | None:
    for value in values:
        lowered = value.lower()
        if not lowered.startswith(CROWD_UGC_PAGE_PARENT):
            continue
        child = lowered[len(CROWD_UGC_PAGE_PARENT) :].split("/", 1)[0]
        if child.split("_", 1)[0] in CROWD_PAGE_WORDS:
            return value
    return None


def _crowd_page_subcategory(page: str) -> str:
    """Q&A only when the matched page word is a Q&A word, not any letter q."""
    lowered = page.lower()
    if lowered.startswith(CROWD_UGC_PAGE_PARENT):
        lowered = lowered[len(CROWD_UGC_PAGE_PARENT) :]
    word = lowered.lstrip("/").split("/", 1)[0].split("_", 1)[0]
    return "qa" if word in QA_PAGE_WORDS else "forum"


def _category_marker_hit(values: Iterable[str], markers: Iterable[str]) -> str | None:
    for value in values:
        lowered = value.lower()
        for marker in markers:
            if marker in lowered:
                return value
    return None


def _engine_hit(powered_by: Iterable[str]) -> str | None:
    for item in powered_by:
        token = item.strip().lower()
        if token in CROWD_ENGINES:
            return item
        compact = token.replace(" ", "")
        if compact in CROWD_ENGINES:
            return item
        for engine in CROWD_ENGINES:
            if engine in compact:
                return item
    return None


def _hit(rule_id: str, evidence: Iterable[str], confidence: float, **overrides: object) -> Hit:
    rule = RULE_BY_ID[rule_id]
    return Hit(
        category=str(overrides.get("category", rule.category)),
        subcategory=(
            None
            if overrides.get("subcategory", rule.subcategory) is None
            else str(overrides.get("subcategory", rule.subcategory))
        ),
        evidence=tuple(evidence),
        confidence=float(confidence),
        rule_id=rule_id,
        needs_review=bool(overrides.get("needs_review", False)),
    )


def apply_host_and_url_rules(features: LinkFeatures, taxonomy: str) -> list[Hit]:
    """Deterministic ordered cascade; each rule family owns its evidence."""
    if taxonomy not in TAXONOMIES:
        raise ValueError(f"unknown taxonomy: {taxonomy}")
    haystack = _haystack(features)
    hits = _tza_host_hits(features) if taxonomy == TAXONOMY_CORE else _b501_host_hits(features)
    hits.extend(_shared_host_hits(features, taxonomy))
    # Each URL pattern family is scanned once per link.
    crowd_tokens = _match_specs(haystack, CROWD_URL_RE)
    profile_tokens = _match_specs(haystack, PROFILE_URL_RE)
    query_crowd, query_profiles = _query_tokens(features)
    crowd_tokens.extend(query_crowd)
    profile_tokens.extend(query_profiles)
    crowd_hits, discussion = _crowd_hits(features, haystack, crowd_tokens, profile_tokens)
    if not discussion and profile_tokens:
        # §5.2: a profile page has no message; a Q&A host or a forum page
        # category names the site, not a message on this page.
        hits = [h for h in hits if h.rule_id != "crowd_qa_host"]
        crowd_hits = [h for h in crowd_hits
                      if not (h.rule_id == "crowd_page_type" and h.evidence[0].startswith("page_category:"))]
    hits.extend(crowd_hits)
    message = bool(
        [t for t in crowd_tokens if t not in CROWD_SECTION_TOKENS]
    ) or any(hit.rule_id == "crowd_comment_fragment" for hit in crowd_hits)
    hits.extend(_article_hits(features, haystack, message))
    hits.extend(_submit_hits(features, haystack, discussion, profile_tokens))

    # taxonomy-ext: mini-PBN is our articles on someone else's platform. A /blog/
    # URL must not pull primary to articles and erase the package distinction.
    if any(hit.rule_id == "mini_pbn_b501" for hit in hits):
        hits = [hit for hit in hits if hit.category != "articles"]
    return hits


def _first_rule_host(features: LinkFeatures, listed: Iterable[str]) -> str | None:
    for candidate in (features.host, features.donor_domain):
        matched = host_matches(candidate, listed)
        if matched:
            return matched
    return None


def _tza_host_hits(features: LinkFeatures) -> list[Hit]:
    hits: list[Hit] = []
    matched = _first_rule_host(features, WEB3_CORE_HOSTS)
    if matched:
        hits.append(_hit("web3_core_host", [f"host:{matched}"], 0.95))
    if _tza_gateway(features.host, features.path):
        hits.append(
            _hit("web3_core_gateway", [f"gateway:{features.host}"], 0.95)
        )
    tld = _core_crypto_tld(features.host)
    if tld:
        hits.append(_hit("web3_core_crypto_tld", [f"tld:{tld}"], 0.95))
    matched = _first_rule_host(features, TZA_WEB2_ARTICLE_HOSTS)
    if matched:
        hits.append(_hit("web2_articles_tza", [f"host:{matched}", "medium = Web2, not web3"], 0.9))
    matched = _first_rule_host(features, TZA_WEB2_SUBMIT_HOSTS)
    if matched:
        hits.append(_hit("web2_pagebuilder_tza", [f"host:{matched}", "web2_property"], 0.9))

    return hits


def _b501_host_hits(features: LinkFeatures) -> list[Hit]:
    hits: list[Hit] = []
    matched = _first_rule_host(features, WEB3_B501_HOSTS)
    if matched:
        hits.append(_hit("web3_b501_named", [f"host:{matched}"], 0.95))
    matched = _first_rule_host(features, WEB3_B501_PROPOSED_HOSTS)
    if matched:
        hits.append(
            _hit(
                "web3_b501_proposed",
                [f"host:{matched}", "web3_b501_proposed"],
                0.55,
                needs_review=True,
            )
        )
    matched = _first_rule_host(features, MINI_PBN_B501_HOSTS)
    if matched:
        hits.append(
            _hit(
                "mini_pbn_b501",
                [f"host:{matched}", "b501_mini_pbn"],
                0.9,
            )
        )

    return hits


def _shared_host_hits(features: LinkFeatures, taxonomy: str) -> list[Hit]:
    hits: list[Hit] = []
    social_listed = SOCIAL_HOSTS
    if taxonomy == TAXONOMY_CORE:
        social_listed = SOCIAL_HOSTS | SOCIAL_TZA_ONLY_HOSTS
    matched = _first_rule_host(features, social_listed)
    if matched:
        hits.append(_hit("social_host", [f"host:{matched}"], 0.95))

    matched = _first_rule_host(features, GLOBAL_SUBMIT_HOSTS)
    if not matched:
        for candidate in (features.host, features.donor_domain):
            host = strip_www(candidate)
            if any(host == p.rstrip(".") or host.startswith(p) for p in GLOBAL_SUBMIT_PREFIXES):
                matched = host
                break
    if matched:
        hits.append(_hit("global_submit_host", [f"host:{matched}"], 0.95))

    matched = _first_rule_host(features, REGIONAL_HOSTS)
    if matched:
        hits.append(_hit("regional_host", [f"host:{matched}"], 0.95))

    matched = _first_rule_host(features, CROWD_QA_HOSTS)
    if matched:
        hits.append(_hit("crowd_qa_host", [f"host:{matched}"], 0.95))

    return hits


def _crowd_hits(
    features: LinkFeatures, haystack: str, crowd_tokens: list[str], profile_tokens: list[str]
) -> tuple[list[Hit], bool]:
    """Return hits plus discussion evidence; a host/category alone is not a discussion."""
    hits: list[Hit] = []
    message_tokens = [t for t in crowd_tokens if t not in CROWD_SECTION_TOKENS]
    if crowd_tokens and not message_tokens and profile_tokens:
        # A profile page inside a forum section: no message, so no crowd hit.
        crowd_tokens = []
    if crowd_tokens:
        sub = "blog_comment" if any(t in CROWD_COMMENT_TOKENS for t in crowd_tokens) else "forum"
        if any(t in {"questions", "answers"} for t in crowd_tokens):
            sub = "qa"
        hits.append(
            _hit(
                "crowd_url",
                crowd_tokens,
                0.88 if features.is_content is False else 0.8,
                subcategory=sub,
            )
        )

    comment = COMMENT_FRAGMENT.search(features.fragment or "")
    if comment:
        evidence = ["#comment-N"]
        if features.is_content is False:
            evidence.append("is_content=false")
        hits.append(
            _hit("crowd_comment_fragment", evidence, 0.9)
        )

    engine = _engine_hit(features.powered_by)
    if engine and not (message_tokens or comment) and profile_tokens:
        # The engine names the site; a profile page on it has no message (§5.2).
        engine = None
    if engine:
        hits.append(_hit("crowd_engine", [f"powered_by:{engine}"], 0.9))

    page = _page_prefix_hit(features.page_types, CROWD_PAGE_PREFIXES) or _ugc_crowd_page_hit(
        features.page_types
    )
    if page:
        hits.append(
            _hit(
                "crowd_page_type",
                [f"page_type:{page}"],
                0.85,
                subcategory=_crowd_page_subcategory(page),
            )
        )
    cat = _category_marker_hit(features.page_categories, CROWD_CATEGORY_MARKERS)
    if cat and not page:
        hits.append(
            _hit("crowd_page_type", [f"page_category:{cat}"], 0.75, subcategory="forum")
        )

    return hits, bool(crowd_tokens or comment or page or engine)


# page_type_source (source schema) is an AI-predicted classification of the
# whole donor page ("this page is an Article"). is_content (source schema) is
# a separate, link-level signal: whether THIS link sits inside the page's
# largest content block. An Article-typed page with is_content=false says the
# donor page is editorial but this particular link is outside that content
# block - e.g. a footer, sidebar, "related posts" widget or syndicated
# boilerplate reused across many pages. Requiring is_content is not False
# before crediting articles is a defensible, conservative engineering choice
# (it matches taxonomy-ext's own definition of the articles/outreach type: "ссылка
# внутри полноценного тематического текста"), not a proof that a rejected
# link is not an article placement. is_content is itself Ahrefs' own AI
# content-block detector and can misjudge borderline pages; a rejection here
# is absence of positive evidence, not established absence of the type.
def _article_hits(features: LinkFeatures, haystack: str, message: bool = False) -> list[Hit]:
    hits: list[Hit] = []
    article_tokens = _match_specs(haystack, ARTICLE_URL_RE)
    # 0.1.3: every article shape stays; it only yields when the same URL shows a
    # message or comment (§3.1 vs §3.2), e.g. /post/ inside a thread.
    if article_tokens and features.is_content is not False and not message:
        hits.append(_hit("articles_url", article_tokens, 0.82 if features.is_content else 0.72))

    page = _page_prefix_hit(features.page_types, ARTICLE_PAGE_PREFIXES)
    if page and features.is_content is not False:
        sub = "pr_news" if page.lower().startswith("/news") else "article"
        hits.append(
            _hit("articles_page_type", [f"page_type:{page}"], 0.85, subcategory=sub)
        )

    return hits


def _submit_hits(
    features: LinkFeatures, haystack: str, discussion: bool, profile_tokens: list[str]
) -> list[Hit]:
    hits: list[Hit] = []
    submit_tokens = _match_specs(haystack, SUBMIT_URL_RE)
    if submit_tokens:
        hits.append(_hit("submits_url", submit_tokens, 0.8))

    page = _page_prefix_hit(features.page_types, SUBMIT_PAGE_PREFIXES)
    if page:
        hits.append(_hit("submits_page_type", [f"page_type:{page}"], 0.8))
    cat = _category_marker_hit(features.page_categories, SUBMIT_CATEGORY_MARKERS)
    if cat and not page:
        hits.append(_hit("submits_page_type", [f"page_category:{cat}"], 0.7))

    if features.link_type == "form" or features.is_form:
        hits.append(_hit("submits_form", ["link_type=form"], 0.75))

    if profile_tokens and not discussion:
        hits.append(_hit("profile_no_message", profile_tokens + ["profile_no_message"], 0.86))

    return hits


_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _ipfs_cid_shape(value: str) -> bool:
    """Check common CIDv0/Base32 CIDv1 structure, without resolving any content."""
    if re.fullmatch(r"Qm[1-9A-HJ-NP-Za-km-z]{44}", value):
        number = 0
        for character in value:
            number = number * 58 + _BASE58.index(character)
        decoded = number.to_bytes((number.bit_length() + 7) // 8, "big")
        return len(decoded) == 34 and decoded[:2] == b"\x12\x20"
    if not re.fullmatch(r"b[a-z2-7]{6,200}", value):
        return False
    try:
        decoded = base64.b32decode(value[1:].upper() + "=" * (-(len(value) - 1) % 8))
    except (ValueError, binascii.Error):
        return False
    offset = 0
    header: list[int] = []
    # CIDv1: unsigned varints for version, codec, multihash code and digest size.
    for _ in range(4):
        number = 0
        for shift in range(0, 63, 7):
            if offset >= len(decoded):
                return False
            byte = decoded[offset]
            offset += 1
            number |= (byte & 0x7f) << shift
            if byte < 0x80:
                if shift and byte == 0:  # reject a nonminimal varint
                    return False
                header.append(number)
                break
        else:
            return False
    version, codec, _hash_code, digest_size = header
    return version == 1 and codec > 0 and 0 < digest_size == len(decoded) - offset


def _tza_gateway(host: str, path: str = "") -> bool:
    host = strip_www(host)
    if any(host.endswith(suffix) for suffix in WEB3_CORE_GATEWAY_SUFFIXES):
        return True
    # Same gateway already named above, in its documented path form. Never
    # treat an arbitrary host's /ipfs/ path, query value or landing page as web3.
    # https://docs.ipfs.tech/how-to/address-ipfs-on-web/#automatic
    parts = path.split("/", 3)
    return host == "dweb.link" and len(parts) >= 3 and parts[:2] == ["", "ipfs"] and _ipfs_cid_shape(parts[2])


def _core_crypto_tld(host: str) -> str | None:
    host = strip_www(host)
    for tld in sorted(WEB3_CORE_TLDS, key=len, reverse=True):
        if host.endswith(tld) or host == tld.lstrip("."):
            return tld
    return None


def agency_platform_lookup(donor_domain: str) -> Hit | None:
    """Extension point taxonomy-ext / document taxonomy-ext.

    There is no database; the agency document is unavailable. Do not invent a hit.
    """
    _ = donor_domain
    return None


# taxonomy-rule: ccTLDs of a market. A market not listed maps to its own code.
_MARKET_CCTLDS: dict[str, frozenset[str]] = {
    "RU": frozenset({"ru", "su", "xn--p1ai"}),
    "GB": frozenset({"uk"}),
}
_MARKET_ALIASES: dict[str, str] = {"UK": "GB"}
# Directory evidence a ccTLD can bind to a market: a catalogue listing or card
# (§4.3 "бизнес-каталог или листинг"), never a profile or a form alone (§5.2).
_DIRECTORY_URL_TOKENS = frozenset({"submit", "add_site", "listing", "company", "business", "directory", "vcard"})
# Hosts the spec names as global or social never become regional (§4.3, §3.3).
_NOT_REGIONAL_RULE_IDS = frozenset({"global_submit_host", "social_host", "mini_pbn_b501", "crowd_qa_host"})


def normalize_market(project_target_market: str | None) -> str | None:
    """An ISO 3166-1 alpha-2 market code, or None when the project gives none."""
    if not project_target_market:
        return None
    code = str(project_target_market).strip().upper()
    code = _MARKET_ALIASES.get(code, code)
    return code if len(code) == 2 and code.isascii() and code.isalpha() else None


def regional_matches_project_market(
    catalog_host: str, project_target_market: str | None
) -> bool:
    """taxonomy-rule: a named regional catalogue counts only for its own market."""
    market = normalize_market(project_target_market)
    return market is not None and REGIONAL_HOST_MARKETS.get(strip_www(catalog_host), None) == market


def _cctld(donor_domain: str) -> str:
    return strip_www(donor_domain).rsplit(".", 1)[-1].lower() if donor_domain else ""


def _directory_page_evidence(evidence: Iterable[str]) -> bool:
    """A directory or listing page type, or a directory category; never a profile page."""
    for token in evidence:
        value = token.split(":", 1)[1].lower() if ":" in token else ""
        if token.startswith("page_category:"):
            return True
        if token.startswith("page_type:") and (
            value.startswith("/directory") or value.startswith("/listing")
        ):
            return True
    return False


def bind_regional_to_market(
    hits: Iterable[Hit], donor_domain: str, project_target_market: str | None
) -> list[Hit]:
    """Keep regional only with a justified geographic match to the project (§4.3).

    A named catalogue of another market, or any when the project gives no
    market, is a directory submit (§5.2 "Сабмиты (Регион. при гео)"). A listing,
    card or profile on a donor in the market's ccTLD becomes regional; no
    geography is read from a domain without directory evidence.
    """
    market = normalize_market(project_target_market)
    out: list[Hit] = []
    for hit in hits:
        if hit.rule_id == "regional_host":
            host = next((e.split(":", 1)[1] for e in hit.evidence if e.startswith("host:")), "")
            if not regional_matches_project_market(host, market):
                out.append(_hit("regional_host_other_market",
                                [*hit.evidence, f"market:{market or 'none'}"], 0.8))
                continue
        out.append(hit)
    if market is None or any(h.category == "regional_directory" for h in out):
        return out
    # Only a donor that is otherwise a directory submit: a ccTLD never outranks
    # an article, a discussion, a profile or a named platform (§5.1, §5.2).
    if {h.category for h in out} - {"submits", "other"}:
        return out
    rule_ids = {h.rule_id for h in out}
    directory = any(
        (h.rule_id == "submits_page_type" and _directory_page_evidence(h.evidence))
        or (h.rule_id == "submits_url" and set(h.evidence) & _DIRECTORY_URL_TOKENS)
        for h in out
    )
    tld = _cctld(donor_domain)
    if (directory and "profile_no_message" not in rule_ids and not rule_ids & _NOT_REGIONAL_RULE_IDS
            and tld in _MARKET_CCTLDS.get(market, frozenset({market.lower()}))):
        out.append(_hit("regional_cctld", [f"cctld:{tld}", f"market:{market}"], 0.8))
    return out


def pick_primary(categories: Iterable[str]) -> str:
    found = {item for item in categories if item in CATEGORY_PRIORITY}
    if not found:
        return "other"
    return min(found, key=CATEGORY_PRIORITY.index)


def f_high_dr_zero_traffic(
    dr: float | None, traffic: float | None, positions: int | None
) -> float:
    """f() of the main anomaly in taxonomy-rule Without traffic the field is not scored."""
    dr, traffic = _optional_float(dr), _optional_float(traffic)
    positions = _optional_int(positions)
    if dr is None or traffic is None:
        return 0.0
    if dr < PBN_HIGH_DR or dr > 100:
        return 0.0
    if traffic < 0:
        return 0.0
    if traffic == 0:
        traffic_f = 1.0
    elif traffic <= PBN_NEAR_ZERO_TRAFFIC:
        traffic_f = 0.5
    else:
        return 0.0
    if positions is not None and positions > 0:
        traffic_f *= 0.85
    return traffic_f


def _as_unit(value: object) -> float:
    if value is True:
        return 1.0
    if value is False or value is None:
        return 0.0
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(number) or number <= 0:
        return 0.0
    return 1.0 if number >= 1 else number


def pbn_component_values(features: Mapping[str, object]) -> dict[str, float]:
    """Formula contributions; zero weight does not assert an observed zero."""
    return {
        "high_DR_zero_traffic": f_high_dr_zero_traffic(
            _optional_float(features.get("domain_rating_source")),
            _optional_float(
                features.get("traffic_domain", features.get("traffic"))
            ),
            _optional_int(features.get("positions")),
        ),
        "shared_ip_cclass_cluster": _as_unit(
            features.get("shared_ip_cclass_cluster")
        ),
        "whois_registrant_cluster": _as_unit(
            features.get("whois_registrant_cluster")
        ),
        "thin_templated_content": _as_unit(features.get("thin_templated_content")),
        "same_cms_theme_plugins": _as_unit(features.get("same_cms_theme_plugins")),
        "no_social_no_brand_search": _as_unit(
            features.get("no_social_no_brand_search")
        ),
        "cross_linking": _as_unit(
            features.get("cross_linking", features.get("money_site_only_outlinks"))
        ),
        "shared_analytics_adsense_id": _as_unit(
            features.get("shared_analytics_adsense_id")
        ),
    }


def compute_pbn_score(features: Mapping[str, object]) -> tuple[float, dict[str, float]]:
    """taxonomy-rule, weights sum to 1. Cluster layers without a graph score 0."""
    components = pbn_component_values(features)
    score = 0.0
    for name, weight in PBN_WEIGHTS.items():
        score += weight * components[name]
    return round(min(1.0, max(0.0, score)), 4), components


def _optional_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _optional_int(value: object) -> int | None:
    if _optional_float(value) is None:
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
