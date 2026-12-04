import json
import subprocess

import pytest

from scripts.verify_coverage_ratchet import main


def run_gate(tmp_path, report, minimum="68", target="85"):
    path = tmp_path / "coverage.json"
    path.write_text(report, encoding="utf-8")
    return main([str(path), "--minimum", minimum, "--target", target])


def report(percent=75):
    counts = dict(covered_lines=2, num_statements=2, covered_branches=1, num_branches=2)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    paths = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", sha, "--",
                                     "services", "monitoring"], text=True).splitlines()
    files = {p: {"summary": dict.fromkeys(counts, 0), "executed_lines": [], "contexts": {}}
             for p in paths if p.endswith(".py")}
    files["monitoring/control.py"] = {"summary": counts, "executed_lines": [1, 2],
                                      "contexts": {"1": [sha], "2": [sha]}}
    return json.dumps({"meta": {"branch_coverage": True, "show_contexts": True},
                       "files": files, "totals": dict(counts, percent_covered=percent)})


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


@pytest.mark.parametrize("defect", ["unrelated", "missing", "foreign_commit", "missing_context", "no_branches"])
def test_requires_measured_sources_and_checkout_identity(tmp_path, defect):
    data = json.loads(report())
    files = data["files"]
    if defect == "unrelated":
        files["irrelevant.py"] = files.pop("monitoring/control.py")
    elif defect == "missing":
        del files["monitoring/__init__.py"]
    elif defect == "foreign_commit":
        files["monitoring/control.py"]["contexts"]["1"] = ["a"*40]
    elif defect == "missing_context":
        del files["monitoring/control.py"]["contexts"]["2"]
    else:
        data["meta"]["branch_coverage"] = False
    assert run_gate(tmp_path, json.dumps(data)) == 1

def test_multiline_context_binds_to_reported_statement(tmp_path):
    data = json.loads(report())
    file = data["files"]["monitoring/api/configuration.py"]
    control = data["files"]["monitoring/control.py"]
    file.update(summary=control["summary"], executed_lines=[1, 28],
                contexts={"1": control["contexts"]["1"], "29": control["contexts"]["2"],
                          "40": control["contexts"]["1"]})
    control.update(summary=dict.fromkeys(control["summary"], 0), executed_lines=[], contexts={})
    assert run_gate(tmp_path, json.dumps(data)) == 0
