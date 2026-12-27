"""Portable LinkScope entrypoint. Use an installed, reviewed project environment."""

from pathlib import Path
import sys


def main(argv=None):
    # Check before importing project modules, including their newer Python syntax.
    if not (3, 13, 5) <= sys.version_info[:3] < (3, 14, 0):
        print("LinkScope requires Python >=3.13.5,<3.14. See the portable setup instructions.", file=sys.stderr)
        return 2
    repo = Path(__file__).resolve().parents[1]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    try:
        from linkscope.launch.cli import main as launch_main
    except Exception:
        print("LinkScope imports failed. Install the reviewed project dependencies with the selected interpreter; details withheld.", file=sys.stderr)
        return 2
    return launch_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
