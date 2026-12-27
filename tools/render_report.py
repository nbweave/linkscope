#!/usr/bin/env python3
"""Create a separate six-sheet review candidate from an offline canonical XLSX.

Usage: python tools/render_report.py SOURCE.xlsx CANDIDATE.xlsx
The original report and its delivery binding remain untouched.
"""

from __future__ import annotations

import argparse
import hashlib
from io import BytesIO
import json
import sys
from pathlib import Path

import openpyxl

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from linkscope.reporting.client_export import export_client_workbook  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args(argv)
    output = export_client_workbook(args.source, args.candidate)
    snapshot = output.read_bytes()
    wb = openpyxl.load_workbook(BytesIO(snapshot), keep_links=False)
    try:
        source_hash = wb.custom_doc_props["SourceWorkbookSHA256"].value
    finally:
        wb.close()
    print(json.dumps({"candidate": str(output.resolve()),
                      "sha256": hashlib.sha256(snapshot).hexdigest(),
                      "source_sha256": source_hash,
                      "delivery_status": "offline_review_candidate"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
