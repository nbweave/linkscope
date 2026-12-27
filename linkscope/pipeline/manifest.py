# -*- coding: utf-8 -*-
"""Versioned provenance guard for resumable pipeline output directories.

The manifest is written before a source is constructed or called.  A directory
may therefore be resumed only when its effective inputs and implementation
fingerprint still match.  Secret-bearing values are redacted, never hashed or
persisted.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.pipeline._binding_lifecycle import (
    BINDING_LIFECYCLE_VERSION as BINDING_LIFECYCLE_VERSION,
    BINDING_REQUIRED as BINDING_REQUIRED,
    BINDING_UNBOUND as BINDING_UNBOUND,
    CHECKPOINT_FRESH as CHECKPOINT_FRESH,
    CHECKPOINT_VERSION as CHECKPOINT_VERSION,
    REPORT_BINDING_CHECKPOINT_KEY as REPORT_BINDING_CHECKPOINT_KEY,
    REPORT_BINDING_LIFECYCLE_KEY as REPORT_BINDING_LIFECYCLE_KEY,
    BindingIdentity as _BindingIdentity,
    BindingLifecycle as _BindingLifecycle,
    CheckpointState as _CheckpointState,
    checkpoint_declaration as _checkpoint_declaration,
    decode_binding_lifecycle as _decode_binding_lifecycle,
    lifecycle_declaration as _lifecycle_declaration,
)
from linkscope.pipeline.delivery_policy import DEFAULT_DELIVERY_LEVEL
from linkscope.pipeline.io import load_json, write_json_atomic
from linkscope.pipeline.logging import is_secret_name
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.stages import STAGE_ORDER, PipelineError, stage_path
from linkscope.sources.base import normalize_host

MANIFEST_VERSION = "1.0.0"
MANIFEST_NAME = "run-manifest.json"
MANIFEST_RUN_MODES: tuple[str, ...] = ("client", "reference_only")
MANIFEST_HASH_KEYS: tuple[str, ...] = (
    "domain_sha256",
    "competitors_sha256",
    "source_sha256",
    "settings_sha256",
    "page_checks_sha256",
    "delivery_level_sha256",
    "schema_sha256",
    "code_sha256",
)
# Lifecycle wire constants remain compatibility re-exports. The pure codec owns
# their shape; this adapter owns manifest identity, I/O and write-failure policy.
_REDACTED = "[REDACTED]"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_COMPONENT_INSTANCES: dict[int, tuple[Any, str]] = {}


class ManifestMismatchError(RuntimeError):
    """Existing outputs belong to a different effective run."""


class BindingLifecycleError(RuntimeError):
    """The report-binding lifecycle declaration cannot be recorded durably."""


def normalize_competitors(
    domain: str,
    competitors: Sequence[str] | None,
) -> list[str] | None:
    """Normalize explicit competitors exactly as a provenance input.

    ``None`` means auto-selection and stays distinct from an explicit list.
    Duplicates and the client domain are removed while the supplied order is
    retained because that order is visible in the workbook.
    """
    if competitors is None:
        return None
    client = normalize_host(domain)
    seen: set[str] = set()
    result: list[str] = []
    for raw in competitors:
        host = normalize_host(str(raw))
        if not host or host == client or host in seen:
            continue
        seen.add(host)
        result.append(host)
    return result


def _normalize_exact_budget(value: Any) -> int:
    """Normalize the exact non-spam row ceiling. Zero, the default, disables it."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        raise PipelineError("exact_nonspam_row_budget must be an integer")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PipelineError(
            "exact_nonspam_row_budget must be an integer"
        ) from exc
    if not number.is_finite() or number != number.to_integral_value():
        raise PipelineError("exact_nonspam_row_budget must be an integer")
    parsed = int(number)
    if parsed < 0:
        raise PipelineError("exact_nonspam_row_budget must be >= 0")
    return parsed


def _extract_source_budget_value(source: Any) -> tuple[bool, Any]:
    """Extract (is_present, raw_value) for exact_nonspam_row_budget from source or wrapper."""
    current = source
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if hasattr(current, "exact_nonspam_row_budget"):
            return True, getattr(current, "exact_nonspam_row_budget")
        candidate = (
            getattr(current, "_source", None)
            or getattr(current, "source", None)
            or getattr(current, "_wrapped", None)
            or getattr(current, "wrapped", None)
            or getattr(current, "_delegate", None)
            or getattr(current, "delegate", None)
        )
        current = candidate
    return False, None


