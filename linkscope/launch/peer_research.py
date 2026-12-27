"""Private, source-bound business-peer research; the Ahrefs checkpoint stays intact.

The final seal commits successful research. Partial records never authorize a
selection, even when its recommendations happen to belong to the original pool.
These local unsigned bindings preserve the ordinary session integrity boundary.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
import stat
from typing import Any, Callable
from urllib.parse import urlsplit

from linkscope.launch import session_protocol as protocol
from linkscope.launch.automatic_selection import _evidence, select_peers, validate_pool
from linkscope.launch.inputs import LaunchError, _constant, _pairs, domain, local_path
from linkscope.launch.spec import competitors, fingerprint, note

MAX_URL_CHARS = 2048
_URL_CHARS = r"[^\s\"'<>\\`|{}\[\]()]"
_URL_LIKE = re.compile(
    r"(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://" + _URL_CHARS + "*"
    r"|(?<![\w.@/-])www\." + _URL_CHARS + "+"
    r"|(?<![\w:/])//[a-z0-9]" + _URL_CHARS + "*"
)
_LINK_URL = re.compile(r"(?i)https?://[^\s\"'<>\\`|{}\[\]()]+")
_RAW_URL = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*:)?//[^\s<>\"']+")
_SECRET = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?:ant-)?|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{20,}"
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"
    r"|eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r"|-----BEGIN[ -](?:(?:RSA|EC|OPENSSH)[ -])?PRIVATE[ -]KEY-----"
)


def _url_tokens(text: str) -> list[str]:
    tokens = [match.rstrip(".,;:!?") for match in _URL_LIKE.findall(text)]
    tokens += [match.rstrip(".,;:!?") for match in _LINK_URL.findall(text)]
    return list(dict.fromkeys(tokens))


def _url_host(netloc: str) -> str:
    hostinfo = netloc.rpartition("@")[2]
    if hostinfo.startswith("["):
        host = hostinfo[1:hostinfo.find("]")] if "]" in hostinfo else ""
    else:
        host = hostinfo.partition(":")[0]
    return "".join(char.lower() if char.isascii() else char for char in host).rstrip(".")


def _url_key(url: str) -> tuple[str, str, int | None, str] | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = _url_host(parts.netloc)
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    if (parts.scheme.lower(), port) in (("http", 80), ("https", 443)):
        port = None
    return parts.scheme.lower(), host, port, parts.path.rstrip("/") or "/"


def _web_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS:
        return None
    candidate = value.strip().rstrip(".,;:!?")
    try:
        parts = urlsplit(candidate)
        valid = (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
        )
    except ValueError:
        return None
    if not valid or any(ord(char) < 33 for char in candidate):
        return None
    return candidate


def _observed(url: Any, search_urls: frozenset[str] | set[str]) -> bool:
    key = _url_key(url) if isinstance(url, str) and _web_url(url) is not None else None
    return key is not None and any(_url_key(item) == key for item in search_urls)


def _safe_text(
    value: Any, limit: int, web_url: Callable[[Any], str | None]
) -> tuple[str, bool, bool]:
    if not isinstance(value, str):
        return "", False, False
    clean = " ".join(value.split())
    redacted = bool(_SECRET.search(value))
    try:
        for offset in range(0, len(clean), 872):
            note(clean[offset:offset + 1000])
    except LaunchError:
        redacted = True
    redacted = redacted or any(
        web_url("https:" + match.group() if match.group().startswith("//") else match.group())
        is None
        for match in _RAW_URL.finditer(value)
    )
    clean = "[redacted]" if redacted else value
    return clean[:limit], redacted, len(clean) > limit

ASSESSMENT = "peer-pool-assessment.json"
RESPONSE = "peer-research-response.json"
SEAL = "peer-research-binding.json"
FILES = (ASSESSMENT, RESPONSE, SEAL)
# Private, write-once: the one correction of an invalid research answer (never a selection basis).
CORRECTION = "peer-research-correction.json"
_IDENTITY = {"launch_sha256", "pool_sha256", "client_domain", "country_code"}
# Fixed safe codes naming the first failed contract check of a model answer.
REFUSALS = frozenset({
    "answer_not_object", "answer_fields", "decision_unknown", "recommendations_not_list",
    "recommendation_count", "recommendation_fields", "recommendation_fit", "recommendation_domain",
    "recommendation_unavailable", "recommendation_evidence", "recommendation_evidence_unobserved",
    "recommendation_evidence_source", "recommendation_rationale", "recommendation_text_url",
    "recommendation_unobserved_claim", "recommendations_not_unique", "evidence_reference_count",
    "evidence_mismatch", "evidence_unobserved", "answer_unverifiable"})
MAX_CORRECTION_URLS = 256
_PINNED = re.compile(r"claude-[a-z0-9]+(?:[-.][a-z0-9]+)*")  # the research operation's pinned actual model
MAX_CORRECTION_BYTES = 60_000


class OutputRefused(LaunchError):
    """One named contract check refused a model answer; reason and index are fixed safe values."""

    def __init__(self, reason: str, message: str, index: int | None = None):
        super().__init__(message)
        self.reason, self.index = reason, index


def _signature(value):
    return (value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
            value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _marker(path: Path):
    info = Path(str(path) + ".ready").lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size:
        raise ValueError
    return _signature(info)


def read_bound(path: Path, *, ready: bool = True, max_bytes: int = protocol.MAX_BYTES) -> tuple[Any, str]:
    """Parse and hash the same stable bytes, explicitly checking commit markers."""
    try:
        path = local_path(path)
        marker = _marker(path) if ready else None
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > max_bytes:
            raise ValueError
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            payload = stream.read(max_bytes + 1)
            after = os.fstat(stream.fileno())
        if (len(payload) != before.st_size or _signature(before) != _signature(opened)
                or _signature(opened) != _signature(after) or _signature(after) != _signature(path.lstat())
                or (ready and marker != _marker(path))):
            raise ValueError
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
        json.dumps(value, allow_nan=False)
        return value, hashlib.sha256(payload).hexdigest()
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise LaunchError("Peer research artifact is missing, uncommitted, aliased or changed.") from None


def present(run: Path, name: str) -> bool:
    return any(os.path.lexists(run / suffix) for suffix in (name, name + ".ready"))


def active(run: Path) -> bool:
    return any(present(run, name) for name in FILES)


def identity(current: dict, pool: dict) -> dict:
    return {"launch_sha256": fingerprint(current), "pool_sha256": fingerprint(pool),
            "client_domain": current["domain"], "country_code": current["country_code"]}


def eligible_count(current: dict, pool: dict) -> int:
    return sum(row.get("selectable") is not False for row in validate_pool(pool, current).values())


def assessment(current: dict, pool: dict, origin: str) -> dict:
    row = {"version": 1, "artifact_kind": "business_peer_pool_assessment", **identity(current, pool),
           "origin": origin, "eligible_count": eligible_count(current, pool), "decision": {"decision": "insufficient"}}
    validate_assessment(current, pool, row)
    return row


def validate_assessment(current: dict, pool: dict, row: Any) -> None:
    count = eligible_count(current, pool)
    if (not isinstance(row, dict) or set(row) != _IDENTITY | {"version", "artifact_kind", "origin", "eligible_count", "decision"}
            or type(row["version"]) is not int or row["version"] != 1 or row["artifact_kind"] != "business_peer_pool_assessment"
            or any(row[key] != value for key, value in identity(current, pool).items())
            or type(row["eligible_count"]) is not int or row["eligible_count"] != count
            or row["decision"] != {"decision": "insufficient"}
            or row["origin"] != ("pool_cardinality" if count < 3 else "model_insufficient")):
        raise LaunchError("Peer pool assessment is foreign or invalid.")


def _checked(reason: str, index: int, check, *args):
    """Run one canonical validator; its own message is kept, the refusal gets a fixed code."""
    try:
        return check(*args)
    except OutputRefused:
        raise
    except LaunchError as error:
        raise OutputRefused(reason, str(error), index) from None


def _research_row(row: Any, allowed: dict, observed_urls: list[str], index: int = 0) -> dict:
    message = "Researched peers need business-model and market evidence."
    if not isinstance(row, dict) or set(row) != {"domain", "business_model_fit", "market_fit", "rationale", "evidence"}:
        raise OutputRefused("recommendation_fields", message, index)
    if row["business_model_fit"] is not True or row["market_fit"] is not True:
        raise OutputRefused("recommendation_fit", message, index)
    host = _checked("recommendation_domain", index, domain, row["domain"])
    if host in allowed and allowed[host].get("selectable") is False:
        raise OutputRefused("recommendation_unavailable",
                            "An unavailable original candidate cannot enter research selection.", index)
    evidence = _checked("recommendation_evidence", index, _evidence, row["evidence"], host)
    public = [item["reference"] for item in evidence if item["kind"] == "public_evidence"]
    message = "Peer research evidence was not observed or misstates its source."
    if not public or any(not _observed(url, set(observed_urls)) for url in public):
        raise OutputRefused("recommendation_evidence_unobserved", message, index)
    if any(item["kind"] == "ahrefs_candidate" for item in evidence if host not in allowed):
        raise OutputRefused("recommendation_evidence_source", message, index)
    rationale = _checked("recommendation_rationale", index, note, row["rationale"])
    texts = [rationale, *(item["observation"] for item in evidence),
             *(item["reference"] for item in evidence if item["kind"] == "supplied_context")]
    for text in texts:
        for url in _url_tokens(text):
            _checked("recommendation_text_url", index, _evidence,
                     [{"kind": "public_evidence", "reference": url, "observation": "Observed resource."}], host)
            if not _observed(url, set(observed_urls)):
                raise OutputRefused("recommendation_unobserved_claim",
                                    "Peer research contains an unobserved web claim.", index)
    return {"domain": host, "business_model_fit": True, "market_fit": True,
            "rationale": rationale, "evidence": evidence}


def _recommendations(current: dict, pool: dict, payload: Any, observed_urls: Any) -> dict:
    allowed = validate_pool(pool, current)
    if (not isinstance(payload, dict) or set(payload) != {"client_domain", "country_code", "pool_sha256", "recommendations"}
            or any(payload[key] != identity(current, pool)[key] for key in ("client_domain", "country_code", "pool_sha256"))):
        raise LaunchError("Researched peers are not bound to this client, market and checkpoint.")
    if (not isinstance(observed_urls, list) or len(observed_urls) > 24
            or any(not isinstance(url, str) for url in observed_urls)
            or observed_urls != sorted(set(observed_urls))):
        raise OutputRefused("evidence_reference_count", "Peer research observations are invalid.")
    rows = payload["recommendations"]
    if not isinstance(rows, list) or len(rows) != 3:
        raise OutputRefused("recommendation_count", "Peer research requires exactly three recommendations.")
    normalized = [_research_row(row, allowed, observed_urls, index) for index, row in enumerate(rows)]
    references = {item["reference"] for row in normalized for item in row["evidence"] if item["kind"] == "public_evidence"}
    if sorted(references) != observed_urls:
        raise OutputRefused("evidence_mismatch", "Peer research must retain exactly its used public observations.")
    selected = _checked("recommendations_not_unique", None, competitors,
                        [row["domain"] for row in normalized], current["domain"])
    return {"version": 2, "launch_sha256": fingerprint(current), "pool_sha256": fingerprint(pool),
            "selection_status": "web_research_derived", "operator_confirmed": False,
            "competitors": selected, "recommendations": normalized}


def payload(current: dict, pool: dict, recommendations: list) -> dict:
    return {"client_domain": current["domain"], "country_code": current["country_code"],
            "pool_sha256": fingerprint(pool), "recommendations": recommendations}


def response(current: dict, pool: dict, assessment_hash: str, status: str,
             recommendations: list | None = None, search_urls: frozenset[str] = frozenset()) -> dict:
    """Only the host passes actual structured-result observations to this writer."""
    rows = recommendations or []
    references = sorted({item.get("reference") for row in rows for item in row.get("evidence", [])
                         if isinstance(item, dict) and item.get("kind") == "public_evidence"
                         and isinstance(item.get("reference"), str)})
    if status == "selected":
        # Contract shape first, so a malformed answer gets its precise refusal; then the unweakened
        # rule that every public reference was actually returned by WebSearch.
        selected = _recommendations(current, pool, payload(current, pool, rows), references)
        if any(not _observed(url, search_urls) for url in references):
            raise OutputRefused("evidence_unobserved", "Peer research references were not returned by WebSearch.")
        rows = selected["recommendations"]
    return {"version": 1, "artifact_kind": "business_peer_web_research", **identity(current, pool),
            "assessment_sha256": assessment_hash, "status": status,
            "recommendations": rows, "observed_urls": references if status == "selected" else []}


def read_state(run: Path, current: dict, pool: dict) -> tuple[dict, dict | None, dict[str, str]]:
    """Assessment alone is pending, never admission; every other partial state refuses."""
    assessed, digest = read_bound(run / ASSESSMENT)
    validate_assessment(current, pool, assessed)
    hashes = {ASSESSMENT: digest}
    if not present(run, RESPONSE):
        if present(run, SEAL):
            raise LaunchError("Peer research seal has no response.")
        return assessed, None, hashes
    result, digest = read_bound(run / RESPONSE)
    fields = _IDENTITY | {"version", "artifact_kind", "assessment_sha256", "status", "recommendations", "observed_urls"}
    if (not isinstance(result, dict) or set(result) != fields or type(result["version"]) is not int or result["version"] != 1
            or result["artifact_kind"] != "business_peer_web_research"
            or any(result[key] != value for key, value in identity(current, pool).items())
            or result["assessment_sha256"] != hashes[ASSESSMENT]
            or result["status"] not in ("selected", "insufficient", "unbacked", "invalid")):
        raise LaunchError("Peer research response is foreign or invalid.")
    if result["status"] == "selected":
        _recommendations(current, pool, payload(current, pool, result["recommendations"]), result["observed_urls"])
    elif result["recommendations"] != [] or result["observed_urls"] != [] or present(run, SEAL):
        raise LaunchError("Failed peer research cannot contain a selection or seal.")
    hashes[RESPONSE] = digest
    return assessed, result, hashes


def _sanitized(value: Any, depth: int = 0) -> Any:
    """The parsed answer with credential-shaped or oversized strings removed (private copy only)."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        clean = {}
        for number, (key, item) in enumerate(list(value.items())[:16]):
            # Keys of a malformed answer are untrusted model text too.
            text, redacted, _ = _safe_text(str(key), 64, _web_url)
            text = "[redacted-%d]" % number if redacted or not text else text
            clean[text if text not in clean else "%s-%d" % (text[:56], number)] = _sanitized(item, depth + 1)
        return clean
    if isinstance(value, list):
        return [_sanitized(item, depth + 1) for item in value[:16]]
    if isinstance(value, str):
        text, redacted, truncated = _safe_text(value, 1000, _web_url)
        return "[redacted]" if redacted else text + ("…" if truncated else "")
    return value if value is None or type(value) in (bool, int) else None


