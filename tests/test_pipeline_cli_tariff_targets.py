# -*- coding: utf-8 -*-
"""Explicit CLI tariff authority; authored for external offline execution."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline import __main__ as cli
from linkscope.pipeline import runner
from linkscope.pipeline.diagnostics import FAILED_OPERATOR_MESSAGE
from linkscope.pipeline.settings import parse_pipeline_settings


def _args(tmp_path: Path) -> list[str]:
    return [
        "--domain", "client.example", "--geo", "tier1", "--vertical", "standard",
        "--source", "fixture", "--outdir", str(tmp_path / "run"),
        "--competitors", "rival-a.example,rival-b.example,rival-c.example",
    ]


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_tariff_targets_are_explicit_and_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    path = tmp_path / "operator-targets.json"
    path.write_text(
        '{"starter":500.01, "standard":550.02, "growth":600.03, "scale":638.50}',
        encoding="utf-8",
    )
    argv = _args(tmp_path)
    if explicit:
        argv += ["--tariff-targets", str(path)]
    args = cli.build_parser().parse_args(argv)
    captured: dict[str, Any] = {}
    sentinel = object()

    def capture(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(cli, "run_pipeline", capture)
    assert cli._invoke_pipeline_from_cli(args, cli._CliTransports()) is sentinel
    settings = captured["settings"]
    if explicit:
        expected = {
            "starter": Decimal("500.01"), "standard": Decimal("550.02"), "growth": Decimal("600.03"), "scale": Decimal("638.50"),
        }
        assert settings["tariff_targets"] == expected
        assert all(isinstance(value, Decimal) for value in settings["tariff_targets"].values())
        assert parse_pipeline_settings(settings).tariff_targets == expected
    else:
        # Even an existing target file is not an implicit default or approval.
        assert args.tariff_targets is None
        assert "tariff_targets" not in settings
        assert parse_pipeline_settings(settings).tariff_targets is None


@pytest.mark.parametrize("payload", [None, [], "not-an-object", True, 500])
def test_tariff_target_file_requires_an_object(tmp_path: Path, payload: Any) -> None:
    path = tmp_path / "targets.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(runner.PipelineError, match="tariff_targets must be a JSON object"):
        cli._load_tariff_targets(str(path))


@pytest.mark.parametrize("contents", [b"{", b"\xff"])
def test_tariff_target_file_parse_errors_are_named(tmp_path: Path, contents: bytes) -> None:
    path = tmp_path / "targets.json"
    path.write_bytes(contents)
    with pytest.raises(runner.PipelineError, match="tariff_targets"):
        cli._load_tariff_targets(str(path))


def test_missing_tariff_target_file_is_not_recovered_from_cache(tmp_path: Path) -> None:
    with pytest.raises(runner.PipelineError, match="cannot read tariff_targets"):
        cli._load_tariff_targets(str(tmp_path / "missing.json"))


@pytest.mark.parametrize(
    "targets, diagnostic",
    [
        ({}, "must contain exactly starter, standard, growth, scale"),
        (
            {"starter": True, "standard": 550, "growth": 600, "scale": 638.5},
            "must be a positive finite number",
        ),
        (
            {"starter": "500.001", "standard": 550, "growth": 600, "scale": 638.5},
            "must have at most 2 decimal places",
        ),
        (
            {"starter": 600, "standard": 550, "growth": 600, "scale": 638.5},
            "must be non-decreasing",
        ),
        (
            {"starter": "NaN", "standard": 550, "growth": 600, "scale": 638.5},
            "must be a positive finite number",
        ),
    ],
)
def test_invalid_cli_targets_fail_before_source_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], targets: Any, diagnostic: str,
) -> None:
    path = tmp_path / "targets.json"
    path.write_text(json.dumps(targets), encoding="utf-8")

    def no_source(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("invalid target input must not construct a source")

    monkeypatch.setattr(runner, "resolve_source", no_source)
    assert cli.main([*_args(tmp_path), "--tariff-targets", str(path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    payload = json.loads(lines[0])
    assert payload["status"] == "FAILED"
    assert diagnostic in payload["error"]
    assert payload["ran"] == []
    assert payload["report"] is None
    assert lines[1:] == [FAILED_OPERATOR_MESSAGE]
    assert not (tmp_path / "run" / "raw.json").exists()
    assert not (tmp_path / "run" / "run-start.json").exists()
