"""Process-local admission for one frozen automatic budget-only host report.

This fact cannot enter JSON settings or grant a fresh narrative/collection run.
The automatic controller's write-once checkpoint binds all six computed
upstreams; the normal manifest and provisional tariff checks still apply.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any

from linkscope.pipeline._budget_host_admission import _grant, admitted as admitted, clear as clear

_MAX_BYTES = 104_857_600
_UPSTREAM = ("raw.json", "classified.json", "analysis.json", "tariffs.json", "forecast.json", "plan.json")


def manifest_snapshot(outdir: Path) -> str:
    """Hash immutable manifest identity, excluding the core's mutable lifecycle."""
    from linkscope.launch.session_protocol import strict_json
    from linkscope.launch.spec import fingerprint
    from linkscope.pipeline.manifest import (
        REPORT_BINDING_CHECKPOINT_KEY, REPORT_BINDING_LIFECYCLE_KEY,
        verify_stored_manifest_identity,
    )

    manifest = strict_json(outdir / "run-manifest.json", max_bytes=_MAX_BYTES)
    if not isinstance(manifest, dict) or not verify_stored_manifest_identity(manifest):
        raise ValueError("invalid original manifest identity")
    mutable = {REPORT_BINDING_CHECKPOINT_KEY, REPORT_BINDING_LIFECYCLE_KEY}
    return fingerprint({key: value for key, value in manifest.items() if key not in mutable})


def controller_snapshot_matches(run: Path, original: Any, state: Any, outdir: Path, handoff: Path) -> bool:
    """Read the same original controller proof in launcher and suffix admission."""
    from linkscope.launch.session_protocol import file_hash, strict_json
    from linkscope.launch.spec import fingerprint
    from linkscope.pipeline._run_start import read_run_start, run_start_matches

    try:
        result = strict_json(run / "pipeline-result.json")
        clock = read_run_start(outdir)
        identity = strict_json(handoff / "identity.json")
        upstream = {name:file_hash(outdir / name, max_bytes=_MAX_BYTES) for name in _UPSTREAM}
        return (
            isinstance(state, dict) and isinstance(result, dict) and isinstance(identity, dict)
            and clock is not None and result.get("host_state_sha256") == fingerprint(state)
            and state.get("launch_sha256") == fingerprint(original)
            and state.get("clock_sha256") == fingerprint(clock)
            and state.get("identity_sha256") == fingerprint(identity)
            and identity.get("provider") == "host" and run_start_matches(clock, identity)
            and state.get("invocation_id") == clock["invocation_id"]
            and state.get("upstream_sha256") == upstream
            and state.get("manifest_identity_sha256") == manifest_snapshot(outdir)
        )
    except Exception:
        return False


def admit(settings: Any, outdir: Path) -> bool:
    """Verify existing controller authority before relaxing the settings guard."""
    from linkscope.launch.inputs import local_path, read_json
    from linkscope.launch.spec import fingerprint, load
    from linkscope.pipeline.tariff_delivery import provisional_tariffs_reuse_allowed

    clear(settings)
    try:
        outdir = local_path(outdir)
        run = outdir.parent
        handoff = outdir / ".narrative-handoff"
        if ((settings.narrative_handoff and local_path(settings.narrative_handoff) != handoff)
                or (settings.narrative_response and local_path(settings.narrative_response) != handoff / "response.json")):
            return False
        original = load(run)
        budget = Decimal(str(settings.client_budget))
        if (outdir != run / "pipeline" or original.get("version") != 2
                or original.get("output") != "host" or "tariff_targets" in original
                or Decimal(original["client_budget"]) != budget
                or not budget.is_finite() or budget <= 0):
            return False
        state = read_json(run / "host-state.json")
        result = read_json(run / "pipeline-result.json")
        if (not isinstance(state, dict) or state.get("launch_sha256") != fingerprint(original)
                or not isinstance(result, dict) or result.get("status") != "AWAITING_HOST_RESPONSE"):
            return False
        if not controller_snapshot_matches(run, original, state, outdir, handoff):
            return False
        from linkscope.tariffs.profiles import tier_metadata

        _grant(settings, outdir, budget)
        document = read_json(outdir / "tariffs.json", max_bytes=_MAX_BYTES)
        anchor_tier = tier_metadata(document).anchor_tier
        if (Decimal(str(document["tariffs"][anchor_tier]["target_amount"])) != budget
                or not provisional_tariffs_reuse_allowed(outdir / "tariffs.json", settings, document)):
            clear(settings)
            return False
        return True
    except Exception:
        clear(settings)
        return False
