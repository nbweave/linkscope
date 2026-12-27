# -*- coding: utf-8 -*-
"""Characterize the private lifecycle codec, independently of filesystem I/O."""

from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline import _binding_lifecycle as model

IDENTITY = model.BindingIdentity("a" * 64, "synthetic-lifecycle-run")


def _manifest() -> dict[str, Any]:
    return {
        "fingerprint": IDENTITY.fingerprint,
        "created_by_run_id": IDENTITY.created_by_run_id,
    }


def _document(sealed: Any = "fresh", upstream: Any = None) -> dict[str, Any]:
    manifest = _manifest()
    # Spell out the wire independently of the production encoders.
    manifest["report_binding_lifecycle"] = {
        "lifecycle_version": "1.0.0",
        "state": "unbound",
        "manifest_fingerprint": IDENTITY.fingerprint,
        "created_by_run_id": IDENTITY.created_by_run_id,
    }
    manifest["report_binding_checkpoint"] = {
        "checkpoint_version": "1.0.0",
        "sealed": sealed,
        "manifest_fingerprint": IDENTITY.fingerprint,
        "created_by_run_id": IDENTITY.created_by_run_id,
        "upstream_sha256": upstream,
    }
    return manifest


@pytest.mark.parametrize("sealed", [True, False, "fresh", 0, 1, "true", "false", None, [], {}])
@pytest.mark.parametrize("upstream", [None, {}, {"raw.json": "not-a-digest"}, [], ""])
def test_checkpoint_wire_tokens_do_not_collapse_to_truthiness(
    sealed: Any, upstream: Any,
) -> None:
    state = model.decode_binding_lifecycle(_document(sealed, upstream), IDENTITY)
    if sealed is True and isinstance(upstream, dict):
        expected = model.CheckpointState.SEALED
    elif sealed is False and upstream is None:
        expected = model.CheckpointState.PENDING
    elif sealed == "fresh" and upstream is None:
        expected = model.CheckpointState.FRESH
    else:
        expected = model.CheckpointState.INVALID
    assert state.required is False
    assert state.checkpoint is expected
    assert state.upstream_sha256 == (
        upstream if expected is model.CheckpointState.SEALED else None
    )


@pytest.mark.parametrize("field", [
    "lifecycle_version", "state", "manifest_fingerprint", "created_by_run_id",
])
@pytest.mark.parametrize("mutation", ["missing", "null", "foreign"])
def test_every_lifecycle_field_is_required_and_identity_bound(
    field: str, mutation: str,
) -> None:
    document = _document()
    declaration = document["report_binding_lifecycle"]
    if mutation == "missing":
        del declaration[field]
    else:
        declaration[field] = None if mutation == "null" else "foreign"
    state = model.decode_binding_lifecycle(document, IDENTITY)
    assert state.required is True
    # Checkpoint validity alone must not override lifecycle readiness.
    assert state.checkpoint is model.CheckpointState.FRESH


@pytest.mark.parametrize("field", [
    "checkpoint_version", "sealed", "manifest_fingerprint", "created_by_run_id",
    "upstream_sha256",
])
@pytest.mark.parametrize("mutation", ["missing", "foreign"])
def test_every_checkpoint_field_is_closed_and_identity_bound(
    field: str, mutation: str,
) -> None:
    document = _document(True, {"raw.json": "b" * 64})
    declaration = document["report_binding_checkpoint"]
    if mutation == "missing":
        del declaration[field]
    else:
        declaration[field] = "foreign"
    state = model.decode_binding_lifecycle(document, IDENTITY)
    assert state.required is False
    assert state.checkpoint is model.CheckpointState.INVALID
    assert state.upstream_sha256 is None


@pytest.mark.parametrize("key", ["report_binding_lifecycle", "report_binding_checkpoint"])
def test_extra_declaration_keys_fail_closed(key: str) -> None:
    document = _document()
    document[key]["extra"] = "not-a-compatible-extension"
    state = model.decode_binding_lifecycle(document, IDENTITY)
    if key == "report_binding_lifecycle":
        assert state.required
    else:
        assert state.checkpoint is model.CheckpointState.INVALID


@pytest.mark.parametrize("declaration", [None, {}, [], "fresh", False, 0])
def test_absent_and_malformed_declarations_are_not_fresh(declaration: Any) -> None:
    document = _manifest()
    document["report_binding_lifecycle"] = declaration
    document["report_binding_checkpoint"] = declaration
    state = model.decode_binding_lifecycle(document, IDENTITY)
    assert state.required
    assert state.checkpoint is (
        model.CheckpointState.ABSENT if declaration is None else model.CheckpointState.INVALID
    )


@pytest.mark.parametrize("sealed,upstream", [
    ("fresh", None), (False, None), (True, {"raw.json": "b" * 64}),
])
def test_no_declaration_can_replace_verified_manifest_identity(
    sealed: Any, upstream: Any,
) -> None:
    state = model.decode_binding_lifecycle(_document(sealed, upstream), None)
    assert state.required
    assert state.checkpoint is model.CheckpointState.INVALID
    assert state.upstream_sha256 is None


def test_two_absent_identity_values_do_not_authorize_each_other() -> None:
    document = _document()
    for key in ("report_binding_lifecycle", "report_binding_checkpoint"):
        document[key]["manifest_fingerprint"] = None
        document[key]["created_by_run_id"] = None
    assert model.decode_binding_lifecycle(document, None).required
    assert model.decode_binding_lifecycle(None, None) == model.BindingLifecycle(
        True, model.CheckpointState.ABSENT
    )


def test_decoded_view_owns_its_upstream_mapping() -> None:
    document = _document(True, {"raw.json": "b" * 64})
    before = deepcopy(document)
    state = model.decode_binding_lifecycle(document, IDENTITY)
    assert document == before
    document["report_binding_checkpoint"]["upstream_sha256"]["raw.json"] = "changed"
    assert state.upstream_sha256 == {"raw.json": "b" * 64}
    with pytest.raises(TypeError):
        state.upstream_sha256["raw.json"] = "changed"
    with pytest.raises(FrozenInstanceError):
        state.required = True


def test_wire_encoders_preserve_values_and_key_order() -> None:
    manifest = _manifest()
    lifecycle = model.lifecycle_declaration(manifest, "unbound")
    checkpoint = model.checkpoint_declaration(manifest, sealed="fresh", upstream=None)
    assert lifecycle == _document()["report_binding_lifecycle"]
    assert checkpoint == _document()["report_binding_checkpoint"]
    assert tuple(lifecycle) == (
        "lifecycle_version", "state", "manifest_fingerprint", "created_by_run_id",
    )
    assert tuple(checkpoint) == (
        "checkpoint_version", "sealed", "manifest_fingerprint", "created_by_run_id",
        "upstream_sha256",
    )
    assert manifest == _manifest()
    upstream = {"raw.json": "b" * 64}
    encoded = model.checkpoint_declaration(manifest, sealed=True, upstream=upstream)
    upstream.clear()
    assert encoded["upstream_sha256"] == {"raw.json": "b" * 64}


def test_lifecycle_codec_has_no_runtime_repository_dependencies() -> None:
    tree = ast.parse(Path(model.__file__).read_text(encoding="utf-8"))
    imports = [
        name
        for node in ast.walk(tree)
        for name in (
            [node.module or ""] if isinstance(node, ast.ImportFrom)
            else [alias.name for alias in node.names] if isinstance(node, ast.Import)
            else []
        )
    ]
    assert all(name != "linkscope" and not name.startswith("linkscope.") for name in imports)