def _bind_source_budget_descriptor(descriptor: dict[str, Any], source: Any) -> None:
    is_present, raw_budget = _extract_source_budget_value(source)
    if is_present:
        descriptor["exact_nonspam_row_budget"] = _normalize_exact_budget(raw_budget)


def source_descriptor(source: Any) -> dict[str, Any]:
    """Stable, non-secret identity for a source string or injected object."""
    if source is None:
        descriptor = source_descriptor("fixture")
        descriptor["selection"] = "library_default"
        return descriptor
    if isinstance(source, str):
        key = source.strip().lower()
        aliases = {
            "": "fixture",
            "offline": "fixture",
            "manual_example": "manual",
            "live": "ahrefs",
        }
        kind = aliases.get(key, key)
        descriptor: dict[str, Any] = {"kind": kind}
        if kind == "fixture":
            from linkscope.sources.fixture_catalog import list_fixture_files

            descriptor["fixture_payload_sha256"] = _tree_hash(
                list(list_fixture_files("healthy").values()), suffixes={".json"}
            )
        elif kind == "manual":
            manual = (
                _REPO_ROOT
                / "tests"
                / "fixtures"
                / "manual_example"
                / "raw.json"
            )
            descriptor["fixture_payload_sha256"] = _tree_hash(
                [manual], suffixes={".json"}
            )
        return descriptor

    cls = type(source)
    descriptor: dict[str, Any] = {
        "kind": f"{cls.__module__}.{cls.__qualname__}",
    }
    # Only known non-secret provenance fields are inspected.  Never serialize
    # __dict__: AhrefsSource intentionally contains the live API key there.
    for public, private in (
        ("case", "case"),
        ("plan", "_plan"),
        ("row_limits", "_row_limits"),
        ("field_cost_mode", "_field_cost_mode"),
    ):
        value = getattr(source, private, None)
        if value is None:
            continue
        descriptor[public] = _safe(value)
    _bind_source_budget_descriptor(descriptor, source)
    raw = getattr(source, "_raw", None)
    if raw is not None:
        descriptor["fixture_payload_sha256"] = _hash_value(raw)
    elif descriptor.get("case") in {"healthy", "empty", "partial"}:
        from linkscope.sources.fixture_catalog import list_fixture_files

        files = list(list_fixture_files(str(descriptor["case"])).values())
        descriptor["fixture_payload_sha256"] = _tree_hash(
            files, suffixes={".json"}
        )
    return descriptor


def build_run_manifest(
    *,
    domain: str,
    competitors: Sequence[str] | None,
    source: Any,
    settings: PipelineSettings,
    page_checks: Sequence[Mapping[str, Any]] | None,
    reference_mode: bool,
    run_id: str,
    delivery_level: str | None = None,
    donor_reads_policy_sha256: str | None = None,
) -> dict[str, Any]:
    """Build the canonical manifest without touching a source or the network."""
    normalized_domain = normalize_host(domain)
    normalized_competitors = normalize_competitors(domain, competitors)
    source_info = source_descriptor(source)
    settings_info = settings_descriptor(settings)
    if donor_reads_policy_sha256 is not None and (
        (settings_info.get("donor_reads") or {}).get("policy_sha256") != donor_reads_policy_sha256
    ):
        raise PipelineError("donor reads policy sha256 does not match this code's policy")
    checks_info = _safe(list(page_checks) if page_checks is not None else None)
    run_mode = "reference_only" if reference_mode else "client"
    delivery_info = (
        DEFAULT_DELIVERY_LEVEL if delivery_level is None else str(delivery_level)
    )

    hashes = {
        "domain_sha256": _hash_value(normalized_domain),
        "competitors_sha256": _hash_value(normalized_competitors),
        "source_sha256": _hash_value(source_info),
        "settings_sha256": _hash_value(settings_info),
        "page_checks_sha256": _hash_value(checks_info),
        "delivery_level_sha256": _hash_value(delivery_info),
        "schema_sha256": _tree_hash(
            [_REPO_ROOT / "design" / "schemas"], suffixes={".json"}
        ),
        "code_sha256": _tree_hash(
            [_REPO_ROOT / "linkscope"], suffixes={".py"}, exclude_parts={"tests"}
        ),
    }
    fingerprint_payload = {
        "manifest_version": MANIFEST_VERSION,
        "run_mode": run_mode,
        **hashes,
    }
    return {
        "manifest_version": MANIFEST_VERSION,
        "fingerprint": _hash_value(fingerprint_payload),
        "created_by_run_id": run_id,
        "run_mode": run_mode,
        "client_output_eligible": False,
        "client_schema_compatible": not reference_mode,
        "input": {
            "domain": normalized_domain,
            "competitors": normalized_competitors,
            "competitor_selection": (
                "automatic" if normalized_competitors is None else "explicit"
            ),
            "source": source_info,
            "settings": settings_info,
            "delivery_level": delivery_info,
        },
        "hashes": hashes,
    }


