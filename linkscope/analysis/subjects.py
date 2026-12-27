# -*- coding: utf-8 -*-
"""Parse raw.json subjects into ``_SubjectIn``.

Do not replace ``_normalize_host`` with ``linkscope.sources.base.normalize_host``:
that helper strips www; this one keeps it and returns (domain, input_host).
Do not replace dofollow pair parsing with the source formatter: percent
text here is input, not output.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlparse


@dataclass
class _SubjectIn:
    domain: str
    input_host: str | None
    backlinks: float | None = None
    backlinks_year_ago: float | None = None
    referring_domains: float | None = None
    referring_domains_year_ago: float | None = None
    referring_domains_non_spam: float | None = None
    referring_domains_non_spam_year_ago: float | None = None
    url_rating: float | None = None
    domain_rating: float | None = None
    url_traffic: float | None = None
    keywords: float | None = None
    dofollow: float | None = None
    nofollow: float | None = None
    dofollow_sample_size: int | None = None
    dofollow_raw: str | None = None
    links_growth_given: float | None = None
    rd_growth_given: float | None = None
    rd_ns_growth_given: float | None = None
    domain_age_years: float | None = None
    indexed_pages: float | None = None
    raw_donors: list[dict[str, Any]] = field(default_factory=list)


def _allow_legacy_exact(raw: Mapping[str, Any]) -> bool:
    source = raw.get("source")
    source_block = source if isinstance(source, Mapping) else {}
    return source_block.get("file") == "sample-manual-analysis.xlsx"


def _client_identity(
    client_obj: Any,
) -> tuple[str, str | None, Mapping[str, Any], Any]:
    if client_obj is None:
        raise ValueError("raw.json has no client")
    client_token = client_obj if isinstance(client_obj, str) else (
        client_obj.get("domain") or client_obj.get("input_host") or client_obj.get("url")
    )
    if not client_token:
        raise ValueError("client has no domain")
    client_domain, client_host = _normalize_host(str(client_token))
    client_src = client_obj if isinstance(client_obj, Mapping) else {}
    if isinstance(client_obj, Mapping):
        extra_host = client_obj.get("input_host")
        if extra_host and not client_host:
            client_host = str(extra_host)
    return client_domain, client_host, client_src, client_token


def _competitor_identities(
    competitors_raw: Any,
) -> list[tuple[str, str | None, Mapping[str, Any]]]:
    identities: list[tuple[str, str | None, Mapping[str, Any]]] = []
    for item in competitors_raw:
        if isinstance(item, str):
            domain, host = _normalize_host(item)
            identities.append((domain, host, {}))
        elif isinstance(item, Mapping):
            token = item.get("domain") or item.get("input_host") or item.get("url")
            if not token:
                raise ValueError("competitor entry has no domain")
            domain, host = _normalize_host(str(token))
            if item.get("input_host") and not host:
                host = str(item["input_host"])
            identities.append((domain, host, item))
        else:
            raise ValueError(f"bad competitor entry: {item!r}")
    return identities


def _extract_subjects(raw: Mapping[str, Any]) -> tuple[_SubjectIn, list[_SubjectIn]]:
    domains = raw.get("domains")
    domains_block = domains if isinstance(domains, Mapping) else {}
    allow_legacy_exact = _allow_legacy_exact(raw)

    client_domain, client_host, client_src, client_token = _client_identity(raw.get("client"))
    competitor_tokens = _competitor_identities(raw.get("competitors") or [])

    client_row = domains_block.get(client_domain) or domains_block.get(str(client_token)) or {}
    client = _parse_subject(
        client_domain,
        client_host,
        client_src,
        client_row,
        allow_legacy_exact=allow_legacy_exact,
    )
    competitors = [
        _parse_subject(
            domain,
            host,
            obj,
            domains_block.get(domain) or {},
            allow_legacy_exact=allow_legacy_exact,
        )
        for domain, host, obj in competitor_tokens
    ]
    return client, competitors


def _parse_subject(
    domain: str,
    input_host: str | None,
    obj: Mapping[str, Any],
    row: Mapping[str, Any],
    *,
    allow_legacy_exact: bool,
) -> _SubjectIn:
    metrics = obj.get("metrics") if isinstance(obj.get("metrics"), Mapping) else {}
    merged: dict[str, Any] = {}
    if isinstance(row, Mapping):
        merged.update(row)
    merged.update({k: v for k, v in obj.items() if k != "metrics"})

    dofollow, nofollow, sample, raw_pair = _read_dofollow(merged, metrics)

    donors = []
    if isinstance(obj.get("donors"), list):
        donors = list(obj["donors"])
    elif isinstance(row.get("donors"), list):
        donors = list(row["donors"])

    return _SubjectIn(
        domain=domain,
        input_host=input_host,
        backlinks=_read_number(merged, metrics, "backlinks"),
        backlinks_year_ago=_read_number(merged, metrics, "backlinks_year_ago"),
        referring_domains=_read_number(merged, metrics, "referring_domains"),
        referring_domains_year_ago=_read_number(
            merged, metrics, "referring_domains_year_ago"
        ),
        referring_domains_non_spam=_read_exact_population_number(
            merged,
            metrics,
            "referring_domains_non_spam",
            allow_legacy_direct=allow_legacy_exact,
        ),
        referring_domains_non_spam_year_ago=_read_exact_population_number(
            merged,
            metrics,
            "referring_domains_non_spam_year_ago",
            allow_legacy_direct=allow_legacy_exact,
        ),
        url_rating=_read_number(merged, metrics, "url_rating"),
        domain_rating=_read_number(merged, metrics, "domain_rating"),
        url_traffic=_read_number(
            merged, metrics, "url_traffic", "organic_traffic", "traffic"
        ),
        keywords=_read_number(
            merged, metrics, "keywords", "organic_keywords_count"
        ),
        dofollow=dofollow,
        nofollow=nofollow,
        dofollow_sample_size=sample,
        dofollow_raw=raw_pair,
        links_growth_given=_read_number(
            merged, metrics, "links_growth", "links_growth_year"
        ),
        rd_growth_given=_read_number(
            merged,
            metrics,
            "referring_domains_growth",
            "referring_domains_growth_year",
            "donors_growth_year",
        ),
        rd_ns_growth_given=_read_number(
            merged,
            metrics,
            "referring_domains_growth_non_spam",
            "referring_domains_non_spam_growth_year",
            "donors_growth_non_spam",
        ),
        domain_age_years=_read_age(merged, obj),
        indexed_pages=_read_pages(merged, obj),
        raw_donors=donors,
    )


def _normalize_host(value: str) -> tuple[str, str | None]:
    text = value.strip()
    looks_url = "://" in text or "/" in text or text.startswith("www.")
    if not looks_url:
        return text, None
    parsed = urlparse(text if "://" in text else "https://" + text)
    host = (parsed.netloc or parsed.path.split("/")[0]).split(":")[0]
    host = host.strip().lower()
    if host != text.lower() or "/" in text:
        return host or text, text
    return host or text, None


def _read_number(
    row: Mapping[str, Any],
    metrics: Mapping[str, Any],
    *names: str,
) -> float | None:
    for name in names:
        for source in (metrics, row):
            if name not in source:
                continue
            value = source[name]
            parsed = _as_number(value)
            if parsed is not None:
                return parsed
    return None


def _as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Mapping):
        if value.get("available") is False:
            return None
        inner = value.get("value")
        if inner is None or isinstance(inner, bool):
            return None
        if isinstance(inner, (int, float)):
            return float(inner)
    return None


def _read_exact_population_number(
    row: Mapping[str, Any],
    metrics: Mapping[str, Any],
    name: str,
    *,
    allow_legacy_direct: bool,
) -> float | None:
    """Accept provenance-marked metrics or legacy manual scalar evidence."""
    metric = metrics.get(name)
    if isinstance(metric, Mapping):
        value = metric.get("value")
        if (
            metric.get("available") is not True
            or metric.get("basis") != "exact_population"
            or not isinstance(metric.get("source"), str)
            or not metric["source"].strip()
            or isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            return None
        return float(value)
    # The worked-example import predates raw.schema and stores explicitly
    # transcribed full-population values directly in its domain rows.
    if not allow_legacy_direct:
        return None
    direct = row.get(name)
    if isinstance(direct, int) and not isinstance(direct, bool) and direct >= 0:
        return float(direct)
    return None


def _read_age(row: Mapping[str, Any], obj: Mapping[str, Any]) -> float | None:
    direct = _as_number(row.get("domain_age_years"))
    if direct is not None:
        return direct
    block = obj.get("domain_age") or row.get("domain_age")
    if isinstance(block, Mapping):
        if block.get("available") is False:
            return None
        return _as_number(block.get("age_years"))
    return _as_number(block)


def _read_pages(row: Mapping[str, Any], obj: Mapping[str, Any]) -> float | None:
    direct = _as_number(row.get("indexed_pages"))
    if direct is not None:
        return direct
    block = obj.get("indexed_pages") or row.get("indexed_pages")
    if isinstance(block, Mapping):
        if block.get("available") is False:
            return None
        return _as_number(block.get("count"))
    return _as_number(block)


def _read_dofollow(
    row: Mapping[str, Any], metrics: Mapping[str, Any]
) -> tuple[float | None, float | None, int | None, str | None]:
    raw_pair = row.get("dofollow_nofollow")
    raw_str = raw_pair if isinstance(raw_pair, str) else None
    df = _as_number(row.get("dofollow_share"))
    nf = _as_number(row.get("nofollow_share"))
    if df is None or nf is None:
        parsed = _parse_dofollow_pair(raw_str)
        if parsed:
            df, nf = parsed
    sample_block = metrics.get("dofollow_sample") or row.get("dofollow_sample")
    sample_size = None
    if isinstance(sample_block, Mapping) and sample_block.get("available") is not False:
        d_count = sample_block.get("dofollow_count")
        n_count = sample_block.get("nofollow_count")
        sample_size = sample_block.get("sample_size")
        if isinstance(d_count, (int, float)) and isinstance(n_count, (int, float)):
            total = float(d_count) + float(n_count)
            if total > 0 and df is None:
                df = float(d_count) / total
                nf = float(n_count) / total
        if isinstance(sample_size, bool) or sample_size is None:
            sample_size = None
        else:
            sample_size = int(sample_size)
    return df, nf, sample_size, raw_str


def _parse_dofollow_pair(text: str | None) -> tuple[float, float] | None:
    if not text or "/" not in text:
        return None
    left, right = text.split("/", 1)
    try:
        return _parse_percent(left), _parse_percent(right)
    except ValueError:
        return None


def _parse_percent(text: str) -> float:
    cleaned = text.strip().replace("%", "").replace(" ", "").replace(",", ".")
    value = float(cleaned)
    if value > 1:
        value /= 100.0
    return value
