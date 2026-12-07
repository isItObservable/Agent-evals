#!/usr/bin/env python3
"""
agentevals_to_results.py — reshape `agentevals run ... --output json` into the
results-document shape that emit_evals.py consumes.

WHY
---
`agentevals run` scores a recorded trace and (with --output json) prints metric
scores, but its native JSON is a *metrics* shape, not the per-evaluator results
document emit_evals.py expects. The run-level identity (which crew / service /
eval-set produced it) is known by the *caller* (the CI gate Job), not by
agentevals' output. This adapter joins the two: it harvests the metric scores
from agentevals' JSON and wraps them with the run identity passed on the CLI /
via env, emitting a `{run_id, service_name, crew, eval_set, results:[...]}`
document on stdout.

    agentevals run trace.json --eval-set set.json -m tool_trajectory_avg_score \
        -m response_match_score --output json > out.json
    python3 agentevals_to_results.py out.json \
        --service-name bmad-crew --crew crewai-bmad --eval-set bmad-status-page \
        --run-id "crewai-bmad-$(date +%s)" > results.json
    python3 emit_evals.py results.json

SCHEMA NOTE (validate against your agentevals version)
------------------------------------------------------
agentevals' exact `--output json` layout has varied across releases. Rather than
bind to one shape, this adapter walks the JSON and picks up any known metric key
(or any `*_score` / `*_avg_score` key) whose value is a number in [0, 1]. If a
future agentevals changes its key names, extend METRIC_MAP below. Pinned/tested
against agentevals 0.9.12 metric names `tool_trajectory_avg_score` and
`response_match_score`.
"""
import argparse
import json
import os
import sys

# agentevals metric key -> (evaluator, type, method, default threshold)
METRIC_MAP = {
    "tool_trajectory_avg_score": ("tool_trajectory", "ready_made", "exact_match", 0.7),
    "response_match_score":      ("response_match",  "ready_made", "string_match", 0.6),
}


def _is_unit_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0


def harvest_scores(obj, found=None):
    """Recursively collect {metric_key: score} for known or *_score metrics."""
    if found is None:
        found = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and (k in METRIC_MAP or k.endswith("_score")) and _is_unit_number(v):
                found.setdefault(k, float(v))
            else:
                harvest_scores(v, found)
    elif isinstance(obj, list):
        for item in obj:
            harvest_scores(item, found)
    return found


def main():
    ap = argparse.ArgumentParser(description="Reshape agentevals --output json into emit_evals input")
    ap.add_argument("agentevals_json", help="path to `agentevals run ... --output json` output ('-' for stdin)")
    ap.add_argument("--service-name", default=os.getenv("CREW_SERVICE_NAME", "bmad-crew"),
                    help="runtime service.name of the scored crew (joins evals to spans)")
    ap.add_argument("--crew", default=os.getenv("CREW_NAME", "crewai-bmad"),
                    help="logical crew label")
    ap.add_argument("--eval-set", default=os.getenv("EVAL_SET", "bmad-status-page"))
    ap.add_argument("--run-id", default=os.getenv("RUN_ID"),
                    help="eval run id (default: <crew>-run-<pid> if unset)")
    args = ap.parse_args()

    raw = sys.stdin.read() if args.agentevals_json == "-" else open(args.agentevals_json).read()
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"agentevals output is not valid JSON: {e}", file=sys.stderr)
        return 2

    # Passthrough: already an emit_evals results document.
    if isinstance(doc, dict) and (doc.get("results") or doc.get("runs")):
        sys.stdout.write(json.dumps(doc, indent=2))
        print()
        return 0

    scores = harvest_scores(doc)
    if not scores:
        print("no metric scores found in agentevals output — check the --output json shape "
              "and extend METRIC_MAP if the key names differ", file=sys.stderr)
        return 1

    run_id = args.run_id or f"{args.crew}-run-{os.getpid()}"
    results = []
    for metric, score in scores.items():
        evaluator, etype, method, threshold = METRIC_MAP.get(
            metric, (metric.replace("_score", "").replace("_avg", ""), "ready_made", "code_based", 0.5))
        results.append({
            "evaluator": evaluator, "type": etype, "method": method,
            "case_id": args.eval_set, "score": round(score, 4), "threshold": threshold,
        })

    out = {
        "run_id": run_id,
        "service_name": args.service_name,
        "crew": args.crew,
        "eval_set": args.eval_set,
        "results": results,
    }
    sys.stdout.write(json.dumps(out, indent=2))
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