def correction(current: dict, pool: dict, assessment_hash: str, refusal: dict, observed_urls: Any,
               previous: Any, search_completed: bool, remaining: float, model: str | None = None) -> dict | None:
    """The one correction's private basis, or None when it cannot be bounded (no correction then)."""
    urls = sorted(observed_urls)
    row = {"version": 1, "artifact_kind": "business_peer_research_correction", **identity(current, pool),
           "assessment_sha256": assessment_hash, "refusal": refusal, "observed_urls": urls,
           "previous_answer": _sanitized(previous), "search_completed": search_completed is True,
           "remaining_seconds": remaining, "model": model}
    if len(json.dumps(row, ensure_ascii=True, sort_keys=True).encode()) > MAX_CORRECTION_BYTES:
        row["previous_answer"] = None  # the refusal code and observations matter more
    try:
        validate_correction(current, pool, assessment_hash, row)
    except LaunchError:
        return None
    return row


def validate_correction(current: dict, pool: dict, assessment_hash: str, row: Any) -> None:
    fields = _IDENTITY | {"version", "artifact_kind", "assessment_sha256", "refusal", "observed_urls",
                          "previous_answer", "search_completed", "remaining_seconds", "model"}
    refusal = row.get("refusal") if isinstance(row, dict) else None
    urls = row.get("observed_urls") if isinstance(row, dict) else None
    remaining = row.get("remaining_seconds") if isinstance(row, dict) else None
    if (not isinstance(row, dict) or set(row) != fields or type(row["version"]) is not int or row["version"] != 1
            or row["artifact_kind"] != "business_peer_research_correction"
            or any(row[key] != value for key, value in identity(current, pool).items())
            or row["assessment_sha256"] != assessment_hash
            or not isinstance(refusal, dict) or set(refusal) != {"reason", "index"} or refusal["reason"] not in REFUSALS
            or not (refusal["index"] is None or (type(refusal["index"]) is int and 0 <= refusal["index"] < 64))
            or not isinstance(urls, list) or len(urls) > MAX_CORRECTION_URLS
            or any(not isinstance(url, str) or not 0 < len(url) <= 2048 for url in urls) or urls != sorted(set(urls))
            or type(row["search_completed"]) is not bool
            or type(remaining) not in (int, float) or not math.isfinite(remaining) or not 0 < remaining <= 21600
            or not (row["model"] is None or (isinstance(row["model"], str) and len(row["model"]) <= 120
                                             and _PINNED.fullmatch(row["model"])))
            or len(json.dumps(row, ensure_ascii=True, sort_keys=True).encode()) > MAX_CORRECTION_BYTES):
        raise LaunchError("Peer research correction is foreign or invalid.")


