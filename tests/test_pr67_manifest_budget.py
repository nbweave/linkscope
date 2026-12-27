# -*- coding: utf-8 -*-
"""PR67 F4 verification: exact_nonspam_row_budget manifest binding and resume guards.

Verifies:
1. source_descriptor includes exact_nonspam_row_budget for injected sources.
2. Changing budget changes source_descriptor and build_run_manifest fingerprint.
3. run_pipeline resume in same outdir under changed ceiling fails closed
   (ResultStatus.FAILED / ManifestMismatchError) and prevents silent reuse of raw.json.
4. run_pipeline resume with unchanged ceiling resumes cleanly (skips collect, reuses raw.json).
5. Handling of absent budget, default 0, and invalid value rejection.
6. Wrappers (delegating, inner _source / source attributes) and named sources.
7. Secret safety: no credentials or raw __dict__ exposed in descriptor or manifest.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from linkscope.pipeline.manifest import (
    ManifestMismatchError,
    build_run_manifest,
    ensure_run_manifest,
    source_descriptor,
)
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.status import ResultStatus
from linkscope.sources import ahrefs
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets
from tests.test_d01_lifecycle import (
    CLIENT,
    DAY,
    RIVALS,
    CollectionTransport,
    settings,
    source_for,
)


@pytest.fixture(autouse=True)
def no_network() -> Any:
    with block_sockets():
        yield


# ---------------------------------------------------------------------------
# 1. source_descriptor includes exact_nonspam_row_budget
# ---------------------------------------------------------------------------


def test_source_descriptor_includes_exact_nonspam_row_budget() -> None:
    """Injected source descriptor contains normalized exact_nonspam_row_budget."""
    transport = CollectionTransport()
    source = source_for(transport, budget=5000)
    descriptor = source_descriptor(source)

    assert "exact_nonspam_row_budget" in descriptor
    assert descriptor["exact_nonspam_row_budget"] == 5000


def test_source_descriptor_includes_default_zero_budget_for_ahrefs() -> None:
    """AhrefsSource default budget (0) is present and normalized as int 0."""
    transport = CollectionTransport()
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        today=DAY,
        retries=0,
        sleep=lambda _seconds: None,
        clock=lambda: 0.0,
    )
    descriptor = source_descriptor(source)

    assert "exact_nonspam_row_budget" in descriptor
    assert descriptor["exact_nonspam_row_budget"] == 0


def test_source_descriptor_custom_source_integer_budget() -> None:
    """Custom source object with exact_nonspam_row_budget is included."""

    class CustomSource:
        exact_nonspam_row_budget = 12000

    descriptor = source_descriptor(CustomSource())
    assert descriptor["exact_nonspam_row_budget"] == 12000


# ---------------------------------------------------------------------------
# 2. Changing budget changes source_descriptor and build_run_manifest fingerprint
# ---------------------------------------------------------------------------


def test_changing_budget_changes_descriptor_and_manifest_fingerprint() -> None:
    """Budget change alters source_descriptor, source_sha256 and manifest fingerprint."""
    transport = CollectionTransport()
    source1 = source_for(transport, budget=1000)
    source2 = source_for(transport, budget=2000)

    desc1 = source_descriptor(source1)
    desc2 = source_descriptor(source2)

    assert desc1["exact_nonspam_row_budget"] == 1000
    assert desc2["exact_nonspam_row_budget"] == 2000
    assert desc1 != desc2

    cfg = parse_pipeline_settings(settings())
    manifest1 = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS),
        source=source1,
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="run-001",
    )
    manifest2 = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS),
        source=source2,
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="run-002",
    )

    assert manifest1["input"]["source"]["exact_nonspam_row_budget"] == 1000
    assert manifest2["input"]["source"]["exact_nonspam_row_budget"] == 2000
    assert manifest1["hashes"]["source_sha256"] != manifest2["hashes"]["source_sha256"]
    assert manifest1["fingerprint"] != manifest2["fingerprint"]


# ---------------------------------------------------------------------------
# 3. Resume under changed ceiling fails closed and does not reuse raw.json
# ---------------------------------------------------------------------------


def test_injected_source_resume_under_changed_ceiling_fails_closed(tmp_path: Path) -> None:
    """Resuming in existing outdir with changed source budget fails and protects raw.json."""
    outdir = tmp_path / "run_injected"

    # Initial run under budget 1000
    transport1 = CollectionTransport()
    source1 = source_for(transport1, budget=1000)
    result1 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings=settings(),
        source=source1,
        outdir=outdir,
        stop_after="collect",
    )
    assert result1.status is not ResultStatus.FAILED
    assert result1.ran == ("collect",)

    raw_path = outdir / "raw.json"
    manifest_path = outdir / "run-manifest.json"
    assert raw_path.exists()
    assert manifest_path.exists()
    raw_content_before = raw_path.read_bytes()

    # Resume attempt with changed ceiling (budget 2000)
    transport2 = CollectionTransport()
    source2 = source_for(transport2, budget=2000)
    result2 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings=settings(),
        source=source2,
        outdir=outdir,
        stop_after="collect",
    )

    # Must fail closed with ResultStatus.FAILED
    assert result2.status is ResultStatus.FAILED
    assert "run manifest mismatch" in str(result2.error)
    assert "source" in str(result2.error)
    assert result2.ran == ()

    # raw.json must not be modified or overwritten
    assert raw_path.read_bytes() == raw_content_before


def test_ensure_run_manifest_raises_mismatch_on_changed_budget(tmp_path: Path) -> None:
    """Direct ensure_run_manifest call raises ManifestMismatchError on changed budget."""
    outdir = tmp_path / "run_direct_manifest"
    transport = CollectionTransport()
    source1 = source_for(transport, budget=1000)
    source2 = source_for(transport, budget=2000)
    cfg = parse_pipeline_settings(settings())

    manifest1 = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS),
        source=source1,
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="run-initial",
    )
    ensure_run_manifest(outdir, manifest1, force=False)

    manifest2 = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS),
        source=source2,
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="run-changed",
    )
    with pytest.raises(ManifestMismatchError, match="run manifest mismatch \\(source\\)"):
        ensure_run_manifest(outdir, manifest2, force=False)


def test_resume_under_reduced_budget_fails_closed(tmp_path: Path) -> None:
    """Reducing the budget (e.g. 5000 -> 1000) also detects mismatch and fails closed."""
    outdir = tmp_path / "run_reduced"
    transport1 = CollectionTransport()
    source1 = source_for(transport1, budget=5000)
    result1 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings=settings(),
        source=source1,
        outdir=outdir,
        stop_after="collect",
    )
    assert result1.status is not ResultStatus.FAILED

    transport2 = CollectionTransport()
    source2 = source_for(transport2, budget=1000)
    result2 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings=settings(),
        source=source2,
        outdir=outdir,
        stop_after="collect",
    )
    assert result2.status is ResultStatus.FAILED
    assert "run manifest mismatch" in str(result2.error)


# ---------------------------------------------------------------------------
# 4. Resume with unchanged ceiling resumes cleanly
# ---------------------------------------------------------------------------


def test_injected_source_resume_with_unchanged_ceiling_resumes_cleanly(tmp_path: Path) -> None:
    """Resuming with identical budget reuses raw.json and skips collection."""
    outdir = tmp_path / "run_unchanged"

    transport1 = CollectionTransport()
    source1 = source_for(transport1, budget=3000)
    result1 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings=settings(),
        source=source1,
        outdir=outdir,
        stop_after="collect",
    )
    assert result1.status is not ResultStatus.FAILED
    assert result1.ran == ("collect",)

    # Resume with exact same budget
    transport2 = CollectionTransport()
    source2 = source_for(transport2, budget=3000)
    result2 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings=settings(),
        source=source2,
        outdir=outdir,
        stop_after="collect",
    )
    assert result2.status is not ResultStatus.FAILED
    assert result2.ran == ()
    assert "collect" in result2.skipped
    # No calls dispatched to source2
    assert len(transport2.calls) == 0


# ---------------------------------------------------------------------------
# 5. Handling of absent budget, default 0, and invalid values
# ---------------------------------------------------------------------------


def test_absent_budget_omitted_cleanly() -> None:
    """A source without exact_nonspam_row_budget omits the field without error."""

    class PlainSource:
        pass

    desc = source_descriptor(PlainSource())
    assert "exact_nonspam_row_budget" not in desc

    fixture_desc = source_descriptor(FixtureSource())
    assert "exact_nonspam_row_budget" not in fixture_desc


def test_none_or_empty_budget_defaults_to_zero() -> None:
    """None, 0, or whitespace-only string budget normalizes to integer 0."""

    class SourceNone:
        exact_nonspam_row_budget = None

    class SourceZero:
        exact_nonspam_row_budget = 0

    class SourceEmptyStr:
        exact_nonspam_row_budget = "   "

    assert source_descriptor(SourceNone())["exact_nonspam_row_budget"] == 0
    assert source_descriptor(SourceZero())["exact_nonspam_row_budget"] == 0
    assert source_descriptor(SourceEmptyStr())["exact_nonspam_row_budget"] == 0


def test_valid_budget_coercion() -> None:
    """Integral strings, integral Decimals, and integral floats coerce to int."""

    class SourceStr:
        exact_nonspam_row_budget = " 15000 "

    class SourceDecimal:
        exact_nonspam_row_budget = Decimal("7500")

    class SourceFloat:
        exact_nonspam_row_budget = 250.0

    assert source_descriptor(SourceStr())["exact_nonspam_row_budget"] == 15000
    assert source_descriptor(SourceDecimal())["exact_nonspam_row_budget"] == 7500
    assert source_descriptor(SourceFloat())["exact_nonspam_row_budget"] == 250


@pytest.mark.parametrize(
    "invalid_value,match_message",
    [
        (True, "must be an integer"),
        (False, "must be an integer"),
        (-1, "must be >= 0"),
        (-500, "must be >= 0"),
        ("invalid", "must be an integer"),
        (3.14, "must be an integer"),
        (Decimal("10.5"), "must be an integer"),
        ([100], "must be an integer"),
        ({"budget": 100}, "must be an integer"),
    ],
    ids=[
        "bool-true",
        "bool-false",
        "negative-one",
        "negative-large",
        "bad-string",
        "fractional-float",
        "fractional-decimal",
        "list-value",
        "dict-value",
    ],
)
def test_invalid_budget_values_rejected_cleanly(invalid_value: Any, match_message: str) -> None:
    """Invalid budget types or negative values raise PipelineError cleanly."""

    class InvalidSource:
        exact_nonspam_row_budget = invalid_value

    with pytest.raises(PipelineError, match=match_message):
        source_descriptor(InvalidSource())


# ---------------------------------------------------------------------------
# 6. Wrappers and named sources
# ---------------------------------------------------------------------------


def test_wrapper_with_private_source_unwrapped() -> None:
    """Wrapper having _source attribute delegates budget inspection to inner source."""

    class PrivateWrapper:
        def __init__(self, inner: Any) -> None:
            self._source = inner

    inner = source_for(CollectionTransport(), budget=8000)
    wrapper = PrivateWrapper(inner)
    desc = source_descriptor(wrapper)
    assert desc["exact_nonspam_row_budget"] == 8000


def test_wrapper_with_public_source_unwrapped() -> None:
    """Wrapper having source attribute delegates budget inspection to inner source."""

    class PublicWrapper:
        def __init__(self, inner: Any) -> None:
            self.source = inner

    inner = source_for(CollectionTransport(), budget=9500)
    wrapper = PublicWrapper(inner)
    desc = source_descriptor(wrapper)
    assert desc["exact_nonspam_row_budget"] == 9500


def test_delegating_wrapper_with_getattr_unwrapped() -> None:
    """Transparent wrapper delegating __getattr__ is correctly inspected."""

    class DelegatingWrapper:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    inner = source_for(CollectionTransport(), budget=11000)
    wrapper = DelegatingWrapper(inner)
    desc = source_descriptor(wrapper)
    assert desc["exact_nonspam_row_budget"] == 11000


def test_nested_wrapper_chain_unwrapped() -> None:
    """Multi-layer wrapper chain successfully resolves the underlying budget."""

    class LayerA:
        def __init__(self, inner: Any) -> None:
            self._source = inner

    class LayerB:
        def __init__(self, inner: Any) -> None:
            self.source = inner

    inner = source_for(CollectionTransport(), budget=4200)
    wrapped = LayerA(LayerB(inner))
    desc = source_descriptor(wrapped)
    assert desc["exact_nonspam_row_budget"] == 4200


def test_wrapper_overriding_budget_takes_precedence() -> None:
    """Wrapper that explicitly defines exact_nonspam_row_budget overrides delegate."""

    class OverridingWrapper:
        def __init__(self, inner: Any, budget: int) -> None:
            self._source = inner
            self.exact_nonspam_row_budget = budget

    inner = source_for(CollectionTransport(), budget=1000)
    wrapper = OverridingWrapper(inner, budget=9999)
    desc = source_descriptor(wrapper)
    assert desc["exact_nonspam_row_budget"] == 9999


def test_wrapper_wrapping_source_without_budget_omits_field() -> None:
    """Wrapper wrapping a plain source without budget cleanly omits the field."""

    class PlainWrapper:
        def __init__(self, inner: Any) -> None:
            self._source = inner

    class NoBudgetSource:
        pass

    desc = source_descriptor(PlainWrapper(NoBudgetSource()))
    assert "exact_nonspam_row_budget" not in desc


def test_named_source_descriptor_and_pipeline_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Named source 'ahrefs' descriptor is stable, and settings bind budget in pipeline."""
    # Named source descriptor itself identifies the kind
    desc = source_descriptor("ahrefs")
    assert desc["kind"] == "ahrefs"
    assert "exact_nonspam_row_budget" not in desc

    # In pipeline, named source budget is bound via settings descriptor
    class OfflineAhrefs(AhrefsSource):
        def __init__(self, **kwargs: Any) -> None:
            transport = CollectionTransport()
            super().__init__(
                transport=transport,
                api_key=DUMMY_API_KEY,
                today=DAY,
                retries=0,
                sleep=lambda _seconds: None,
                clock=lambda: 0.0,
                **kwargs,
            )

    monkeypatch.setattr(ahrefs, "AhrefsSource", OfflineAhrefs)
    outdir = tmp_path / "named_run"

    # Run 1 with budget 1000
    res1 = run_pipeline(
        CLIENT,
        list(RIVALS),
        form := settings(exact_nonspam_row_budget=1000),
        source="ahrefs",
        outdir=outdir,
        stop_after="collect",
    )
    assert res1.status is not ResultStatus.FAILED
    assert res1.ran == ("collect",)

    # Run 2 with changed budget 2000 -> mismatch on settings
    res2 = run_pipeline(
        CLIENT,
        list(RIVALS),
        settings(exact_nonspam_row_budget=2000),
        source="ahrefs",
        outdir=outdir,
        stop_after="collect",
    )
    assert res2.status is ResultStatus.FAILED
    assert "run manifest mismatch" in str(res2.error)

    # Run 3 with unchanged budget 1000 -> resume succeeds
    res3 = run_pipeline(
        CLIENT,
        list(RIVALS),
        form,
        source="ahrefs",
        outdir=outdir,
        stop_after="collect",
    )
    assert res3.status is not ResultStatus.FAILED
    assert res3.ran == ()
    assert "collect" in res3.skipped


# ---------------------------------------------------------------------------
# 7. Secret safety: credentials or raw __dict__ are never exposed
# ---------------------------------------------------------------------------


def test_secret_bearing_source_never_exposes_secrets() -> None:
    """API keys, passwords, and arbitrary __dict__ fields are not exposed in descriptor."""

    class SecretSource:
        api_key = "super-secret-token"
        token = "bearer-secret-xyz"
        password = "admin-password-123"
        exact_nonspam_row_budget = 6500

    desc = source_descriptor(SecretSource())
    assert "api_key" not in desc
    assert "token" not in desc
    assert "password" not in desc
    assert desc["exact_nonspam_row_budget"] == 6500
    serialized = str(desc)
    assert "super-secret-token" not in serialized
    assert "bearer-secret-xyz" not in serialized
    assert "admin-password-123" not in serialized
