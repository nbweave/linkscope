# -*- coding: utf-8 -*-
"""Characterization and regression suite for runner settings overrides."""

from __future__ import annotations

import inspect
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

import pytest

import linkscope.pipeline.runner as runner_module
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import FixtureSource

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")

_POS = inspect.Parameter.POSITIONAL_OR_KEYWORD
_KEY = inspect.Parameter.KEYWORD_ONLY
_EMPTY = inspect.Parameter.empty

EXPECTED_PUBLIC_SIGNATURE: tuple[tuple[str, inspect._ParameterKind, Any], ...] = (
    ("domain", _POS, _EMPTY), ("competitors", _POS, None), ("settings", _POS, None),
    ("outdir", _KEY, _EMPTY), ("source", _KEY, None), ("force", _KEY, False),
    ("force_from", _KEY, None), ("stop_after", _KEY, None), ("run_id", _KEY, None),
    ("page_checks", _KEY, None), ("page_checker", _KEY, None), ("page_transport", _KEY, None),
    ("geo", _KEY, None), ("vertical", _KEY, None), ("currency", _KEY, None),
    ("client_budget", _KEY, None), ("horizon", _KEY, None), ("monotonicity", _KEY, None),
    ("k", _KEY, None), ("gamma", _KEY, None), ("taxonomy", _KEY, None),
    ("g_basis", _KEY, None), ("reference_mode", _KEY, False), ("delivery_level", _KEY, None),
    ("country_code", _KEY, None), ("region", _KEY, None), ("language_code", _KEY, None),
    ("priority_pages", _KEY, None), ("anchor_wishes", _KEY, None),
    ("excluded_link_types", _KEY, None), ("backlink_sample_limit", _KEY, None),
    ("top_pages_limit", _KEY, None), ("organic_keywords_limit", _KEY, None),
    # LIVE-G-02: additive, keyword-only, defaulting to None so the disabled
    # path stays identical. The count below moves 33 -> 34.
    ("exact_nonspam_row_budget", _KEY, None),
    ("narrative_mode", _KEY, None),
    ("narrative_handoff", _KEY, None),
    ("narrative_response", _KEY, None),
    ("rebuild_saved", _KEY, False),
    ("classification_mode", _KEY, None),
    ("classification_handoff", _KEY, None),
    ("continue_classification", _KEY, False),
    ("tier_profile", _KEY, None),
)

PARSER_OVERRIDE_KWARGS = frozenset({
    "geo", "vertical", "currency", "client_budget", "horizon", "monotonicity",
    "k", "gamma", "country_code", "region", "language_code", "priority_pages",
    "anchor_wishes", "excluded_link_types", "backlink_sample_limit",
    "top_pages_limit", "organic_keywords_limit", "exact_nonspam_row_budget",
    "tier_profile",
})


def _base_settings() -> dict[str, Any]:
    return {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "horizon": 12,
        "monotonicity": True,
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "tariff_targets": {
            "starter": "500.00", "standard": "550.00", "growth": "600.00", "scale": "638.50",
        },
    }


def test_public_run_pipeline_signature_snapshot() -> None:
    """Exact snapshot of all 41 parameters, kinds and default values."""
    sig = inspect.signature(run_pipeline)
    actual = tuple(
        (name, param.kind, param.default)
        for name, param in sig.parameters.items()
    )
    assert actual == EXPECTED_PUBLIC_SIGNATURE
    assert "_deadline" not in sig.parameters


