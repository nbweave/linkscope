# -*- coding: utf-8 -*-
"""Pure codec for the manifest's non-fingerprint report-binding metadata.

The manifest adapter verifies identity and owns durable writes. This module
interprets one already-read document; it never opens files or grants delivery.
A checkpoint is not a boolean: fresh, pending, sealed and unusable evidence
have different meanings. The legacy wire tokens and key order stay unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

REPORT_BINDING_LIFECYCLE_KEY = "report_binding_lifecycle"
BINDING_LIFECYCLE_VERSION = "1.0.0"
BINDING_REQUIRED = "required"
BINDING_UNBOUND = "unbound"
REPORT_BINDING_CHECKPOINT_KEY = "report_binding_checkpoint"
CHECKPOINT_VERSION = "1.0.0"
CHECKPOINT_FRESH = "fresh"

_LIFECYCLE_KEYS = frozenset(
    {"lifecycle_version", "state", "manifest_fingerprint", "created_by_run_id"}
)
_CHECKPOINT_KEYS = frozenset(
    {
        "checkpoint_version",
        "sealed",
        "manifest_fingerprint",
        "created_by_run_id",
        "upstream_sha256",
    }
)


class CheckpointState(Enum):
    ABSENT = "absent"
    INVALID = "invalid"
    FRESH = "fresh"
    PENDING = "pending"
    SEALED = "sealed"


@dataclass(frozen=True)
class BindingIdentity:
    """Identity supplied only after the manifest adapter verifies its hashes."""

    fingerprint: str
    created_by_run_id: str


@dataclass(frozen=True)
class BindingLifecycle:
    """One decoded read, not cached authority across writes or invocations.

    The upstream map is copied and read-only. Its *content* is intentionally
    not validated here: the existing sealed-checkpoint accessor accepts any
    mapping; report_binding owns the exact six filenames and SHA-256 checks.
    """

    required: bool
    checkpoint: CheckpointState
    upstream_sha256: Mapping[str, str] | None = None


def decode_binding_lifecycle(
    manifest: Mapping[str, Any] | None,
    identity: BindingIdentity | None,
) -> BindingLifecycle:
    """Decode strictly; absent identity can never authorize an unbound state."""
    if manifest is None:
        return BindingLifecycle(True, CheckpointState.ABSENT)
    declaration = manifest.get(REPORT_BINDING_LIFECYCLE_KEY)
    unbound = (
        _matches_declaration(
            declaration, identity, _LIFECYCLE_KEYS,
            "lifecycle_version", BINDING_LIFECYCLE_VERSION,
        )
        and declaration.get("state") == BINDING_UNBOUND
    )
    checkpoint, upstream = _decode_checkpoint(
        manifest.get(REPORT_BINDING_CHECKPOINT_KEY), identity
    )
    return BindingLifecycle(not unbound, checkpoint, upstream)


def _matches_declaration(
    declaration: Any,
    identity: BindingIdentity | None,
    keys: frozenset[str],
    version_key: str,
    version: str,
) -> bool:
    return (
        identity is not None
        and isinstance(declaration, Mapping)
        and set(declaration) == keys
        and declaration.get(version_key) == version
        and declaration.get("manifest_fingerprint") == identity.fingerprint
        and declaration.get("created_by_run_id") == identity.created_by_run_id
    )


def _decode_checkpoint(
    declaration: Any,
    identity: BindingIdentity | None,
) -> tuple[CheckpointState, Mapping[str, str] | None]:
    if declaration is None:
        return CheckpointState.ABSENT, None
    if not _matches_declaration(
        declaration, identity, _CHECKPOINT_KEYS, "checkpoint_version", CHECKPOINT_VERSION
    ):
        return CheckpointState.INVALID, None
    sealed = declaration.get("sealed")
    upstream = declaration.get("upstream_sha256")
    # Identity tests are deliberate: 0 and 1 are not the JSON booleans.
    if sealed is True and isinstance(upstream, Mapping):
        return CheckpointState.SEALED, MappingProxyType(dict(upstream))
    if upstream is None:
        if sealed is False:
            return CheckpointState.PENDING, None
        if sealed == CHECKPOINT_FRESH:
            return CheckpointState.FRESH, None
    return CheckpointState.INVALID, None


def lifecycle_declaration(
    manifest: Mapping[str, Any],
    state: str,
) -> dict[str, Any]:
    """Keep the existing lifecycle wire keys, values and insertion order."""
    return {
        "lifecycle_version": BINDING_LIFECYCLE_VERSION,
        "state": state,
        "manifest_fingerprint": manifest.get("fingerprint"),
        "created_by_run_id": manifest.get("created_by_run_id"),
    }


def checkpoint_declaration(
    manifest: Mapping[str, Any],
    *,
    sealed: Any,
    upstream: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Keep the existing checkpoint wire, including fresh/False/True tokens."""
    return {
        "checkpoint_version": CHECKPOINT_VERSION,
        "sealed": sealed,
        "manifest_fingerprint": manifest.get("fingerprint"),
        "created_by_run_id": manifest.get("created_by_run_id"),
        "upstream_sha256": dict(upstream) if upstream is not None else None,
    }
