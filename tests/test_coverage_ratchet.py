import json

import pytest

from scripts.verify_coverage_ratchet import main


def run_gate(tmp_path, report, minimum="68", target="85"):
    path = tmp_path / "coverage.json"
    path.write_text(report, encoding="utf-8")
    return main([str(path), "--minimum", minimum, "--target", target])


def report(percent=75):
    counts = dict(covered_lines=2, num_statements=2, covered_branches=1, num_branches=2)
    return json.dumps({"files": {"services/example.py": {"summary": counts}},
                       "totals": dict(counts, percent_covered=percent)})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 101, True, 85])
def test_rejects_invalid_or_inconsistent_measurement(tmp_path, value):
    assert run_gate(tmp_path, report(value)) == 1


@pytest.mark.parametrize(("minimum", "target"), [("nan", "85"), ("68", "inf"), ("86", "85")])
def test_invalid_thresholds_fail(tmp_path, minimum, target):
    assert run_gate(tmp_path, report(), minimum, target) == 1


def test_rejects_duplicate_percentage(tmp_path):
    assert run_gate(tmp_path, report().replace('"percent_covered":', '"percent_covered": 99, "percent_covered":')) == 1


def test_valid_boundary(tmp_path):
    assert run_gate(tmp_path, report(), "75", "75") == 0
