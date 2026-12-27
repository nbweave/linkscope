"""SA-06 tariff provenance and durable client-delivery policy."""

from __future__ import annotations

import hashlib
import json
import math
import time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker

from linkscope.tariffs.constants import SCHEMA_VERSION as TARIFFS_SCHEMA_VERSION
from linkscope.tariffs.models import TariffsInputError
from linkscope.tariffs.profiles import tier_metadata
from linkscope.tariffs.provenance import (
    normalize_exact_targets,
    target_input_sha256,
)
from linkscope.tariffs.support import positive_money

_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_PATH = _ROOT / "design" / "schemas" / "tariffs.schema.json"
@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def tariff_document_is_valid(document: Any) -> bool:
    """Validate the complete current tariff contract, not a marker dialect."""
    return (
        isinstance(document, Mapping)
        and _finite_json_numbers(document)
        and not any(_validator().iter_errors(document))
    )


def operator_target_mapping_ready(
    document: Any,
    expected_targets: Mapping[str, Any] | None,
) -> bool:
    """Prove that output targets came from this run's exact operator input."""
    if not tariff_document_is_valid(document) or expected_targets is None:
        return False
    meta = tier_metadata(document)
    expected = normalize_exact_targets(expected_targets, tier_order=meta.tier_order)
    if expected is None:
        return False
    mapping = document.get("target_mapping")
    if not isinstance(mapping, Mapping):
        return False
    expected_hash = target_input_sha256(expected, tier_order=meta.tier_order)
    if not (
        mapping.get("mode") == "operator_exact"
        and mapping.get("complete") is True
        and mapping.get("target_input_sha256") == expected_hash
        and mapping.get("unresolved_decisions") == []
    ):
        return False
    tariffs = document.get("tariffs")
    if not isinstance(tariffs, Mapping):
        return False
    emitted: dict[str, Decimal] = {}
    for key in meta.tier_order:
        block = tariffs.get(key)
        if not isinstance(block, Mapping):
            return False
        try:
            amount = positive_money(
                block.get("target_amount"), f"tariffs.{key}.target_amount"
            )
        except TariffsInputError:
            return False
        emitted[key] = amount
    return emitted == expected


def client_tariff_delivery_ready(
    document: Any,
    expected_targets: Mapping[str, Any] | None,
) -> bool:
    """Require exact target mapping plus delivery authority."""
    if not operator_target_mapping_ready(document, expected_targets):
        return False
    mapping = document["target_mapping"]
    return (
        mapping.get("delivery_authority") is True
        and mapping.get("unresolved_decisions") == []
    )


def _provisional_settings_eligible(settings: Any) -> bool:
    targets = (
        getattr(settings, "tariff_targets", None)
        if not isinstance(settings, Mapping)
        else settings.get("tariff_targets")
    )
    if targets is not None:
        return False

    client_budget = (
        getattr(settings, "client_budget", None)
        if not isinstance(settings, Mapping)
        else settings.get("client_budget")
    )
    if client_budget is not None:
        from linkscope.pipeline._budget_host_admission import admitted

        if not admitted(settings):
            return False

    delivery_level = (
        getattr(settings, "delivery_level", None)
        if not isinstance(settings, Mapping)
        else settings.get("delivery_level")
    )
    if delivery_level is not None and str(delivery_level).strip().lower() == "client":
        return False

    narrative_mode = (
        getattr(settings, "narrative_mode", "off")
        if not isinstance(settings, Mapping)
        else settings.get("narrative_mode", "off")
    )
    if not narrative_mode or str(narrative_mode).strip().lower() in ("", "off"):
        return False

    return True


def resumable_tariffs_version(document: Any) -> bool:
    """Whether a tariffs document may be REUSED as a resumable calculation basis.

    Reading and reuse are distinct. A 1.0.0 / 1.1.0 document stays valid and
    readable under its own contract (tariff_document_is_valid, readiness and
    report reads of an old bound run). It predates the 2026-10-16 article
    withholding and its receiver restriction, so a resumed run never carries
    it into new forecast, plan or narrative work: tariffs are regenerated.
    """
    return isinstance(document, Mapping) and document.get("schema_version") == TARIFFS_SCHEMA_VERSION


