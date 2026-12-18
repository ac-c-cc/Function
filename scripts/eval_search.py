#!/usr/bin/env python3
"""Evaluate session search quality and report database body coverage.

Examples:
    python scripts/eval_search.py --mode both
    python scripts/eval_search.py --database E:/function/bridge/database
    python scripts/eval_search.py --snapshot E:/function/bridge/tmp/search_schema.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from function_bridge.search_eval import (  # noqa: E402
    DEFAULT_FIXTURE, api_schema, coverage_report, evaluate_fixture, load_fixture, build_eval_db,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    parser.add_argument("--split", choices=("all", "train", "holdout"), default="all")
    parser.add_argument("--mode", choices=("legacy", "new", "both"), default="both")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--database", help="optional real database for a coverage report")
    parser.add_argument("--snapshot", help="write an API response shape snapshot here")
    parser.add_argument("--json", action="store_true", help="print full JSON output")
    args = parser.parse_args(argv)

    modes = ["legacy", "new"] if args.mode == "both" else [args.mode]
    reports = []
    for mode in modes:
        report = evaluate_fixture(Path(args.fixture), mode=mode, split=args.split, limit=args.limit)
        reports.append(report)

    output: dict[str, object] = {"reports": reports}
    if args.database:
        output["coverage"] = coverage_report(Path(args.database))
    if args.snapshot:
        fixture = load_fixture(Path(args.fixture))
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            db = build_eval_db(fixture["documents"], Path(raw))
            sample = db.search_bodies("我下午想喝点冰的咖啡", limit=3)
            schema = api_schema(sample)
        Path(args.snapshot).parent.mkdir(parents=True, exist_ok=True)
        Path(args.snapshot).write_text(json.dumps(schema, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        output["apiSnapshot"] = schema

    if args.json:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        for report in reports:
            print(f"[{report['mode']}] split={report['split']}")
            for bucket, metrics in report["summary"].items():
                print(f"  {bucket}: {json.dumps(metrics, ensure_ascii=False)}")
        if "coverage" in output:
            cov = output["coverage"]
            print(f"[coverage] {cov['totalSearchableBodies']}/{cov['totalRecords']} "
                  f"({cov['coverage']:.1%})")
            for agent, info in cov["agents"].items():
                print(f"  {agent}: {json.dumps(info, ensure_ascii=False)}")
        if "apiSnapshot" in output:
            print(f"[apiSnapshot] {json.dumps(output['apiSnapshot'], ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
