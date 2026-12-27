"""Closed immutable profiles for the existing classification backlink read."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

from linkscope.sources.base import CLASSIFICATION_FIELDS


@dataclass(frozen=True, slots=True)
class ClassificationProfile:
    """Profile identity binds its version and the order of selected fields."""

    id: str
    fields: tuple[str, ...]
    field_count: int = field(init=False)
    sha256: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.id) is not str or type(self.fields) is not tuple or not all(
            type(name) is str for name in self.fields
        ):
            raise ValueError("invalid classification profile")
        encoded = json.dumps(
            {"version": 1, "id": self.id, "fields": list(self.fields)},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
        object.__setattr__(self, "field_count", len(self.fields))
        object.__setattr__(self, "sha256", hashlib.sha256(encoded).hexdigest())


_LEGACY = ClassificationProfile("legacy10", CLASSIFICATION_FIELDS)
_CONTEXT = ClassificationProfile(
    "vendor-context-v1", (*CLASSIFICATION_FIELDS, "url_to", "snippet_left", "snippet_right"),
)


def resolve_classification_profile(value: Any = None) -> ClassificationProfile:
    """Resolve only the two explicit identifiers; arbitrary expansion refuses."""
    if value is None:
        return _LEGACY
    if type(value) is str:
        if value == _LEGACY.id:
            return _LEGACY
        if value == _CONTEXT.id:
            return _CONTEXT
    raise ValueError("unsupported classification profile")


def profile_for_source(source: Any) -> ClassificationProfile:
    """Read only the advertised capability, never source state or credentials."""
    capability = getattr(source, "classification_profile", None)
    if capability is None:
        return _LEGACY
    if capability is _LEGACY or capability is _CONTEXT:
        return capability
    raise ValueError("unsupported classification profile capability")
