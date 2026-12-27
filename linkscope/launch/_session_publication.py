"""Reconcile only publication files newly created by an automatic session."""

from pathlib import Path
from uuid import uuid4

from linkscope.launch import session_protocol as protocol
from linkscope.launch.inputs import local_path

_PUBLICATION_NAMES = (
    "pipeline/report.xlsx", "pipeline/report.xlsx.tmp", "pipeline/report-binding.json",
    "pipeline/report-binding.json.tmp", "finish-result.json", "pipeline-result.json",
)


def snapshot(run: Path) -> set[Path]:
    return {run / name for name in _PUBLICATION_NAMES if (run / name).exists()}


def _paths(run: Path) -> list[Path]:
    paths = [run / name for name in _PUBLICATION_NAMES[:-1]]
    result_path = run / "pipeline-result.json"
    if result_path.exists():
        try:
            result = protocol.strict_json(result_path)
            if result.get("report") or result.get("provisional_report"):
                paths.append(result_path)
        except Exception:
            pass
    return paths


def _quarantine(path: Path, directory: Path) -> bool:
    try:
        path = local_path(path)
        directory.mkdir(mode=0o700, exist_ok=True)
        path.rename(directory / path.name)
        return True
    except Exception:
        try:
            local_path(path).unlink(missing_ok=True)
            return True
        except Exception:
            return False


def withhold(run: Path, before: set[Path]) -> bool:
    """Preserve earlier files and upstreams; retain fresh bytes when possible."""
    directory = run / (".cancelled-publication-" + uuid4().hex)
    outcomes = [_quarantine(path, directory) for path in _paths(run)
                if path not in before and path.exists()]
    return all(outcomes)
