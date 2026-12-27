# -*- coding: utf-8 -*-
"""Atomic JSON and byte writes owned by the narrative package."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from linkscope.narrative.errors import NarrativeError

REPO_ROOT = Path(__file__).resolve().parents[2]
RESPONSE_SCHEMA_PATH = REPO_ROOT / "design" / "schemas" / "narrative-response.schema.json"
EVIDENCE_SCHEMA_PATH = REPO_ROOT / "design" / "schemas" / "narrative-evidence.schema.json"
SKILL_PROMPT_PATH = (
    REPO_ROOT
    / "docs"
    / "contracts"
    / "narrative-generate.xml"
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json_bytes(document: Any) -> bytes:
    return (
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_json_atomic(path: Path, document: Any) -> None:
    write_bytes_atomic(path, canonical_json_bytes(document))


def load_json(path: Path) -> Any:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise NarrativeError(f"cannot read JSON {path}: {exc}") from exc
    return payload