def settings_descriptor(settings: PipelineSettings) -> dict[str, Any]:
    """Describe every result-affecting setting without persisting secrets."""
    from linkscope.tariffs.profiles import DEFAULT_PROFILE, profile_sha256

    active_profile = settings.tier_profile or DEFAULT_PROFILE
    descriptor = {
        "collect": _safe(settings.collect_mapping()),
        "tariff": {
            "client_budget": (
                {
                    "amount": _safe(settings.client_budget),
                    "currency": _safe(settings.client_budget_currency),
                    "period": _safe(settings.client_budget_period),
                }
                if settings.client_budget is not None
                else None
            ),
            "tariff_targets": _safe(settings.tariff_targets),
            "profile_id": active_profile.id,
            "profile_sha256": profile_sha256(active_profile),
        },
        "forecast": {
            "gamma": _safe(settings.gamma),
            "potential_threshold": _safe(settings.potential_threshold),
            "achievable_mode": _safe(settings.achievable_mode),
        },
        "taxonomy": _safe(settings.taxonomy),
        "runtime_components": {
            "page_checker": _component_descriptor(settings.page_checker),
            "page_transport": _component_descriptor(settings.page_transport),
            "structure_transport": _component_descriptor(
                settings.structure_transport
            ),
            "rdap_transport": _component_descriptor(settings.rdap_transport),
        },
    }
    donor_reads = getattr(settings, "donor_reads", None)
    if getattr(settings, "classification_mode", "off") == "host":
        from linkscope.pipeline._vendor_classification_policy import descriptor as policy_descriptor
        from linkscope.sources.classification_profiles import resolve_classification_profile

        # The historical importer sets this private identity only after strict
        # replay source validation; ordinary HOST selection stays unchanged.
        profile = resolve_classification_profile(
            getattr(settings, "_historical_classification_profile_id", "vendor-context-v1"))
        descriptor["classification"] = {
            "mode": "host", "profile_id": profile.id, "profile_sha256": profile.sha256,
            "merge_policy": policy_descriptor()["id"],
        }
    if donor_reads is not None:
        # Only when on, so a reads-off identity stays byte-identical to the base.
        from linkscope.pipeline.donor_read_plan import policy_sha256

        descriptor["donor_reads"] = {
            "policy_id": str(donor_reads),
            "policy_sha256": policy_sha256(),
        }
    return descriptor


def _component_descriptor(value: Any) -> Any:
    """Identify injected behaviour conservatively and without object state.

    A component may opt into cross-process resume with a non-secret
    ``manifest_identity`` (value or zero-argument callable).  Otherwise reuse
    is limited to the same process object.  This is intentionally conservative:
    serializing arbitrary ``__dict__`` values could leak credentials, while a
    type-only fingerprint can silently reuse output produced by different
    fixtures or callbacks.
    """
    if value is None:
        return None
    cls = type(value)
    descriptor: dict[str, Any] = {
        "type": f"{cls.__module__}.{cls.__qualname__}",
    }
    identity = getattr(value, "manifest_identity", None)
    if callable(identity):
        identity = identity()
    if identity is not None:
        descriptor["identity"] = _safe(identity)
        descriptor["reuse_scope"] = "stable_identity"
    else:
        key = id(value)
        known = _COMPONENT_INSTANCES.get(key)
        if known is None or known[0] is not value:
            known = (value, str(len(_COMPONENT_INSTANCES) + 1))
            _COMPONENT_INSTANCES[key] = known
        descriptor["instance_token"] = known[1]
        descriptor["reuse_scope"] = "process_instance"
    return descriptor


