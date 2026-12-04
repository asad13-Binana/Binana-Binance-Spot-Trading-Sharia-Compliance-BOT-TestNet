from __future__ import annotations

"""Enforce a non-regressing coverage floor while keeping the 85% target explicit."""

import argparse
import json
import math
import subprocess
from pathlib import Path


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate coverage field {key}")
        result[key] = value
    return result


def counts(summary):
    keys = ("covered_lines", "num_statements", "covered_branches", "num_branches")
    if not isinstance(summary, dict):
        raise ValueError("missing coverage summary")
    values = [summary.get(key) for key in keys]
    if any(type(value) is not int or value < 0 for value in values):
        raise ValueError("invalid line or branch counts")
    if values[0] > values[1] or values[2] > values[3]:
        raise ValueError("covered count exceeds measured count")
    return values


def checkout_scope():
    repo = Path(__file__).resolve().parents[1]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    sources = subprocess.check_output(
        ["git", "ls-tree", "-rz", "--name-only", head, "--", "services", "monitoring"], cwd=repo,
    ).decode("utf-8").split("\0")
    return head, {path for path in sources if path.endswith(".py")}


def measured_percent(path: Path) -> float:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    totals = data.get("totals") if isinstance(data, dict) else None
    value = totals.get("percent_covered") if isinstance(totals, dict) else None
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError("invalid totals.percent_covered")
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("empty coverage scope")
    head, expected = checkout_scope()
    paths = {path.replace("\\", "/") for path in files}
    if paths != expected or len(paths) != len(files):
        raise ValueError(f"coverage scope differs from {head}: missing={sorted(expected - paths)}, "
                         f"unexpected={sorted(paths - expected)}")
    metadata = data.get("meta")
    if (not isinstance(metadata, dict) or metadata.get("branch_coverage") is not True
            or metadata.get("show_contexts") is not True):
        raise ValueError("branch and execution context evidence required")
    sums = [0, 0, 0, 0]
    for path, entry in files.items():
        summary = counts(entry.get("summary") if isinstance(entry, dict) else None)
        executed, contexts = entry.get("executed_lines"), entry.get("contexts")
        if (not isinstance(executed, list) or not isinstance(contexts, dict)
                or any(type(line) is not int or line < 1 for line in executed)
                or any(not key.isdecimal() or int(key) < 1 for key in contexts)
                or any(labels != [head] for labels in contexts.values())
                or (summary[0] and not executed)):
            raise ValueError(f"coverage execution context for {path} differs from {head}")
        observed = {int(key) for key in contexts}
        if not set(executed).issubset(observed):
            # coverage.py reports statement first lines but keys contexts by physical lines.
            from coverage.parser import PythonParser
            parser = PythonParser(filename=str(Path(__file__).resolve().parents[1] / path))
            parser.parse_source()
            if not set(executed).issubset(parser.translate_lines(observed)):
                raise ValueError(f"coverage statement context missing for {path}")
        sums = [a + b for a, b in zip(sums, summary)]
    if sums != counts(totals) or sums[1] + sums[3] == 0:
        raise ValueError("inconsistent or empty coverage totals")
    actual = 100 * (sums[0] + sums[2]) / (sums[1] + sums[3])
    if not math.isclose(actual, value, rel_tol=0, abs_tol=1e-10):
        raise ValueError("reported percentage disagrees with measured counts")
    return actual


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("coverage_json", type=Path)
    parser.add_argument("--minimum", type=float, required=True)
    parser.add_argument("--target", type=float, default=85.0)
    args = parser.parse_args(argv)
    try:
        if not 0 <= args.minimum <= args.target <= 100:
            raise ValueError("invalid minimum or target percentage")
        actual = measured_percent(args.coverage_json)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"FAIL: coverage evidence is invalid: {exc}")
        return 1
    print(f"coverage={actual:.2f}% non-regression-floor={args.minimum:.2f}% target={args.target:.2f}%")
    if actual < args.minimum:
        print("FAIL: coverage regressed below the recorded floor")
        return 1
    if actual < args.target:
        print(f"TARGET PENDING: coverage has not yet reached {args.target:g}%")
    else:
        print("TARGET MET: coverage reached the configured target")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