def _provisional_document_eligible(document: Any) -> bool:
    if not isinstance(document, Mapping):
        return False
    if not tariff_document_is_valid(document) or not resumable_tariffs_version(document):
        return False
    mapping = document.get("target_mapping")
    if not isinstance(mapping, Mapping):
        return False
    return not (
        mapping.get("mode") != "competitor_proposal"
        or mapping.get("complete") is not False
        or mapping.get("delivery_authority") is not False
    )


def _provisional_run_start_valid(outdir: Path) -> Mapping[str, Any] | None:
    from linkscope.pipeline._run_start import RunStartError, read_run_start

    try:
        start = read_run_start(outdir)
    except (RunStartError, OSError):
        return None
    if not isinstance(start, Mapping):
        return None
    try:
        from linkscope.pipeline.time_policy import deadline_expired

        expired = deadline_expired(start["deadline_unix"], now=time.time())
    except (ValueError, TypeError):
        return None
    if expired:
        return None
    return start


def _resolve_provisional_handoff_dir(outdir: Path, settings: Any) -> Path | None:
    handoff_cfg = (
        getattr(settings, "narrative_handoff", None)
        if not isinstance(settings, Mapping)
        else settings.get("narrative_handoff")
    )
    if handoff_cfg:
        handoff_dir = Path(handoff_cfg)
        if not handoff_dir.is_dir():
            fallback = outdir / ".narrative-handoff"
            return fallback if fallback.is_dir() else None
        return handoff_dir
    fallback = outdir / ".narrative-handoff"
    return fallback if fallback.is_dir() else None


def _provisional_identity_valid(
    handoff_dir: Path, start: Mapping[str, Any], doc_run_id: Any, *, outdir: Path,
) -> Mapping[str, Any] | None:
    from linkscope.narrative.protocol import _assert_hashes, _assert_run_anchor, _load_identity
    from linkscope.pipeline._run_start import run_start_matches

    identity_path = handoff_dir / "identity.json"
    if not identity_path.is_file():
        return None
    try:
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(identity, Mapping):
        return None
    if identity.get("clock_version") == "2.0.0":
        try:
            identity = _load_identity(handoff_dir)
            _assert_run_anchor(outdir, identity)
        except Exception:
            return None
    if not run_start_matches(start, identity):
        return None
    if not doc_run_id or identity.get("run_id") != doc_run_id:
        return None
    try:
        _assert_hashes(handoff_dir, identity)
    except Exception:
        return None
    return identity


def _provisional_host_timing(identity: Any, settings: Any) -> bool:
    """Use the narrative owner's exception only after its identity was verified."""
    from linkscope.narrative.protocol import _advisory_host_authoring, remaining_deadline, resolve_provider

    mode = (settings.get("narrative_mode") if isinstance(settings, Mapping)
            else getattr(settings, "narrative_mode", None))
    if not (isinstance(identity, Mapping) and identity.get("provider") == "host"
            and mode == "host" and _advisory_host_authoring(identity, resolve_provider("host"))):
        return False
    try:
        return remaining_deadline(identity, now=time.time()) > 0
    except Exception:
        return False