def ensure_run_manifest(
    outdir: Path,
    expected: Mapping[str, Any],
    *,
    force: bool,
) -> Path:
    """Create, accept or replace the manifest; reject unsafe resume."""
    path = outdir / MANIFEST_NAME
    existing_outputs = [
        stage_path(outdir, stage).name
        for stage in STAGE_ORDER
        if stage_path(outdir, stage).exists()
    ]
    if not path.exists():
        if existing_outputs and not force:
            joined = ", ".join(existing_outputs)
            raise ManifestMismatchError(
                "run-manifest.json is missing for existing outputs "
                f"({joined}); use a new outdir or --force"
            )
        _write_manifest(path, expected)
        return path

    try:
        existing = load_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        if not force:
            raise ManifestMismatchError(
                "run-manifest.json is unreadable; use a new outdir or --force"
            ) from exc
        _write_manifest(path, expected)
        return path

    if not isinstance(existing, Mapping):
        if not force:
            raise ManifestMismatchError(
                "run-manifest.json is not an object; use a new outdir or --force"
            )
        _write_manifest(path, expected)
        return path

    if existing.get("fingerprint") == expected.get("fingerprint"):
        return path
    if force:
        _write_manifest(path, expected)
        return path

    changed = _changed_dimensions(existing, expected)
    detail = ", ".join(changed) if changed else "fingerprint"
    raise ManifestMismatchError(
        f"run manifest mismatch ({detail}); use a new outdir or --force"
    )


def verify_stored_manifest_identity(manifest: Mapping[str, Any]) -> bool:
    """True when the stored 1.0 identity block is complete and self-consistent.

    ``created_by_run_id`` must be a nonempty string, but it is not compared
    with ``forecast.run_id``: force-from may mix stage run IDs. This is not
    resume authorization and does not reconstruct live PipelineSettings.
    """
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        return False
    run_mode = manifest.get("run_mode")
    if run_mode not in MANIFEST_RUN_MODES:
        return False
    created_by = manifest.get("created_by_run_id")
    if not isinstance(created_by, str) or created_by == "":
        return False
    fingerprint = manifest.get("fingerprint")
    hashes = manifest.get("hashes")
    if not isinstance(fingerprint, str) or not isinstance(hashes, Mapping):
        return False
    if set(hashes) != set(MANIFEST_HASH_KEYS):
        return False
    payload: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "run_mode": run_mode,
    }
    for key in MANIFEST_HASH_KEYS:
        value = hashes.get(key)
        if not isinstance(value, str) or value == "":
            return False
        payload[key] = value
    if _hash_value(payload) != fingerprint:
        return False
    input_block = manifest.get("input")
    if not isinstance(input_block, Mapping):
        return False
    settings = input_block.get("settings")
    expected = hashes.get("settings_sha256")
    return (
        isinstance(settings, Mapping)
        and isinstance(expected, str)
        and _hash_value(settings) == expected
    )


def report_binding_is_required(outdir: Path) -> bool:
    """True unless this directory carries an explicit, current unbound state.

    Exactly one shape is permissive: a canonical ``unbound`` declaration whose
    fingerprint and lineage are the manifest it sits in.  Absence is not that
    shape.  An authentic pre-lifecycle manifest cannot reach this question,
    because it was written by an implementation with a different
    ``code_sha256`` and is refused as a fingerprint mismatch before resume ever
    classifies a marker; a manifest that *is* accepted as current but carries
    no declaration was therefore stripped, not inherited.  Missing, unreadable,
    stale and malformed declarations fail closed for the same reason: they are
    evidence of tampering, never of an authorized rerun.

    The declaration is deliberately outside the fingerprint, so it is not
    cryptographically bound to it.  This raises the cost of a downgrade from
    deleting one sibling file to forging a self-consistent declaration inside
    the accepted manifest; it does not defend against an actor who can write
    arbitrary bytes into ``run-manifest.json``.
    """
    return _read_binding_lifecycle(outdir).required


