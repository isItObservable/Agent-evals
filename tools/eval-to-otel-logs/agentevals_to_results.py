#!/usr/bin/env python3
"""
agentevals_to_results.py — reshape `agentevals run … --output json` into the
emit_evals.py bridge-input document ({"runs": [ ... ]}).

WHY THIS EXISTS
---------------
The offline gate runs `agentevals run <trace> --eval-set <set> --output json`,
which prints its result document to **stdout**. That native document is NOT the
shape emit_evals.py consumes — and, critically, it carries no `service.name`
(the resource attribute the bridge uses to join each eval score back to the
crew's runtime spans) and no logical `crew` label. This reshaper bridges the two
so the gate Job can emit its own scores in-cluster (ISI-8235) instead of the
agentevals JSON being printed to a pod log and dropped.

AGENTEVALS NATIVE OUTPUT (verified live, agentevals-cli 0.9.12)
    {
      "traces": [
        {
          "trace_id": "b4c1f0773e8a0441",
          "num_invocations": 17,
          "conversion_warnings": [],
          "metrics": [
            { "metric_name": "tool_trajectory_avg_score",
              "score": 0.4118, "eval_status": "FAILED",
              "per_invocation_scores": [1.0, 0.0, ...],
              "error": null, "details": {...} },
            { "metric_name": "response_match_score",
              "score": 0.6017, "eval_status": "PASSED",
              "per_invocation_scores": [...], "error": null }
          ],
          "performance_metrics": {...}
        }
      ],
      "errors": [],
      "performance_metrics": {...}
    }

`--output json` writes to STDOUT — there is no output-file argument (`--output`
only takes table|json|summary; a path after it is parsed as another TRACE_FILE).
So the gate captures stdout to a file and feeds it here.

MAPPING (native metric -> bridge result)
    metric_name            -> evaluator                (gen_ai.evaluation.name)
    (classified by name)   -> type   (ready_made|custom)
    (classified by name)   -> method (exact_match|rouge_1|llm_as_judge)
    score                  -> score  (0..1)
    eval_status            -> label  (PASSED->pass, FAILED->fail)  [authoritative]
    threshold (known/CLI)  -> threshold
    trace_id               -> run_id ("agentevals-<trace_id>")
    --service-name         -> service_name  (NOT in native output; supplied here)
    --crew                 -> crew
    --eval-set             -> eval_set

Metrics with eval_status == "NOT_EVALUATED" or a non-null `error` have no
meaningful score and are skipped (they are a fixture/alignment problem, not an
eval result). The logical gate still blocks via the agentevals exit code, which
the entrypoint preserves independently of this reshape.

USAGE
    agentevals run trace.json --eval-set set.json -m tool_trajectory_avg_score \
        -m response_match_score --output json > native.json
    python3 agentevals_to_results.py native.json \
        --service-name bmad-crew --crew crewai-bmad --eval-set bmad-status-page \
        > results.json
    python3 emit_evals.py results.json
    # '-' reads native JSON from stdin; omit the output path to write stdout.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

# Code-based (structural) builtins carry no judge model; everything else is an
# LLM-as-judge criterion. Keep the native metric_name as the evaluator name so
# the eval log event reads identically to the agentevals CLI line.
STRUCTURAL_METRICS = {"tool_trajectory_avg_score", "response_match_score"}
METHOD_BY_METRIC = {
    "tool_trajectory_avg_score": "exact_match",
    "response_match_score": "rouge_1",
}
# Thresholds the shipped eval_config.yaml gates on. Only cosmetic here (the
# pass/fail label comes straight from eval_status); override with --threshold.
DEFAULT_THRESHOLDS = {
    "tool_trajectory_avg_score": 0.7,
    "response_match_score": 0.3,
}
LABEL_BY_STATUS = {"PASSED": "pass", "FAILED": "fail"}
SKIP_STATUSES = {"NOT_EVALUATED"}


def classify(metric_name):
    """(type, method) for a metric_name."""
    if metric_name in STRUCTURAL_METRICS:
        return "ready_made", METHOD_BY_METRIC.get(metric_name, "code")
    return "custom", "llm_as_judge"


def metric_to_result(m, thresholds):
    """One native metric -> one bridge result dict, or None to skip."""
    name = m.get("metric_name")
    status = m.get("eval_status")
    if not name or m.get("error") is not None or status in SKIP_STATUSES:
        return None
    score = m.get("score")
    if score is None:
        return None
    etype, method = classify(name)
    out = {
        "evaluator": name,
        "type": etype,
        "method": method,
        "score": round(float(score), 4),
        "label": LABEL_BY_STATUS.get(status, "fail"),
    }
    if name in thresholds:
        out["threshold"] = thresholds[name]
    return out


def reshape(doc, service_name, crew, eval_set, judge, thresholds, run_prefix):
    """agentevals native document -> {"runs": [...]} bridge document."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    runs = []
    for tr in doc.get("traces", []):
        trace_id = tr.get("trace_id", "unknown")
        results = [r for r in (metric_to_result(m, thresholds)
                               for m in tr.get("metrics", [])) if r]
        if not results:
            continue
        run = {
            "run_id": f"{run_prefix}-{trace_id}",
            "service_name": service_name,
            "crew": crew,
            "eval_set": eval_set,
            "timestamp": ts,
            "results": results,
        }
        if judge:
            run["judge"] = judge
        runs.append(run)
    return {"runs": runs}