def _provisional_budget_valid(
    handoff_dir: Path, *, identity: Any = None, settings: Any = None,
) -> bool:
    from linkscope.narrative.constants import NARRATIVE_BUDGET_SECONDS

    usage_path = handoff_dir / "usage.json"
    if not usage_path.is_file():
        return True
    try:
        usage = json.loads(usage_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(usage, Mapping):
        return False
    value = usage.get("elapsed_seconds")
    if value is not None and type(value) not in (int, float, str):
        return False
    try:
        elapsed_seconds = float(value or 0.0)
    except (ValueError, TypeError, OverflowError):
        return False
    if not math.isfinite(elapsed_seconds) or elapsed_seconds < 0:
        return False
    return (elapsed_seconds < float(NARRATIVE_BUDGET_SECONDS)
            or _provisional_host_timing(identity, settings))


_PROVISIONAL_STAGE_NAMES = (
    "raw.json",
    "classified.json",
    "analysis.json",
    "tariffs.json",
    "forecast.json",
    "plan.json",
)


def _provisional_load_stage_docs(outdir: Path) -> dict[str, Any] | None:
    stage_docs: dict[str, Any] = {}
    for s_name in _PROVISIONAL_STAGE_NAMES:
        s_path = outdir / s_name
        if not s_path.is_file():
            return None
        try:
            s_doc = json.loads(s_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(s_doc, Mapping):
            return None
        stage_docs[s_name] = s_doc
    return stage_docs


def _hashes_match_disk(outdir: Path, expected_hashes: Mapping[str, Any]) -> bool:
    from linkscope.narrative.io import sha256_file

    for fname, expected_hash in expected_hashes.items():
        fpath = outdir / fname
        if not fpath.is_file():
            return False
        try:
            if sha256_file(fpath) != expected_hash:
                return False
        except OSError:
            return False
    return True


def _provisional_checkpoints_valid(outdir: Path) -> bool:
    from linkscope.pipeline.manifest import sealed_report_binding_checkpoint_upstream

    rb_path = outdir / "report-binding.json"
    if rb_path.is_file():
        try:
            rb_doc = json.loads(rb_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        if not isinstance(rb_doc, Mapping):
            return False
        upstream_hashes = rb_doc.get("upstream_sha256")
        if not isinstance(upstream_hashes, Mapping):
            return False
        if not _hashes_match_disk(outdir, upstream_hashes):
            return False

    try:
        sealed_checkpoint = sealed_report_binding_checkpoint_upstream(outdir)
    except Exception:
        return False
    if sealed_checkpoint is not None:
        if not isinstance(sealed_checkpoint, Mapping):
            return False
        if not _hashes_match_disk(outdir, sealed_checkpoint):
            return False
    return True


def _provisional_evidence_matches(
    stage_docs: Mapping[str, Any], doc_run_id: Any, expected_evidence_sha: Any
) -> bool:
    from linkscope.narrative.evidence import build_evidence_packet
    from linkscope.narrative.io import canonical_json_bytes

    try:
        packet = build_evidence_packet(
            stage_docs["analysis.json"],
            stage_docs["tariffs.json"],
            stage_docs["forecast.json"],
            stage_docs["plan.json"],
            run_id=doc_run_id,
        )
        packet_bytes = canonical_json_bytes(packet)
        packet_sha = hashlib.sha256(packet_bytes).hexdigest()
    except Exception:
        return False
    return packet_sha == expected_evidence_sha


def _provisional_manifest_settings_match(outdir: Path, settings: Any) -> bool:
    from linkscope.pipeline.manifest import (
        MANIFEST_NAME,
        _hash_value,
        settings_descriptor,
    )
    from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings

    manifest_path = outdir / MANIFEST_NAME
    if not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(manifest, Mapping):
        return False

    manifest_settings = manifest.get("input", {}).get("settings")
    if not isinstance(manifest_settings, Mapping):
        return False

    if isinstance(settings, PipelineSettings):
        try:
            current_settings_desc = settings_descriptor(settings)
        except Exception:
            return False
    elif isinstance(settings, Mapping):
        try:
            parsed = parse_pipeline_settings(settings)
            current_settings_desc = settings_descriptor(parsed)
        except Exception:
            return False
    else:
        return False

    if current_settings_desc != manifest_settings:
        return False
    return manifest.get("hashes", {}).get("settings_sha256") == _hash_value(current_settings_desc)


def _provisional_budget_matches(path: Path, settings: Any, document: Any) -> bool:
    from linkscope.pipeline._budget_host_admission import admitted

    anchor_tier = tier_metadata(document).anchor_tier
    return getattr(settings, "client_budget", None) is None or (
        admitted(settings, path)
        and Decimal(str(document["tariffs"][anchor_tier]["target_amount"])) == settings.client_budget
    )


def provisional_tariffs_reuse_allowed(
    path: Path, settings: Any, document: Any
) -> bool:
    """Decouple reuse of unchanged provisional tariff calculation for narrative-only continuation.

    Provisional tariffs in tariffs.json can be reused ONLY if:
    1. tariff_targets is None; client_budget is absent or this settings instance
       has a private, verified automatic report-suffix admission with the same
       minimum amount. That admission never marks the targets operator-exact.
    2. settings.delivery_level != "client" (genuinely client-ready requests must be refused!).
    3. settings.narrative_mode != "off" (continuation is for narrative).
    4. tariffs.json document is valid tariff schema and mode is competitor_proposal (complete: false, delivery_authority: false).
    5. outdir has run-start.json, valid, and deadline has not expired (current time < deadline_unix).
    6. narrative handoff directory (either cfg.narrative_handoff or outdir / ".narrative-handoff") exists with valid identity.json.
    7. run_start_matches(start, identity) is True (same invocation_id, started_unix, deadline_unix).
    8. identity["run_id"] matches tariffs document run_id.
    9. handoff hashes match (_assert_hashes checks evidence_sha256, prompt_sha256, schema_sha256 against handoff files).
    10. usage is finite/nonnegative and has operational budget remaining; the
        verified fresh canonical HOST reader shares the narrative owner's
        advisory timing exception. Original global expiry remains enforced.
    11. immutable six upstream bytes: all 6 stage files (raw.json, classified.json, analysis.json, tariffs.json, forecast.json, plan.json) exist and are valid JSON. If report-binding.json or sealed manifest checkpoint exists, their hashes match disk. And canonical_json_bytes(build_evidence_packet(analysis, tariffs, forecast, plan, run_id=run_id)) matches identity["evidence_sha256"].
    12. settings in run-manifest.json match current settings (no settings mutations).
    """
    if not _provisional_document_eligible(document):
        return False
    if not _provisional_settings_eligible(settings) or not _provisional_budget_matches(path, settings, document):
        return False

    outdir = path.parent
    start = _provisional_run_start_valid(outdir)
    if start is None:
        return False

    handoff_dir = _resolve_provisional_handoff_dir(outdir, settings)
    if handoff_dir is None:
        return False

    identity = _provisional_identity_valid(
        handoff_dir, start, document.get("run_id"), outdir=outdir,
    )
    if identity is None:
        return False

    if not _provisional_budget_valid(handoff_dir, identity=identity, settings=settings):
        return False

    stage_docs = _provisional_load_stage_docs(outdir)
    if stage_docs is None:
        return False

    if not _provisional_checkpoints_valid(outdir):
        return False

    if not _provisional_evidence_matches(
        stage_docs, document.get("run_id"), identity.get("evidence_sha256")
    ):
        return False

    return _provisional_manifest_settings_match(outdir, settings)



def cached_tariffs_match_settings(path: Path, settings: Any) -> bool:
    """Bind normal resume to the current validated PipelineSettings."""
    if not path.is_file():
        return False
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(document, Mapping):
        return False
    targets = (
        getattr(settings, "tariff_targets", None)
        if not isinstance(settings, Mapping)
        else settings.get("tariff_targets")
    )
    if targets is not None:
        # Reuse, not reading: the mapping proof alone stays version-neutral.
        return resumable_tariffs_version(document) and operator_target_mapping_ready(
            document, targets
        )
    return provisional_tariffs_reuse_allowed(path, settings, document)


def load_tariff_delivery_readiness(workbook_path: Path | None) -> bool | None:
    """Load sibling tariffs + manifest evidence for the disposition seam."""
    if workbook_path is None or not workbook_path.is_file():
        return None
    tariffs_path = workbook_path.with_name("tariffs.json")
    manifest_path = workbook_path.with_name("run-manifest.json")
    if not tariffs_path.is_file() or not manifest_path.is_file():
        return False
    try:
        document = json.loads(tariffs_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    expected = _manifest_targets(manifest)
    return client_tariff_delivery_ready(document, expected)


def _manifest_targets(manifest: Any) -> Mapping[str, Any] | None:
    if not isinstance(manifest, Mapping):
        return None
    input_block = manifest.get("input")
    if not isinstance(input_block, Mapping):
        return None
    settings = input_block.get("settings")
    if not isinstance(settings, Mapping):
        return None
    tariff = settings.get("tariff")
    if not isinstance(tariff, Mapping):
        return None
    targets = tariff.get("tariff_targets")
    return targets if isinstance(targets, Mapping) else None


def _finite_json_numbers(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, int | str):
        return True
    if isinstance(value, Mapping):
        return all(_finite_json_numbers(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_finite_json_numbers(item) for item in value)
    return True