def declare_report_binding_required(outdir: Path) -> None:
    """Durably require a canonical marker before one is published.

    Ordering is the guarantee: a crash between this call and the marker
    publication leaves ``required`` without a marker, which classifies as a
    provenance mismatch instead of a permissive markerless directory.
    """
    manifest = _stored_manifest(outdir)
    if manifest is None:
        raise BindingLifecycleError(
            f"{MANIFEST_NAME} cannot record the report binding lifecycle"
        )
    manifest[REPORT_BINDING_LIFECYCLE_KEY] = _lifecycle_declaration(
        manifest, BINDING_REQUIRED
    )
    try:
        write_json_atomic(outdir / MANIFEST_NAME, manifest)
    except OSError as exc:
        raise BindingLifecycleError(
            f"{MANIFEST_NAME} lifecycle write failed"
        ) from exc


def clear_report_binding_lifecycle(outdir: Path) -> None:
    """Durably unbind and reopen a checkpoint before the marker is deleted.

    Every call reopens the checkpoint to pending, even when already unbound:
    each new authorized grant must earn its own seal rather than inherit
    whatever an earlier authorized rerun last recorded.  Both writes land in
    the same atomic manifest write, so a crash can never observe an unbind
    without its matching pending checkpoint (or the reverse).  Best effort by
    design: a failure to record either leaves the stricter ``required`` state
    (or a stale checkpoint no longer reachable from it), which can block a
    rebuild but can never silently authorize one.
    """
    manifest = _stored_manifest(outdir)
    if manifest is None:
        return
    manifest[REPORT_BINDING_LIFECYCLE_KEY] = _lifecycle_declaration(
        manifest, BINDING_UNBOUND
    )
    manifest[REPORT_BINDING_CHECKPOINT_KEY] = _checkpoint_declaration(
        manifest, sealed=False, upstream=None
    )
    try:
        write_json_atomic(outdir / MANIFEST_NAME, manifest)
    except OSError:
        return


def report_binding_checkpoint_is_fresh(outdir: Path) -> bool:
    """True when the manifest carries an authentic, unforced fresh sentinel.

    A fresh directory carries a valid sentinel stamped at creation. Removing
    or corrupting this key fails closed; only an intact sentinel bound to the
    current manifest identity permits progressive never-forced rebuilding.
    """
    return _read_binding_lifecycle(outdir).checkpoint is _CheckpointState.FRESH


def report_binding_checkpoint_is_declared(outdir: Path) -> bool:
    """Whether checkpoint metadata exists, not whether it authorizes anything.

    Fresh manifests also carry this key. Preserve the loose existence query:
    malformed non-null metadata is declared but cannot authorize a seal or a
    rebuild. Identity validation belongs to those separate decisions.
    """
    manifest = _stored_manifest(outdir)
    if manifest is None:
        return False
    return manifest.get(REPORT_BINDING_CHECKPOINT_KEY) is not None


def sealed_report_binding_checkpoint_upstream(
    outdir: Path,
) -> Mapping[str, str] | None:
    """Return the sealed upstream hash map, or ``None`` if absent or unusable.

    ``None`` covers every unusable shape alike: never sealed (still pending),
    malformed, wrong version, or bound to a different manifest identity. The
    caller cannot distinguish these, by design: none of them may authorize a
    rebuild.
    """
    upstream = _read_binding_lifecycle(outdir).upstream_sha256
    # Preserve the accessor's ordinary mapping result, not a read-only proxy.
    return dict(upstream) if upstream is not None else None


def seal_report_binding_checkpoint(outdir: Path, upstream: Mapping[str, str]) -> None:
    """Atomically replace a pending checkpoint with a sealed one.

    No-op unless a pending (unsealed) checkpoint for the current manifest
    identity is waiting, so callers may invoke this unconditionally at the
    tail of any cleanly completed invocation.
    """
    manifest = _stored_manifest(outdir)
    if manifest is None:
        return
    if _binding_lifecycle(manifest).checkpoint is not _CheckpointState.PENDING:
        return
    manifest[REPORT_BINDING_CHECKPOINT_KEY] = _checkpoint_declaration(
        manifest, sealed=True, upstream=upstream
    )
    try:
        write_json_atomic(outdir / MANIFEST_NAME, manifest)
    except OSError:
        return