def read_correction(run: Path, current: dict, pool: dict, assessment_hash: str) -> dict | None:
    if not present(run, CORRECTION):
        return None
    row, _ = read_bound(run / CORRECTION)
    validate_correction(current, pool, assessment_hash, row)
    return row


def seal(run: Path, current: dict, pool: dict) -> None:
    """Commit only a validated completed result; existing seals are never replaced."""
    _, result, hashes = read_state(run, current, pool)
    if result is None or result["status"] != "selected":
        raise LaunchError("Incomplete peer research cannot be sealed.")
    selected = _recommendations(current, pool, payload(current, pool, result["recommendations"]), result["observed_urls"])
    protocol.new_record(run / SEAL, {"version": 1, "artifact_kind": "business_peer_research_binding",
                                   **identity(current, pool), "assessment_sha256": hashes[ASSESSMENT],
                                   "research_sha256": hashes[RESPONSE], "selection_sha256": fingerprint(selected)})
    resolve(run, current, pool, payload(current, pool, result["recommendations"]))


def resolve(run: Path, current: dict, pool: dict, requested: Any) -> tuple[dict, dict[str, str]]:
    """Canonical admission/replay shared by adapter, driver, session and continuation."""
    if not active(run):
        return select_peers(current, pool, requested), {}
    _, result, hashes = read_state(run, current, pool)
    if result is None or result["status"] != "selected" or requested != payload(current, pool, result["recommendations"]):
        raise LaunchError("Peer selection has no complete matching research basis.")
    selected = _recommendations(current, pool, requested, result["observed_urls"])
    binding, digest = read_bound(run / SEAL)
    expected = {"version": 1, "artifact_kind": "business_peer_research_binding", **identity(current, pool),
                "assessment_sha256": hashes[ASSESSMENT], "research_sha256": hashes[RESPONSE],
                "selection_sha256": fingerprint(selected)}
    if binding != expected or type(binding.get("version")) is not int:
        raise LaunchError("Peer research binding changed.")
    hashes[SEAL] = digest
    return selected, hashes
