# -*- coding: utf-8 -*-
"""Module 2: deterministic donor classifier . MVP 1-4, no LLM.

Public: classify(source, taxonomy=b501, ...) -> classified.json
  input:  donors[] from raw.json, or a donor list plus subject_domain
  output: design/schemas/classified.schema.json
          one live-link row per (subject_domain, donor_domain); policy, policy

taxonomy b501 (default, TZ 6.2а): WEB 3.0 = named self-serve hosts;
  mini-PBN parked as submits/mini_pbn (no enum type).
taxonomy tza: WEB 3.0 = taxonomy rules; Medium = articles/web2_property.
policy is open: do not pick a silent winner. method=rule, model_version=null.

Must not: invent gold metrics or agency hosts (lookup is always None,
policy), recompute spam (use Ahrefs is_spam policy), run ML/LLM, or
treat 0.90 precision as a runtime gate .
Unknown = other policy. placement / is_sitewide are flags, not a type.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import re
import ipaddress
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from linkscope.modules.classify_rules import (
    CATEGORIES,
    CATEGORY_PRIORITY,
    CLUSTER_MIN_SIZE,
    COVERAGE_FLOOR,
    DEFAULT_TAXONOMY,
    HOMEPAGE_INDEX,
    HOMEPAGE_PATHS,
    MINI_PBN_PARKED_AS,
    MINI_PBN_SUBCATEGORY,
    OTHER_SHARE_THRESHOLD,
    PAGE_EVIDENCE_CATEGORIES,
    PAGE_EVIDENCE_CONFIDENCE,
    PAGE_EVIDENCE_RULE_ID,
    PAGE_EVIDENCE_SCOPES,
    PBN_AUTO_THRESHOLD,
    PBN_REVIEW_LOW,
    PBN_WEIGHTS,
    RULES_VERSION,
    SCHEMA_VERSION,
    SITEWIDE_PAGE_THRESHOLD,
    TAXONOMIES,
    TAXONOMY_CORE,
    TAXONOMY_EXTENDED,
    Hit,
    LinkFeatures,
    agency_platform_lookup,
    apply_host_and_url_rules,
    compute_pbn_score,
    is_free_or_platform_host,
    pick_primary,
    bind_regional_to_market,
    rule_count,
    strip_www,
)
from linkscope.pipeline.status import DiagnosticCode
from linkscope.modules.pbn_evidence import PbnEvidenceBinding, bind_pbn_evidence

CLASSIFICATION_CATEGORIES = CATEGORIES
METHOD = "rule"
# TZ 6.4 / 15.2: PBN precision only when >= 30 candidates per run.
PBN_PRECISION_MIN_CANDIDATES = 30
METRIC_MACRO_F1 = "macro_f1"
METRIC_PBN_PRECISION = "pbn_precision"
PageEvidence = Mapping[tuple[str, str], Sequence[Mapping[str, Any]]]
PAGE_EVIDENCE_SUPPRESSED = "page_evidence:suppressed:articles:mini_pbn_b501"

def classify(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    taxonomy: str = DEFAULT_TAXONOMY,
    subject_domain: str | None = None,
    run_id: str | None = None,
    produced_at: str | None = None,
    project_target_market: str | None = None,
    gold_labels: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    pbn_evidence: Mapping[str, Any] | None = None,
    page_evidence: PageEvidence | None = None,
) -> dict[str, Any]:
    """Build classified.json. source: raw.json, one profile, or a donor list.

    page_evidence (opt-in, default None; contract classify-page-evidence v1) maps (subject_domain, donor_domain) to
    items {category, scope, evidence} that a reviewed producer admitted (the run's live donor reads, contract
    donor-reads v1). A whole item enters the donor's hits and the existing priority; a partial one only adds its type
    after the existing ones. None or {} gives today's document exactly. A malformed item, or a key naming no donor
    this call builds, is a ValueError.

    pbn_evidence optionally supplies the offline pbn-evidence v1 sidecar. Its
    source/run/row bindings and observation freshness are checked at produced_at.
    This route scores only validated observations, never unbound legacy extras.
    Per-term availability remains in evidence tokens and the sidecar audit API.
    """
    taxonomy = _normalize_taxonomy(taxonomy)
    items = _page_evidence_items(page_evidence)
    subjects = _subjects_from_source(source, subject_domain)
    if run_id is None:
        run_id = str(source.get("run_id") or "local") if isinstance(source, Mapping) else "local"
    if not run_id:
        run_id = "local"
    if produced_at is None:
        # A fresh bound capture can include microseconds. Rounding evaluation
        # down to a whole second would incorrectly make that capture future.
        produced_at = (datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                       if pbn_evidence is not None else _now())

    pbn_binding = None if pbn_evidence is None else bind_pbn_evidence(
        source, pbn_evidence, run_id=run_id, now=produced_at,
        resolve_donor=resolve_donor_domain, subject_domain=subject_domain,
    )

    rows, partial_subjects = _classify_subjects(
        subjects,
        taxonomy=taxonomy,
        project_target_market=project_target_market,
        page_evidence=items,
        pbn_binding=pbn_binding,
    )
    unmatched = set(items) - {(row["subject_domain"], row["donor_domain"]) for row in rows}
    if unmatched:
        raise ValueError(f"page_evidence names {len(unmatched)} donor(s) this call does not build")
    diagnostics = _diagnostics(rows, partial_subjects, gold_labels=gold_labels)
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "produced_at": produced_at,
        "diagnostics": diagnostics,
        "donors": rows,
    }


def classify_raw(
    raw: Mapping[str, Any],
    *,
    taxonomy: str = DEFAULT_TAXONOMY,
    run_id: str | None = None,
    produced_at: str | None = None,
    project_target_market: str | None = None,
    gold_labels: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    pbn_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return classify(
        raw,
        taxonomy=taxonomy,
        run_id=run_id,
        produced_at=produced_at,
        project_target_market=project_target_market,
        gold_labels=gold_labels,
        pbn_evidence=pbn_evidence,
    )


def classify_donors(
    donors: Sequence[Mapping[str, Any]],
    *,
    subject_domain: str,
    taxonomy: str = DEFAULT_TAXONOMY,
    project_target_market: str | None = None,
) -> list[dict[str, Any]]:
    document = classify(
        donors,
        subject_domain=subject_domain,
        taxonomy=taxonomy,
        project_target_market=project_target_market,
    )
    return list(document["donors"])


def other_share(rows: Sequence[Mapping[str, Any]]) -> float:
    if not rows:
        return 0.0
    other = sum(1 for row in rows if row.get("primary_category") == "other")
    return other / len(rows)


def coverage(rows: Sequence[Mapping[str, Any]]) -> float:
    """classified_not_other / n. Empty profile = 1.0: there is nothing to divide by."""
    if not rows:
        return 1.0
    return 1.0 - other_share(rows)


def _normalize_taxonomy(taxonomy: str) -> str:
    value = (taxonomy or "").strip().lower()
    aliases = {
        "extended": TAXONOMY_EXTENDED,
        "core": TAXONOMY_CORE,
        "b501": TAXONOMY_EXTENDED,
        "b5-01": TAXONOMY_EXTENDED,
        "tza": TAXONOMY_CORE,
        "tz-a": TAXONOMY_CORE,
    }
    mapped = aliases.get(value, value)
    if mapped not in TAXONOMIES:
        raise ValueError(f"unknown taxonomy: {taxonomy!r}; expected core|extended")
    return mapped


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _subjects_from_source(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    subject_domain: str | None,
) -> list[tuple[str, list[Mapping[str, Any]]]]:
    if isinstance(source, Sequence) and not isinstance(source, (str, bytes, Mapping)):
        if not subject_domain:
            raise ValueError("subject_domain is required when source is a donor list")
        return [(subject_domain, list(source))]

    if not isinstance(source, Mapping):
        raise TypeError("source must be a mapping or a sequence of donors")

    if "client" in source or "competitors" in source:
        subjects: list[tuple[str, list[Mapping[str, Any]]]] = []
        client = source.get("client") or {}
        if isinstance(client, Mapping) and client.get("domain"):
            subjects.append((str(client["domain"]), list(client.get("donors") or [])))
        for competitor in source.get("competitors") or []:
            if isinstance(competitor, Mapping) and competitor.get("domain"):
                subjects.append(
                    (str(competitor["domain"]), list(competitor.get("donors") or []))
                )
        return subjects

    domain = str(source.get("domain") or source.get("subject_domain") or subject_domain or "")
    if source.get("donors") is not None:
        if not domain:
            raise ValueError("subject_domain is required")
        return [(domain, list(source.get("donors") or []))]

    raise ValueError("source is not raw.json, a subject profile, or a donor list")


def _classify_subjects(
    subjects: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    taxonomy: str,
    project_target_market: str | None,
    page_evidence: PageEvidence | None = None,
    pbn_binding: PbnEvidenceBinding | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    partial: list[str] = []
    for domain, donors in subjects:
        classified, missing_spam = _classify_subject(
            domain,
            donors,
            taxonomy=taxonomy,
            project_target_market=project_target_market,
            page_evidence=page_evidence,
            pbn_binding=pbn_binding,
        )
        rows.extend(classified)
        if missing_spam:
            partial.append(domain)
    rows.sort(key=lambda item: (item["subject_domain"], item["donor_domain"]))
    return rows, partial


def _classify_subject(
    subject_domain: str,
    donors: Sequence[Mapping[str, Any]],
    *,
    taxonomy: str,
    project_target_market: str | None,
    page_evidence: PageEvidence | None = None,
    pbn_binding: PbnEvidenceBinding | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    mapping_rows = [row for row in donors if isinstance(row, Mapping)]
    skipped_no_url = len(mapping_rows) != len(donors)
    live = [row for row in mapping_rows if _is_live(row)]
    clusters = _build_clusters(live)
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in live:
        donor_domain = resolve_donor_domain(row)
        if not donor_domain:
            skipped_no_url = True
            continue
        grouped[donor_domain].append(row)

    missing_spam = skipped_no_url
    result: list[dict[str, Any]] = []
    for donor_domain, group in grouped.items():
        record, spam_unknown = _classify_group(
            subject_domain,
            donor_domain,
            group,
            taxonomy=taxonomy,
            clusters=clusters,
            project_target_market=project_target_market,
            page_items=(page_evidence or {}).get((subject_domain, donor_domain), ()),
            pbn_binding=pbn_binding,
        )
        result.append(record)
        if spam_unknown:
            missing_spam = True
    result.sort(key=lambda item: item["donor_domain"])
    return result, missing_spam


def _is_live(row: Mapping[str, Any]) -> bool:
    if not isinstance(row, Mapping):
        return False
    if row.get("is_lost") is True:
        return False
    if row.get("is_redirect_lost") is True:
        return False
    return True


def resolve_donor_domain(row: Mapping[str, Any]) -> str:
    """Donor: free-platform subdomain, or root_name_source / host."""
    if not isinstance(row, Mapping):
        return ""
    host = _host_of(row)
    if host and is_free_or_platform_host(host):
        return host
    root = row.get("root_name_source")
    if isinstance(root, str) and root.strip():
        return strip_www(root)
    return host


def _host_of(row: Mapping[str, Any]) -> str:
    if not isinstance(row, Mapping):
        return ""
    url = row.get("url_from") or ""
    if isinstance(url, str) and url.strip():
        host = _hostname_of(url.strip())
        if host:
            return host
    name = row.get("name_source")
    if isinstance(name, str) and name.strip():
        host = _hostname_of(name.strip())
        if host:
            return host
    root = row.get("root_name_source")
    if isinstance(root, str):
        return strip_www(root)
    return ""


def _ensure_scheme(url: str) -> str:
    if "://" in url:
        return url
    return "https://" + url


def _safe_urlparse(url: str):
    """urlparse without ValueError (IPv6 "[", NFKC '﹫', ...)."""
    try:
        return urlparse(url)
    except ValueError:
        return None


def _hostname_of(url: str) -> str:
    parsed = _safe_urlparse(_ensure_scheme(url))
    if parsed is None:
        return ""
    try:
        host = parsed.hostname
    except ValueError:
        return ""
    return strip_www(host) if host else ""


def extract_features(row: Mapping[str, Any], donor_domain: str) -> LinkFeatures:
    if not isinstance(row, Mapping):
        row = {}
    url = str(row.get("url_from") or "")
    # Parse syntax before normalizing unreserved characters. Escaped reserved
    # delimiters must not manufacture query, fragment or path-rule boundaries.
    parsed = _safe_urlparse(_ensure_scheme(url)) if url else urlparse("")
    if parsed is None:
        parsed = urlparse("")
    path = _rule_path(parsed.path) or "/"
    powered = row.get("powered_by") or []
    if isinstance(powered, str):
        powered_seq = (powered,)
    else:
        powered_seq = tuple(str(item) for item in powered if item)
    page_types = _split_paths(row.get("page_type_source"))
    page_cats = _split_paths(row.get("page_category_source"))
    link_type = row.get("link_type")
    link_type_s = str(link_type) if link_type else None
    is_form = link_type_s == "form" or row.get("is_form") is True
    placement = detect_placement(url, row.get("is_root_source"))
    return LinkFeatures(
        host=_host_of(row),
        donor_domain=donor_domain,
        path=path,
        query=parsed.query or "",
        fragment=parsed.fragment or "",
        url_from=url,
        placement=placement,
        is_content=_optional_bool(row.get("is_content")),
        page_types=page_types,
        page_categories=page_cats,
        powered_by=powered_seq,
        link_type=link_type_s,
        is_root_source=_optional_bool(row.get("is_root_source")),
        is_ugc=_optional_bool(row.get("is_ugc")),
        is_dofollow=_optional_bool(row.get("is_dofollow")),
        is_form=is_form,
    )


def detect_placement(url_from: str, is_root_source: object = None) -> str:
    """homepage only for a root or index path of url_from.

    Ahrefs documents is_root_source as "the referring domain name is a root
    domain name": a property of the host, not of the page. It is accepted for
    compatibility and never makes an inner page a homepage.
    """
    if not url_from:
        return "inner"
    parsed = _safe_urlparse(_ensure_scheme(str(url_from)))
    if parsed is None:
        return "inner"
    path = _rule_path(parsed.path) or "/"
    if path in HOMEPAGE_PATHS or HOMEPAGE_INDEX.fullmatch(path):
        return "homepage"
    return "inner"


def _rule_path(path: str) -> str:
    """Normalize escaped unreserved characters without inventing path boundaries."""
    unreserved = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"

    # Escaped query/fragment payloads sometimes carry nested destination paths.
    # Keep the escaped delimiter itself: dropping it would invent an end-of-path
    # boundary for /forum%3Fpayload or /profile%23notes.
    marker = re.search(r"(?i)%3f|%23", path)
    if marker is not None:
        path = path[: marker.end()]

    def replace(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in unreserved else "%" + match.group(1).upper()

    return re.sub(r"%([0-9a-fA-F]{2})", replace, path)


def _split_paths(value: object) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if item)
    return tuple(part.strip() for part in str(value).split(",") if part.strip())


def _optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return None


def _cluster_keys(row: Mapping[str, Any]) -> dict[str, str | None]:
    """Coincidence becomes a legacy cluster only with explicit reviewed scope.

    Standard raw donors carry none of these fields. New collection evidence
    belongs in pbn-evidence v1; these scope checks protect older custom inputs
    from treating shared services or a generic CMS name as private ownership.
    """
    ip = _qualified_identity(row, ("ip_source",), "dedicated")
    if ip is not None:
        try:
            ip = str(ipaddress.ip_address(ip))
        except ValueError:
            ip = None
    cms = _qualified_identity(row, ("cms_fingerprint",), "specific_configuration")
    if cms is not None and not re.fullmatch(r"[0-9a-f]{64}", cms):
        cms = None  # a named product/theme alone is not a configuration fingerprint
    return {
        "ip": ip,
        # Ahrefs class_c is "the number of unique class_c subnets linking to the
        # referring page", an integer count, not a subnet: equal counts are not a
        # shared network, so it never keys a cluster.
        "class_c": None,
        "whois": _qualified_identity(row, ("whois_registrant", "rdap_registrant"), "registrant"),
        "analytics": _qualified_identity(row, ("analytics_id", "adsense_id"), "owner_account"),
        "cms": cms,
    }


def _qualified_identity(row: Mapping[str, Any], names: tuple[str, ...], scope: str) -> str | None:
    observations = [(_str_or_none(row.get(name)), row.get(name + "_scope")) for name in names
                    if row.get(name) is not None]
    if not observations or any(value is None or qualification != scope for value, qualification in observations):
        return None
    values = {value for value, _ in observations}
    return next(iter(values)) if len(values) == 1 else None


def _build_clusters(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, set[str]]]:
    """Only consistent qualified identities from each live donor enter clusters."""
    buckets = {kind: defaultdict(set) for kind in ("ip", "class_c", "whois", "analytics", "cms")}
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        domain = resolve_donor_domain(row)
        if domain and _is_live(row):
            grouped[domain].append(row)
    for domain, group in grouped.items():
        keys, _ = _group_cluster_keys(group)
        for kind, key in keys.items():
            if key:
                buckets[kind][key].add(domain)
    return {key: dict(value) for key, value in buckets.items()}


_IDENTITY_COMPONENTS = {
    "ip": (("ip_source",), "dedicated", "shared_ip_cclass_cluster"),
    "whois": (("whois_registrant", "rdap_registrant"), "registrant", "whois_registrant_cluster"),
    "analytics": (("analytics_id", "adsense_id"), "owner_account", "shared_analytics_adsense_id"),
    "cms": (("cms_fingerprint",), "specific_configuration", "same_cms_theme_plugins"),
}


def _group_cluster_keys(group: Sequence[Mapping[str, Any]]) -> tuple[dict[str, str | None], tuple[str, ...]]:
    """A contradictory qualification cannot disappear when another row is picked."""
    per_row = [_cluster_keys(row) for row in group]
    keys: dict[str, str | None] = {"class_c": None}
    conflicts = []
    for kind, (names, scope, component) in _IDENTITY_COMPONENTS.items():
        qualified = {item[kind] for item in per_row if item[kind] is not None}
        observations = []
        for row in group:
            for name in names:
                value = _str_or_none(row.get(name))
                if value is None:
                    continue
                if kind == "ip":
                    try:
                        value = str(ipaddress.ip_address(value))
                    except ValueError:
                        pass
                observations.append((value, row.get(name + "_scope")))
        reviewed = bool(qualified) or any(label == scope for _, label in observations)
        disagreement = len({value for value, _ in observations}) > 1 or any(
            label is not None and label != scope for _, label in observations
        )
        if reviewed and disagreement:
            keys[kind] = None
            conflicts.append(component)
        else:
            keys[kind] = next(iter(qualified)) if len(qualified) == 1 else None
    return keys, tuple(conflicts)


def _str_or_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _cluster_flag(
    clusters: Mapping[str, Mapping[str, set[str]]],
    kind: str,
    key: str | None,
    donor_domain: str,
) -> float:
    if not key:
        return 0.0
    members = clusters.get(kind, {}).get(key, set())
    if donor_domain not in members:
        return 0.0
    return 1.0 if len(members) >= CLUSTER_MIN_SIZE else 0.0


def _pbn_feature_map(
    representative: Mapping[str, Any],
    donor_domain: str,
    clusters: Mapping[str, Mapping[str, set[str]]],
) -> dict[str, object]:
    features: dict[str, object] = {}
    for key in (
        "domain_rating_source",
        "traffic_domain",
        "traffic",
        "positions",
        "thin_templated_content",
        "no_social_no_brand_search",
        "cross_linking",
        "money_site_only_outlinks",
        "shared_ip_cclass_cluster",
        "whois_registrant_cluster",
        "same_cms_theme_plugins",
        "shared_analytics_adsense_id",
    ):
        if key in representative and representative[key] is not None:
            features[key] = representative[key]
    keys = _cluster_keys(representative)
    for feature, kinds in (
        ("shared_ip_cclass_cluster", ("ip", "class_c")),
        ("whois_registrant_cluster", ("whois",)),
        ("shared_analytics_adsense_id", ("analytics",)),
        ("same_cms_theme_plugins", ("cms",)),
    ):
        flag = max(_cluster_flag(clusters, kind, keys[kind], donor_domain) for kind in kinds)
        if flag and feature not in features:
            features[feature] = flag
    return features


def _representative(group: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """Canonical ordering: content+dofollow, then UR, page traffic, early first_seen."""

    def key(row: Mapping[str, Any]) -> tuple:
        content_follow = 0 if row.get("is_content") is True and row.get("is_dofollow") is True else 1
        ur = -_num(row.get("url_rating_source"))
        page_traffic = row.get("traffic")
        traffic = -_num(row.get("traffic_page") if page_traffic is None else page_traffic)
        first_seen = str(row.get("first_seen") or "9999-12-31")
        # Vendor response ordering is not evidence. Equal-ranked rows have a
        # stable tie-break while every original row remains in its donor group.
        tie = json.dumps(dict(row), sort_keys=True, ensure_ascii=False, default=str)
        return (content_follow, ur, traffic, first_seen, str(row.get("url_from") or ""), tie)

    return min(group, key=key)


def _num(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)  # type: ignore[arg-type]
        return number if math.isfinite(number) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _group_pbn_score(
    group: Sequence[Mapping[str, Any]], donor_domain: str,
    clusters: Mapping[str, Mapping[str, set[str]]],
) -> tuple[float, dict[str, float], tuple[str, ...]]:
    """Retain legacy custom evidence from every live attributable donor row.

    The DR/traffic anomaly is evaluated within a row before aggregation: values
    from unrelated observations cannot fabricate a pair. For an explicitly
    observed term, disagreement takes the conservative value and leaves a trace.
    An absent field does not vote zero and cannot erase another row's evidence.
    """
    observed: dict[str, list[float]] = defaultdict(list)
    aliases = {"cross_linking": ("cross_linking", "money_site_only_outlinks")}
    for row in group:
        features = _pbn_feature_map(row, donor_domain, clusters)
        _, parts = compute_pbn_score(features)
        for term, value in parts.items():
            if term == "high_DR_zero_traffic":
                traffic = row.get("traffic_domain", row.get("traffic"))
                rating = row.get("domain_rating_source")
                present = (_pbn_observed_number(rating) and float(rating) <= 100
                           and _pbn_observed_number(traffic))
            else:
                present = any(_pbn_observed_strength(features.get(key)) for key in aliases.get(term, (term,)))
            if present:
                observed[term].append(value)
    parts = {term: min(observed[term]) if observed[term] else 0.0 for term in PBN_WEIGHTS}
    _, identity_conflicts = _group_cluster_keys(group)
    for term in identity_conflicts:
        parts[term] = 0.0
    conflicts = tuple(term for term in PBN_WEIGHTS if len(set(observed[term])) > 1 or term in identity_conflicts)
    score = round(sum(PBN_WEIGHTS[term] * value for term, value in parts.items()), 4)
    return score, parts, conflicts


def _pbn_observed_number(value: object) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        number = float(value)  # type: ignore[arg-type]
        return math.isfinite(number) and number >= 0
    except (TypeError, ValueError, OverflowError):
        return False


def _pbn_observed_strength(value: object) -> bool:
    return isinstance(value, bool) or _pbn_observed_number(value)


def _bound_pbn_tokens(diagnostics: Mapping[str, Any], parts: Mapping[str, float]) -> list[str]:
    """Finite per-term states distinguish absent observations from measured zero."""
    tokens = ["pbn_evidence:contract=pbn-evidence-v1",
              f"pbn_evidence:source_sha256={diagnostics['source_sha256']}"]
    for term in PBN_WEIGHTS:
        item = diagnostics["terms"][term]
        state = item["state"]
        support = ("supporting" if parts[term] > 0 else "non_supporting") if state == "observed" else "unavailable"
        tokens.extend((f"pbn_evidence:{term}:state={state}:support={support}",
                       f"pbn_evidence:{term}:reason={item['reason']}"))
    return tokens


def _classify_group(
    subject_domain: str,
    donor_domain: str,
    group: Sequence[Mapping[str, Any]],
    *,
    taxonomy: str,
    clusters: Mapping[str, Mapping[str, set[str]]],
    project_target_market: str | None,
    page_items: Sequence[Mapping[str, Any]] = (),
    pbn_binding: PbnEvidenceBinding | None = None,
) -> tuple[dict[str, Any], bool]:
    representative = _representative(group)
    all_hits: list[Hit] = []
    for row in group:
        features = extract_features(row, donor_domain)
        all_hits.extend(apply_host_and_url_rules(features, taxonomy))
        agency = agency_platform_lookup(donor_domain)
        if agency is not None:
            all_hits.append(agency)

    pbn_tokens: list[str] = []
    if pbn_binding is None:
        pbn_score, pbn_parts, pbn_conflicts = _group_pbn_score(group, donor_domain, clusters)
        pbn_tokens = [f"pbn_evidence:legacy_conflict={name}" for name in pbn_conflicts]
    else:
        pbn_features = pbn_binding.donor_features(subject_domain, donor_domain, group)
        pbn_score, pbn_parts = compute_pbn_score(pbn_features)
        pbn_diagnostics = pbn_binding.donor_diagnostics(subject_domain, donor_domain)
        pbn_tokens = _bound_pbn_tokens(pbn_diagnostics, pbn_parts)
        pbn_conflicts = tuple(name for name, item in pbn_diagnostics["terms"].items() if item["state"] == "conflict")
    pbn_review = PBN_REVIEW_LOW <= pbn_score < PBN_AUTO_THRESHOLD
    if pbn_score >= PBN_AUTO_THRESHOLD:
        evidence = [f"pbn:{name}={value:.2f}" for name, value in pbn_parts.items() if value]
        evidence.append(f"pbn_score={pbn_score:.2f}")
        all_hits.append(
            Hit(
                category="pbn",
                subcategory=None,
                evidence=tuple(evidence),
                confidence=max(0.85, pbn_score),
                rule_id="pbn_score",
            )
        )

    # whole-page evidence is a hit like any rule's, before the binding; the mini-PBN rule removes article hits
    # (a /blog/ URL must not erase the package distinction), and it removes page ones the same way, leaving a trace
    mini_pbn = any(hit.rule_id == "mini_pbn_b501" for hit in all_hits)
    suppressed = mini_pbn and any(item["category"] == "articles" for item in page_items)
    page_items = [item for item in page_items if not (mini_pbn and item["category"] == "articles")]
    all_hits.extend(_page_hits(page_items))
    all_hits = bind_regional_to_market(all_hits, donor_domain, project_target_market)

    primary, all_categories, subcategory, confidence, evidence, review = _reduce_hits(
        all_hits, pbn_review=pbn_review
    )
    if primary == "other":
        evidence = _other_evidence(group, all_hits, pbn_review=pbn_review)
    if pbn_score >= PBN_AUTO_THRESHOLD and "articles" in all_categories:
        subcategory = subcategory or "article"

    placement = detect_placement(
        str(representative.get("url_from") or ""),
        representative.get("is_root_source"),
    )
    is_sitewide = _sitewide(group, representative)
    is_spam, spam_unknown = _spam_flag(group)
    needs_review = review or pbn_review or bool(pbn_conflicts)
    if primary != "other" and confidence < 0.6:
        needs_review = True

    record = {
        "subject_domain": subject_domain,
        "donor_domain": donor_domain,
        "primary_category": primary,
        "all_categories": all_categories,
        "subcategory": subcategory,
        "placement": placement,
        "is_spam": is_spam,
        "is_sitewide": is_sitewide,
        "confidence": round(confidence, 4),
        "pbn_score": pbn_score,
        "needs_human_review": needs_review,
        "evidence": [*evidence, *pbn_tokens],
        "method": METHOD,
        "rules_version": RULES_VERSION,
        "model_version": None,
    }
    _add_partial_page_evidence(record, page_items)
    if suppressed and PAGE_EVIDENCE_SUPPRESSED not in record["evidence"]:
        record["evidence"] = [*record["evidence"], PAGE_EVIDENCE_SUPPRESSED]  # the item's only trace; nothing else
    return record, spam_unknown


def _page_evidence_items(value: object) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The opt-in page evidence, shape-checked and in a canonical order (scope, category, evidence), so the result
    never depends on the order of the items or of the mapping. None is no evidence."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("page_evidence must be a mapping of (subject_domain, donor_domain) to items")
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, items in value.items():
        if not (isinstance(key, tuple) and len(key) == 2 and all(isinstance(part, str) and part for part in key)):
            raise ValueError("a page_evidence key must be a (subject_domain, donor_domain) pair of strings")
        if not isinstance(items, (list, tuple)) or not items:
            raise ValueError("page_evidence items must be a non-empty list or tuple")
        out[key] = sorted((_page_item(item) for item in items),
                          key=lambda item: (item["scope"], item["category"], item["evidence"]))
    return out


def _page_item(item: object) -> dict[str, Any]:
    if not isinstance(item, Mapping) or set(item) != {"category", "scope", "evidence"}:
        raise ValueError("a page_evidence item must have exactly category, scope and evidence")
    category, scope, evidence = item["category"], item["scope"], item["evidence"]
    if not isinstance(category, str) or category not in PAGE_EVIDENCE_CATEGORIES:
        raise ValueError(f"page_evidence category must be one of {PAGE_EVIDENCE_CATEGORIES}")
    if not isinstance(scope, str) or scope not in PAGE_EVIDENCE_SCOPES:
        raise ValueError(f"page_evidence scope must be one of {PAGE_EVIDENCE_SCOPES}")
    if not isinstance(evidence, (list, tuple)) or not evidence or not all(
            isinstance(token, str) and token for token in evidence):
        raise ValueError("page_evidence evidence must be a non-empty list of non-empty strings")
    return {"category": category, "scope": scope, "evidence": tuple(evidence)}


def _page_hits(items: Sequence[Mapping[str, Any]]) -> list[Hit]:
    """Whole-page items as hits: the existing reduction and priority decide what they change."""
    return [
        Hit(
            category=item["category"],
            subcategory=None,
            evidence=("page_evidence:whole", *item["evidence"]),
            confidence=PAGE_EVIDENCE_CONFIDENCE,
            rule_id=PAGE_EVIDENCE_RULE_ID,
            needs_review=True,
        )
        for item in items
        if item["scope"] == "whole"
    ]


def _add_partial_page_evidence(record: dict[str, Any], items: Sequence[Mapping[str, Any]]) -> None:
    """A partly read page adds its type after the existing ones and its evidence; it never replaces or demotes the
    primary (a competitor beyond the bound cannot be seen), so the primary stays first."""
    partial = [item for item in items if item["scope"] == "partial"]
    if not partial:
        return
    named = {item["category"] for item in partial}
    added = [name for name in CATEGORY_PRIORITY if name in named and name not in record["all_categories"]]
    record["all_categories"] = [*record["all_categories"], *added]
    tokens = [token for item in partial for token in (f"page_evidence:partial:{item['category']}", *item["evidence"])]
    seen = set(record["evidence"])
    record["evidence"] = [*record["evidence"], *(token for token in dict.fromkeys(tokens) if token not in seen)]


def _other_evidence(
    group: Sequence[Mapping[str, Any]], hits: Sequence[Hit], *, pbn_review: bool,
) -> list[str]:
    """Why a donor is other, stated from its rows; never a category or a guess.

    One reason: no rule found any signal, or signals were found and none gave a
    category (an agency-platform hit, whose category is other, or a PBN score in
    the review band); those signals' own evidence follows. Then the page facts
    the rows carry: whether Ahrefs gave a page type, and where the link sits
    (is_content: true, false, mixed across rows, or unknown when no row has a boolean).
    """
    signals = list(dict.fromkeys(token for hit in hits for token in hit.evidence))
    if pbn_review:
        signals.append("pbn_review_band")
    reason = "other_reason:signals_not_retained" if signals else "other_reason:no_category_signal"
    has_page_type = any(row.get("page_type_source") for row in group)
    content = {value for row in group if isinstance(value := row.get("is_content"), bool)}
    placement = {frozenset({True}): "is_content:true", frozenset({False}): "is_content:false"}.get(
        frozenset(content), "is_content:mixed" if content else "is_content:unknown")
    return [reason, *signals, "page_type:present" if has_page_type else "page_type:none", placement]


def _reduce_hits(
    hits: Sequence[Hit], *, pbn_review: bool
) -> tuple[str, list[str], str | None, float, list[str], bool]:
    if not hits or not any(hit.category in CATEGORY_PRIORITY for hit in hits):
        return "other", ["other"], None, 0.0, [], False

    ordered = sorted(
        hits,
        key=lambda item: (CATEGORY_PRIORITY.index(item.category), -item.confidence,
                          item.rule_id, item.subcategory or "", item.evidence),
    )
    by_category: dict[str, list[Hit]] = defaultdict(list)
    for hit in ordered:
        by_category[hit.category].append(hit)
    primary = pick_primary(by_category)
    supporting = by_category.get(primary, [])
    if not supporting:
        return "other", ["other"], None, 0.0, [], False

    best = max(supporting, key=lambda hit: hit.confidence)
    subcategory = _hit_subcategory(primary, best.subcategory, by_category)
    unique_cats = [name for name in CATEGORY_PRIORITY if name != "other" and name in by_category]
    if primary not in unique_cats:
        unique_cats.insert(0, primary)

    evidence = list(dict.fromkeys(token for hit in ordered for token in hit.evidence))
    review = any(hit.needs_review for hit in supporting) or pbn_review
    return primary, unique_cats, subcategory, best.confidence, evidence, review


def _hit_subcategory(
    primary: str, default: str | None, by_category: Mapping[str, Sequence[Hit]],
) -> str | None:
    """Resolve only cross-category qualifiers; never re-rank confidence winners."""
    articles = by_category.get("articles", ())
    crowd = by_category.get("crowd", ())
    if primary == "pbn":
        if articles:
            return "article"
        if crowd:
            return crowd[0].subcategory or "crowd"
    if primary == "web3" and crowd:
        return "crowd"
    if primary == "regional_directory" and articles:
        return "article"
    return default


def _sitewide(
    group: Sequence[Mapping[str, Any]], representative: Mapping[str, Any]
) -> bool:
    if any(row.get("is_sitewide") is True for row in group):
        return True
    if representative.get("is_sitewide") is True:
        return True
    pages = {
        str(row.get("url_from") or "")
        for row in group
        if row.get("url_from")
    }
    return len(pages) >= SITEWIDE_PAGE_THRESHOLD


def _spam_flag(group: Sequence[Mapping[str, Any]]) -> tuple[bool, bool]:
    """is_spam only from Ahrefs. Missing field -> false and API_PARTIAL_DATA."""
    flags = [row.get("is_spam") for row in group]
    if any(flag is True for flag in flags):
        return True, False
    if all(flag is False for flag in flags):
        return False, False
    return False, True


def _diag(
    code: DiagnosticCode,
    *,
    detail: str,
    metric: str | None = None,
    subjects: Sequence[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code.value, "detail": detail}
    if metric:
        item["metric"] = metric
    if subjects is not None:
        item["subjects"] = list(subjects)
    return item


def _labelled_gold_absent(gold_labels: object) -> bool:
    """No labelled sample: no custom catalog is provided, gold was not passed."""
    if gold_labels is None:
        return True
    if isinstance(gold_labels, Mapping):
        return len(gold_labels) == 0
    if isinstance(gold_labels, (str, bytes)):
        return True
    try:
        return len(gold_labels) == 0  # type: ignore[arg-type]
    except TypeError:
        return True


def _is_pbn_candidate(row: Mapping[str, Any]) -> bool:
    if row.get("primary_category") == "pbn":
        return True
    try:
        score = float(row.get("pbn_score") or 0.0)
    except (TypeError, ValueError):
        return False
    return score >= PBN_REVIEW_LOW


def pbn_candidate_count(rows: Sequence[Mapping[str, Any]]) -> int:
    """Donors with primary_category=pbn or pbn_score >= the review threshold ."""
    return sum(1 for row in rows if _is_pbn_candidate(row))


def _acceptance_not_measured(
    rows: Sequence[Mapping[str, Any]],
    *,
    gold_labels: object = None,
) -> list[dict[str, Any]]:
    """NOT_MEASURED for macro_f1 / pbn_precision. No F1 or precision figures."""
    items: list[dict[str, Any]] = []
    empty = not rows
    if _labelled_gold_absent(gold_labels):
        if empty:
            detail = (
                "macro_f1: нет размеченной выборки / нет базы площадок; "
                "доноров нет, измерять не на чем"
            )
        else:
            detail = (
                "macro_f1: нет размеченной выборки / нет базы площадок"
            )
        items.append(
            _diag(
                DiagnosticCode.NOT_MEASURED,
                detail=detail,
                metric=METRIC_MACRO_F1,
            )
        )
    n_pbn = pbn_candidate_count(rows)
    if n_pbn < PBN_PRECISION_MIN_CANDIDATES:
        if empty:
            detail = (
                "pbn_precision: доноров нет, измерять не на чем "
                f"(кандидатов {n_pbn} < {PBN_PRECISION_MIN_CANDIDATES})"
            )
        else:
            detail = (
                f"pbn_precision: PBN-кандидатов {n_pbn} < "
                f"{PBN_PRECISION_MIN_CANDIDATES}, метрика не измеряется"
            )
        items.append(
            _diag(
                DiagnosticCode.NOT_MEASURED,
                detail=detail,
                metric=METRIC_PBN_PRECISION,
            )
        )
    return items


def _diagnostics(
    rows: Sequence[Mapping[str, Any]],
    partial_subjects: Sequence[str],
    *,
    gold_labels: object = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if rows:
        by_subject: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in rows:
            by_subject[str(row["subject_domain"])].append(row)

        other_subjects = [
            domain
            for domain, group in by_subject.items()
            if other_share(group) > OTHER_SHARE_THRESHOLD
        ]
        share = other_share(rows)
        if share > OTHER_SHARE_THRESHOLD:
            items.append(
                _diag(
                    DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD,
                    subjects=other_subjects,
                    detail=(
                        f"other_share={share:.4f} > {OTHER_SHARE_THRESHOLD:.2f}; "
                        "на MVP 1-4 порог other_share заведомо бьётся"
                    ),
                )
            )

        cov = coverage(rows)
        if cov < COVERAGE_FLOOR:
            low_subjects = [
                domain
                for domain, group in by_subject.items()
                if coverage(group) < COVERAGE_FLOOR
            ]
            items.append(
                _diag(
                    DiagnosticCode.LOW_CLASSIFICATION_COVERAGE,
                    subjects=low_subjects,
                    detail=(
                        f"coverage={cov:.4f} < {COVERAGE_FLOOR:.2f} "
                        "(classified_not_other / n)"
                    ),
                )
            )

    items.extend(_acceptance_not_measured(rows, gold_labels=gold_labels))

    if partial_subjects:
        detail = (
            "is_spam или url_from отсутствует на части строк"
            if not rows
            else "is_spam не пришёл из Ahrefs, в записи записан false"
        )
        items.append(
            _diag(
                DiagnosticCode.API_PARTIAL_DATA,
                subjects=list(partial_subjects),
                detail=detail,
            )
        )
    return items


__all__ = [
    "CLASSIFICATION_CATEGORIES",
    "COVERAGE_FLOOR",
    "DEFAULT_TAXONOMY",
    "METHOD",
    "METRIC_MACRO_F1",
    "METRIC_PBN_PRECISION",
    "MINI_PBN_PARKED_AS",
    "MINI_PBN_SUBCATEGORY",
    "OTHER_SHARE_THRESHOLD",
    "PBN_AUTO_THRESHOLD",
    "PBN_PRECISION_MIN_CANDIDATES",
    "PBN_REVIEW_LOW",
    "PBN_WEIGHTS",
    "RULES_VERSION",
    "SCHEMA_VERSION",
    "TAXONOMY_CORE",
    "TAXONOMY_EXTENDED",
    "classify",
    "classify_donors",
    "classify_raw",
    "compute_pbn_score",
    "coverage",
    "detect_placement",
    "extract_features",
    "other_share",
    "pbn_candidate_count",
    "resolve_donor_domain",
    "rule_count",
]
