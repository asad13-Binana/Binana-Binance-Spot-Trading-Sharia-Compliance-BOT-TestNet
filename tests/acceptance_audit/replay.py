"""Run the December 2026 archived offline checks against a materialized candidate."""
import argparse
from collections import Counter
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "runtime_owner/deployment"))
from oracle_preflight import verify_bundle

SUITES = {
    "run_trials": 46050,
    "run_adversarial": 109,
    "run_extended": 13671,
    "run_safety": 1051,
    "run_exit_and_isolation": 2047,
    "run_followup": 3069,
}
NATIVE = {
    "test_cache": 23, "test_engine_core": 6, "test_entry_submission_once": 5,
    "test_execution_venue": 2, "test_identity_integrity": 4,
    "test_market_notional_reference": 12, "test_pair_exclusions": 1,
    "test_partial_promotion_recovery": 1, "test_registry_schema": 3,
    "test_stake_policy": 3, "test_user_stream_health": 1,
}
# Ordered trial/family/scenario/input hashes from the original baseline.csv.
BASELINE_INPUTS = "6178d4bb0181b313262827367315f7e5b98edd42edf45c813aced70ca31e5bf4"


# The owner retains exchange-provided reference prices without a local age cutoff.
# Keep these original observations visible in the receipt and summary.
APPROVED_REVIEWS = {("reference_timestamp", "future"), ("reference_timestamp", "old")}


def observed_counts(name, receipt, result):
    if name == "run_trials":
        digest = hashlib.sha256()
        observations = Counter()
        with result.with_suffix(".csv").open(newline="") as stream:
            for row in csv.DictReader(stream):
                values = [row[key] for key in ("trial", "family", "scenario", "input_sha256")]
                digest.update(("|".join(values) + "\n").encode())
                observations[row["result"]] += 1
        if observations.keys() - {"PASS", "FAIL", "ERROR"}:
            raise ValueError("Unrecognized baseline trial outcome")
        if digest.hexdigest() != BASELINE_INPUTS:
            raise ValueError("Baseline trial identities changed")
        reported = receipt["totals"]
    else:
        rows = receipt["cases"] if "cases" in receipt else receipt["results"]
        observations = Counter(row["status"] for row in rows)
        for row in rows:
            if row["status"] == "REVIEW" and (
                name != "run_followup" or (row["family"], row["case"]) not in APPROVED_REVIEWS
            ):
                raise ValueError(f"Unapproved review: {row['family']}/{row['case']}")
        reported = receipt["counts"]
    if observations != Counter(reported) or sum(observations.values()) != SUITES[name]:
        raise ValueError("Receipt totals differ from the required campaign")
    if observations.keys() - {"PASS", "FAIL", "ERROR", "REVIEW"}:
        raise ValueError("Unrecognized case outcome")
    return observations


def main(bundle, output):
    manifest = verify_bundle(bundle)
    if manifest["execution_environment"] != "testnet" or manifest["trading_authorized"] is not False:
        raise ValueError("Only a stopped TestNet package can be audited")
    output.mkdir(parents=True, exist_ok=False)
    summary = {}
    exit_code = 0
    for name in [*SUITES, *NATIVE]:
        folder = output / name
        scratch = folder / "scratch"
        scratch.mkdir(parents=True)
        if name == "run_exit_and_isolation":
            stage = scratch / "staged/freqtrade"
            shutil.copytree(bundle / "owner/owner/freqtrade/binana", stage / "binana")
            shutil.copyfile(bundle / "owner/upstream/freqtrade/exceptions.py", stage / "exceptions.py")
        result = folder / "result.json"
        if name in NATIVE:
            args = [HERE / "run_native_subset.py", bundle, name, result]
        else:
            args = [HERE / (name + ".py"), bundle, result, manifest["bundle_id"]]
        env = {"PATH": os.defpath, "HOME": str(scratch), "TMPDIR": str(scratch), "LANG": "C.UTF-8"}
        with (folder / "run.log").open("w") as log:
            process = subprocess.run([sys.executable, "-I", "-B", *args], cwd=scratch, env=env,
                                     stdout=log, stderr=subprocess.STDOUT, check=False)
        evidence = {"process_exit": process.returncode}
        status = 2
        try:
            receipt = json.loads(result.read_text())
            if name in NATIVE:
                evidence["tests"] = receipt["testsRun"]
                if receipt["testsRun"] < NATIVE[name] or receipt["skipped"] or receipt["expectedFailures"]:
                    raise ValueError("Incomplete native module coverage")
                status = int(not receipt["successful"])
            else:
                counts = observed_counts(name, receipt, result)
                evidence["counts"] = dict(counts)
                if counts["REVIEW"]:
                    evidence["approved_review_cases"] = [
                        [row["family"], row["case"]] for row in receipt["cases"]
                        if row["status"] == "REVIEW"
                    ]
                status = 2 if counts["ERROR"] else int(bool(counts["FAIL"]))
        except (KeyError, OSError, ValueError) as exc:
            evidence["receipt_error"] = str(exc)
        if process.returncode not in (0, 1) or (process.returncode and status == 0):
            status = 2
        evidence["exit"] = status
        summary[name] = evidence
        exit_code = max(exit_code, status)
        print(name, evidence, flush=True)
    if verify_bundle(bundle) != manifest:
        raise ValueError("Bundle manifest changed during replay")
    (output / "summary.json").write_text(json.dumps({"bundle_id": manifest["bundle_id"],
                                         "suites": summary, "exit": exit_code}, indent=2) + "\n")
    return exit_code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    sys.exit(main(args.bundle.resolve(), args.output.resolve()))
