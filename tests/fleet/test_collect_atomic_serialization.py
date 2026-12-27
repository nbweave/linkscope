"""Atomic serialization failure, cleanup, and byte-contract tests for collect writer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from linkscope.collect import engine as _engine
from linkscope.collect.serialization import write_json
from linkscope.modules import collect as _collect_module


def test_write_json_replacement_failure_preserves_old_target_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "raw.json"
    target.write_text('{"version": "old"}\n', encoding="utf-8")
    tmp_file = target.with_name(target.name + ".tmp")

    original_replace = Path.replace

    def fail_replace(self: Path, destination: Path) -> Path:
        if self == tmp_file:
            raise OSError("injected replacement failure")
        return original_replace(self, destination)

    monkeypatch.setattr(Path, "replace", fail_replace)

    with pytest.raises(OSError, match="injected replacement failure"):
        write_json(target, {"version": "new"})

    assert target.read_text(encoding="utf-8") == '{"version": "old"}\n'
    assert not tmp_file.exists()


def test_write_json_dump_failure_without_old_target_cleans_tmp(tmp_path: Path) -> None:
    target = tmp_path / "raw.json"
    tmp_file = target.with_name(target.name + ".tmp")
    unserializable = {"client": object()}

    with pytest.raises(TypeError):
        write_json(target, unserializable)

    assert not target.exists()
    assert not tmp_file.exists()


def test_write_json_dump_failure_with_old_target_preserves_target_and_cleans_tmp(
    tmp_path: Path,
) -> None:
    target = tmp_path / "raw.json"
    target.write_text('{"status": "old"}\n', encoding="utf-8")
    tmp_file = target.with_name(target.name + ".tmp")
    unserializable = {"bad_payload": object()}

    with pytest.raises(TypeError):
        write_json(target, unserializable)

    assert target.read_text(encoding="utf-8") == '{"status": "old"}\n'
    assert not tmp_file.exists()


def test_write_json_successful_non_ascii_document_byte_for_byte(tmp_path: Path) -> None:
    target = tmp_path / "subdir" / "raw.json"
    document: dict[str, Any] = {
        "schema_version": "1.0.0",
        "клиент": "пример.рф",
        "метрики": {
            "домен_рейтинг": 42.5,
            "валюта": "₽",
            "описание": "Специальные символы: «» — & < > ' \" \t \n \r",
        },
        "список": ["tier1", "tier2", "emerging"],
    }

    write_json(target, document)

    expected_text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    expected_bytes = expected_text.encode("utf-8")

    assert target.exists()
    assert not target.with_name(target.name + ".tmp").exists()
    actual_bytes = target.read_bytes()
    assert actual_bytes == expected_bytes
    assert actual_bytes.endswith(b"\n")
    # Verify non-ASCII characters are not escaped as ASCII \uXXXX
    assert "пример.рф".encode("utf-8") in actual_bytes
    assert "₽".encode("utf-8") in actual_bytes


def test_write_json_open_failure_preserves_preexisting_temp_and_does_not_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "raw.json"
    tmp_file = target.with_name(target.name + ".tmp")
    tmp_file.write_text("pre-existing unowned content", encoding="utf-8")

    original_open = Path.open

    def fail_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        mode = args[0] if args else kwargs.get("mode", "r")
        if self == tmp_file and "w" in mode:
            raise PermissionError("injected open failure")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)

    with pytest.raises(PermissionError, match="injected open failure"):
        write_json(target, {"client": "test"})

    assert not target.exists()
    assert tmp_file.exists()
    assert tmp_file.read_text(encoding="utf-8") == "pre-existing unowned content"


def test_write_json_cleanup_failure_preserves_original_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "raw.json"
    target.write_text('{"version": "old"}\n', encoding="utf-8")
    tmp_file = target.with_name(target.name + ".tmp")

    original_replace = Path.replace

    def fail_replace(self: Path, destination: Path) -> Path:
        if self == tmp_file:
            raise OSError("primary replace error")
        return original_replace(self, destination)

    def fail_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == tmp_file:
            raise OSError("secondary unlink failure during cleanup")

    monkeypatch.setattr(Path, "replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", fail_unlink)

    with pytest.raises(OSError, match="primary replace error"):
        write_json(target, {"version": "new"})

    assert target.read_text(encoding="utf-8") == '{"version": "old"}\n'


def test_write_json_cleanup_failure_preserves_original_dump_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "raw.json"
    tmp_file = target.with_name(target.name + ".tmp")

    def fail_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == tmp_file:
            raise OSError("secondary unlink failure during cleanup")

    monkeypatch.setattr(Path, "unlink", fail_unlink)

    with pytest.raises(TypeError):
        write_json(target, {"bad": object()})

    assert not target.exists()


def test_stable_facade_alias_and_reachability() -> None:
    assert _engine._write_json is write_json
    assert hasattr(_collect_module, "collect")
