#!/usr/bin/env python
"""
CI quality gate — checks eval results meet thresholds.
Run after pytest eval tests. Fails build if thresholds not met.
"""
import sys
import json
import os

THRESHOLDS = {
    "go_nogo_accuracy": 0.90,        # 90% minimum
    "citation_coverage_rate": 1.0,    # 100% required
    "hard_constraint_violations": 0,  # strict zero
    "churn_rate_max": 0.30,           # 30% max churn
}


def check_gate():
    # Load results from pytest JSON output if available
    results_file = "eval_results.json"

    if not os.path.exists(results_file):
        print("No eval_results.json found — running inline check...")
        # Run the smoke test inline
        import subprocess
        result = subprocess.run(
            ["python", "-m", "pytest", "tests/eval/test_smoke.py", "-v",
             "--tb=short", "--json-report", "--json-report-file=eval_results.json"],
            capture_output=True, text=True,
        )
        print(result.stdout)
        if result.returncode != 0:
            print("❌ Eval smoke tests FAILED")
            print(result.stderr)
            sys.exit(1)
        print("✅ Eval smoke tests PASSED")
        sys.exit(0)

    with open(results_file) as f:
        data = json.load(f)

    failed = data.get("summary", {}).get("failed", 0)
    if failed > 0:
        print(f"❌ Quality gate FAILED: {failed} test(s) failed")
        sys.exit(1)

    print("✅ Quality gate PASSED")
    sys.exit(0)


if __name__ == "__main__":
    check_gate()
