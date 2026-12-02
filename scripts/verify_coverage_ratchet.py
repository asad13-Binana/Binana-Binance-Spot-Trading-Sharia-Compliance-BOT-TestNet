from __future__ import annotations

"""Enforce a non-regressing coverage floor while keeping the 85% target explicit."""

import argparse
import json
import math
from pathlib import Path


def measured_percent(path: Path) -> float:
    data = json.loads(path.read_text(encoding="utf-8"))
    totals = data.get("totals", {})
    value = totals.get("percent_covered")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("coverage JSON lacks totals.percent_covered")
    if not math.isfinite(value):
        raise ValueError("coverage percent_covered is non-finite")
    if not 0 <= value <= 100:
        raise ValueError("coverage percent_covered out of range [0, 100]")
    covered = totals.get("num_statements", 0)
    covered_covered = totals.get("covered_lines", 0)
    if covered:
        computed = covered_covered / covered * 100
        if abs(computed - value) > 0.01:
            raise ValueError("coverage percent_covered does not match counts")
    return float(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("coverage_json", type=Path)
    parser.add_argument("--minimum", type=float, required=True)
    parser.add_argument("--target", type=float, default=85.0)
    args = parser.parse_args(argv)
    try:
        actual = measured_percent(args.coverage_json)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"FAIL: coverage evidence is invalid: {exc}")
        return 1
    print(f"coverage={actual:.2f}% non-regression-floor={args.minimum:.2f}% target={args.target:.2f}%")
    if actual < args.minimum:
        print("FAIL: coverage regressed below the recorded floor")
        return 1
    if actual < args.target:
        print("FAIL: coverage target not met; no certification is claimed")
        return 1
    print("TARGET MET: coverage reached the configured target")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