def _binding_lifecycle(manifest: Mapping[str, Any] | None) -> _BindingLifecycle:
    identity = None
    if manifest is not None and verify_stored_manifest_identity(manifest):
        identity = _BindingIdentity(
            manifest["fingerprint"], manifest["created_by_run_id"]
        )
    return _decode_binding_lifecycle(manifest, identity)


def _read_binding_lifecycle(outdir: Path) -> _BindingLifecycle:
    """Read and verify once for one decision; never cache across a write."""
    return _binding_lifecycle(_stored_manifest(outdir))


def _stored_manifest(outdir: Path) -> dict[str, Any] | None:
    try:
        document = load_json(outdir / MANIFEST_NAME)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def _write_manifest(path: Path, expected: Mapping[str, Any]) -> None:
    """Write an accepted manifest with an explicit unbound lifecycle and fresh sentinel.

    Every wholesale write is either a fresh directory or an authorized forced
    replacement; stamping the fresh sentinel explicitly distinguishes a
    legitimate progressive build from an unbound directory whose checkpoint
    metadata was stripped.
    """
    document = dict(expected)
    document[REPORT_BINDING_LIFECYCLE_KEY] = _lifecycle_declaration(
        document, BINDING_UNBOUND
    )
    document[REPORT_BINDING_CHECKPOINT_KEY] = _checkpoint_declaration(
        document, sealed=CHECKPOINT_FRESH, upstream=None
    )
    write_json_atomic(path, document)


def _changed_dimensions(
    existing: Mapping[str, Any], expected: Mapping[str, Any]
) -> list[str]:
    changed: list[str] = []
    if existing.get("manifest_version") != expected.get("manifest_version"):
        changed.append("manifest_version")
    if existing.get("run_mode") != expected.get("run_mode"):
        changed.append("run_mode")
    old_hashes = existing.get("hashes")
    new_hashes = expected.get("hashes")
    if not isinstance(old_hashes, Mapping) or not isinstance(new_hashes, Mapping):
        return changed + ["hashes"]
    labels = {
        "domain_sha256": "domain",
        "competitors_sha256": "competitors",
        "source_sha256": "source",
        "settings_sha256": "settings",
        "page_checks_sha256": "page_checks",
        "delivery_level_sha256": "delivery_level",
        "schema_sha256": "schemas",
        "code_sha256": "code",
    }
    for key, label in labels.items():
        if old_hashes.get(key) != new_hashes.get(key):
            changed.append(label)
    return changed


def _safe(value: Any) -> Any:
    """Return a canonical JSON value without secret-bearing material."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return _safe(asdict(value))
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key in sorted(value, key=lambda item: str(item)):
            name = str(key)
            out[name] = _REDACTED if is_secret_name(name) else _safe(value[key])
        return out
    if isinstance(value, (list, tuple)):
        return [_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_safe(item) for item in value]
        return sorted(items, key=_canonical_json)
    cls = type(value)
    return {"object_type": f"{cls.__module__}.{cls.__qualname__}"}


def _hash_value(value: Any) -> str:
    return hashlib.sha256(_canonical_json(_safe(value)).encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _tree_hash(
    roots: Sequence[Path],
    *,
    suffixes: set[str],
    exclude_parts: set[str] | None = None,
) -> str:
    digest = hashlib.sha256()
    excluded = exclude_parts or set()
    files: list[Path] = []
    for root in roots:
        if root.is_file() and root.suffix in suffixes:
            files.append(root)
        elif root.is_dir():
            files.extend(
                path
                for path in root.rglob("*")
                if path.is_file()
                and path.suffix in suffixes
                and not excluded.intersection(path.relative_to(root).parts)
            )
    for path in sorted(files, key=lambda item: str(item.relative_to(_REPO_ROOT))):
        relative = str(path.relative_to(_REPO_ROOT)).replace("\\", "/")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()