def test_parser_kwargs_spy_forwarding_and_raw_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spy records exact 17 parser kwargs, excluding page checker/transport and keeping raw sequences."""
    recorded_kwargs: list[dict[str, Any]] = []
    real_parse = runner_module.parse_pipeline_settings

    def spy_parse(settings: Any, **kwargs: Any) -> PipelineSettings:
        recorded_kwargs.append(dict(kwargs))
        return real_parse(settings, **kwargs)

    monkeypatch.setattr(runner_module, "parse_pipeline_settings", spy_parse)

    custom_pages = ["https://client.example/p1"]
    custom_anchors = ["anchor-wish"]
    custom_excluded = ["crowd"]
    custom_checker = object()
    custom_transport = object()

    result = run_pipeline(
        CLIENT,
        RIVALS3,
        _base_settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="collect",
        geo="tier1",
        vertical="standard",
        currency="USD",
        client_budget=Decimal("500.00"),
        horizon=6,
        monotonicity=False,
        k=Decimal("0.75"),
        gamma=1.8,
        country_code="US",
        region="California",
        language_code="en",
        priority_pages=custom_pages,
        anchor_wishes=custom_anchors,
        excluded_link_types=custom_excluded,
        backlink_sample_limit=80,
        top_pages_limit=20,
        organic_keywords_limit=15,
        taxonomy="b502",
        g_basis="all",
        page_checker=custom_checker,
        page_transport=custom_transport,
    )

    assert result.status is not ResultStatus.FAILED
    assert len(recorded_kwargs) == 1
    kwargs = recorded_kwargs[0]
    assert set(kwargs.keys()) == PARSER_OVERRIDE_KWARGS
    assert "page_checker" not in kwargs
    assert "page_transport" not in kwargs
    assert "taxonomy" not in kwargs
    assert "g_basis" not in kwargs
    assert kwargs["priority_pages"] is custom_pages
    assert kwargs["anchor_wishes"] is custom_anchors
    assert kwargs["excluded_link_types"] is custom_excluded


def test_caller_pipeline_settings_in_place_mutation_and_post_parse_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Caller-owned PipelineSettings is mutated in place; post-parse rules handle falsy components and truthy taxonomy."""
    captured_cfg: list[PipelineSettings] = []
    real_run_collect = runner_module.run_collect

    def spy_run_collect(**kwargs: Any) -> Any:
        captured_cfg.append(kwargs["cfg"])
        return real_run_collect(**kwargs)

    monkeypatch.setattr(runner_module, "run_collect", spy_run_collect)

    class FalsyComponent:
        def __bool__(self) -> bool:
            return False

    falsy_checker = FalsyComponent()
    falsy_transport = FalsyComponent()

    base_dict = _base_settings()
    base_dict["country_code"] = "us"
    base_dict["taxonomy"] = "b501"
    base_dict["g_basis"] = "baseline_basis"
    settings_obj = parse_pipeline_settings(base_dict)
    assert settings_obj.country_code == "US"

    result = run_pipeline(
        CLIENT,
        RIVALS3,
        settings_obj,
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="collect",
        country_code="ca",
        taxonomy="",
        g_basis="",
        page_checker=falsy_checker,
        page_transport=falsy_transport,
    )

    assert result.status is not ResultStatus.FAILED
    assert len(captured_cfg) == 1
    cfg = captured_cfg[0]
    assert cfg is settings_obj
    assert cfg.country_code == "CA"
    assert cfg.taxonomy == "b501"
    assert cfg.g_basis == "baseline_basis"
    assert cfg.page_checker is falsy_checker
    assert cfg.page_transport is falsy_transport


@pytest.mark.parametrize(
    ("override_kwargs", "expected_status", "error_fragment"),
    [
        (
            {"domain": ""},
            ResultStatus.FAILED,
            "не заполнен URL сайта, выводить не из чего",
        ),
        (
            {"currency": ""},
            ResultStatus.FAILED,
            "launch currency  != geo currency USD",
        ),
        (
            {"client_budget": Decimal(0)},
            ResultStatus.FAILED,
            "client_budget.amount must be a positive finite number",
        ),
        (
            {"priority_pages": "invalid_string"},
            ResultStatus.FAILED,
            "priority_pages must be a sequence, not a string",
        ),
    ],
)
def test_edge_override_error_precedence_fails_closed(
    tmp_path: Path,
    override_kwargs: dict[str, Any],
    expected_status: ResultStatus,
    error_fragment: str,
) -> None:
    """Error precedence and validation edge cases fail closed with exact error messages."""
    call_kwargs = dict(override_kwargs)
    domain = call_kwargs.pop("domain", CLIENT)
    settings = None if domain == "" else _base_settings()
    result = run_pipeline(
        domain,
        RIVALS3,
        settings,
        outdir=tmp_path,
        source=FixtureSource(),
        **call_kwargs,
    )
    assert result.status is expected_status
    assert result.ran == ()
    assert error_fragment in str(result.error)


@pytest.mark.parametrize(
    ("override_kwargs", "expected_monotonicity", "expected_pages"),
    [
        ({"monotonicity": False}, False, None),
        ({"priority_pages": ()}, True, ()),
    ],
)
def test_falsy_monotonicity_and_empty_sequence_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override_kwargs: dict[str, Any],
    expected_monotonicity: bool,
    expected_pages: Sequence[str] | None,
) -> None:
    """Falsy monotonicity and empty sequence overrides are honored over base values."""
    captured_cfg: list[PipelineSettings] = []
    real_run_collect = runner_module.run_collect

    def spy_run_collect(**kwargs: Any) -> Any:
        captured_cfg.append(kwargs["cfg"])
        return real_run_collect(**kwargs)

    monkeypatch.setattr(runner_module, "run_collect", spy_run_collect)

    base = _base_settings()
    base["priority_pages"] = ("https://client.example/base",)

    result = run_pipeline(
        CLIENT,
        RIVALS3,
        base,
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="collect",
        **override_kwargs,
    )
    assert result.status is not ResultStatus.FAILED
    cfg = captured_cfg[0]
    assert cfg.monotonicity is expected_monotonicity
    if expected_pages is not None:
        assert cfg.priority_pages == expected_pages