def parse_thresholds(pairs):
    out = dict(DEFAULT_THRESHOLDS)
    for p in pairs or []:
        if "=" not in p:
            raise SystemExit(f"--threshold expects name=value, got {p!r}")
        k, v = p.split("=", 1)
        out[k.strip()] = float(v)
    return out


def main():
    ap = argparse.ArgumentParser(
        description="Reshape agentevals `run --output json` into the emit_evals "
        "bridge-input document.")
    ap.add_argument("native", help="agentevals native JSON file, or '-' for stdin")
    ap.add_argument("-o", "--output", default="-",
                    help="output path for the bridge document (default: stdout)")
    ap.add_argument("--service-name", default=os.getenv("EVAL_SERVICE_NAME", "bmad-crew"),
                    help="service.name the eval scores join to (CrewAI-only offline path)")
    ap.add_argument("--crew", default=os.getenv("EVAL_CREW", "crewai-bmad"),
                    help="logical gen_ai.crew label")
    ap.add_argument("--eval-set", default=os.getenv("EVAL_SET_ID", "bmad-status-page"),
                    help="eval-set id recorded on each run")
    ap.add_argument("--judge-provider", default=os.getenv("EVAL_JUDGE_PROVIDER"),
                    help="judge provider for LLM-judge metrics (e.g. ollama)")
    ap.add_argument("--judge-model", default=os.getenv("EVAL_JUDGE_MODEL"),
                    help="judge model for LLM-judge metrics (e.g. qwen3.6)")
    ap.add_argument("--threshold", action="append", metavar="NAME=VALUE",
                    help="override a metric threshold (repeatable)")
    ap.add_argument("--run-prefix", default="agentevals",
                    help="prefix for the synthesized run_id")
    args = ap.parse_args()

    raw = sys.stdin.read() if args.native == "-" else open(args.native).read()
    raw = raw.strip()
    if not raw:
        print("[agentevals-reshape] empty agentevals output — nothing to reshape",
              file=sys.stderr)
        doc = {"traces": []}
    else:
        doc = json.loads(raw)

    judge = None
    if args.judge_provider or args.judge_model:
        judge = {k: v for k, v in (("provider", args.judge_provider),
                                   ("model", args.judge_model)) if v}

    out = reshape(doc, args.service_name, args.crew, args.eval_set, judge,
                  parse_thresholds(args.threshold), args.run_prefix)

    n = sum(len(r["results"]) for r in out["runs"])
    print(f"[agentevals-reshape] {len(out['runs'])} run(s), {n} evaluator "
          f"result(s) -> service.name={args.service_name} crew={args.crew}",
          file=sys.stderr)

    text = json.dumps(out, indent=2)
    if args.output == "-":
        print(text)
    else:
        with open(args.output, "w") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
