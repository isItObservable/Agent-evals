#!/usr/bin/env python3
"""
emit_evals.py — the eval-score bridge for the agent-evals episode.

WHY THIS EXISTS
---------------
agentevals (offline/CI) and Arize Phoenix (online) each compute evaluation
scores, but neither forwards those scores to Dynatrace/Grail. The crews' runtime
traces fan out to Dynatrace at the collector, so Grail already has *how the crew
ran* (latency, tool calls, tokens, errors) — but not *how well it ran* (did it
follow the expected trajectory, was the answer correct, did it hallucinate).

This tool closes that gap. It reads an eval-results document (the shape emitted
by `agentevals run ... --output json`, or produced by a Phoenix export) and
re-emits each evaluator score as a Dynatrace **business event** that conforms to
Dynatrace's native AI-evaluation semantic convention:

    event.type == "gen_ai.evaluation.result"

Emitting to that contract is deliberate — the same records light up both the
built-in Dynatrace "AI Evaluations and LLM-as-judge" dashboard AND the custom
crew-comparison dashboard in this repo (dashboards/). "Semantic conventions are
contracts": respect the contract and you get the vendor view for free.

FIELD MAPPING (eval result -> gen_ai.evaluation.result bizevent)
    evaluator name        -> gen_ai.evaluation.name
    evaluator category    -> gen_ai.evaluation.type   (ready_made|custom|drift)
    score (0..1)          -> gen_ai.evaluation.score.value
    pass/fail label       -> gen_ai.evaluation.score.label  ("pass"|"fail")
    scoring format        -> gen_ai.evaluation.scoring_format ("score_0_to_1")
    method                -> gen_ai.evaluation.method
    crew runtime service  -> dt.service.name   (joins evals to runtime spans)
    logical crew          -> gen_ai.crew       (readable crew split in tiles)
    agent/role            -> gen_ai.agent.name (per-role breakdown)
    run id                -> dt.eval.run_id
    judge provider/model  -> gen_ai.provider.name / gen_ai.request.model

USAGE
    export DT_BIZEVENTS_URL="https://<env>.live.dynatrace.com/api/v2/bizevents/ingest"
    export DT_API_TOKEN="dt0c01...."   # needs the bizevents.ingest scope
    python emit_evals.py results.json              # emit
    python emit_evals.py results.json --dry-run    # print, do not send

The CI gate (.github/workflows/agentevals-ci.yml) can pipe `agentevals run`
output straight into this tool so every CI eval run shows up in Grail.
"""
import argparse
import json
import os
import sys
import urllib.request

EVENT_TYPE = "gen_ai.evaluation.result"
SCORING_FORMAT = "score_0_to_1"


def label_for(score, threshold):
    """pass when the score meets the eval-set threshold, else fail."""
    try:
        return "pass" if float(score) >= float(threshold) else "fail"
    except (TypeError, ValueError):
        return "fail"


def result_to_bizevent(run, r):
    """Map one evaluator result (within a run) to a gen_ai.evaluation.result."""
    judge = run.get("judge") or {}
    score = r.get("score")
    threshold = r.get("threshold", 0.5)
    ev = {
        "event.type": EVENT_TYPE,
        "event.provider": "agent-evals",
        "gen_ai.evaluation.name": r["evaluator"],
        "gen_ai.evaluation.type": r.get("type", "custom"),
        "gen_ai.evaluation.scoring_format": SCORING_FORMAT,
        "gen_ai.evaluation.score.value": round(float(score), 4),
        "gen_ai.evaluation.score.label": r.get("label") or label_for(score, threshold),
        "gen_ai.evaluation.threshold": threshold,
        "dt.service.name": run["service_name"],
        "gen_ai.crew": run.get("crew", run["service_name"]),
        "dt.eval.run_id": run["run_id"],
        "eval.set": run.get("eval_set"),
        "eval.case.id": r.get("case_id"),
    }
    if r.get("method"):
        ev["gen_ai.evaluation.method"] = r["method"]
    if r.get("agent"):
        ev["gen_ai.agent.name"] = r["agent"]
    # Only LLM-as-judge evaluators carry a judge identity; structural evaluators
    # (exact-match trajectory, string response-match) have no model behind them.
    if r.get("method") == "llm_as_judge":
        if judge.get("provider"):
            ev["gen_ai.provider.name"] = judge["provider"]
        if judge.get("model"):
            ev["gen_ai.request.model"] = judge["model"]
    if run.get("timestamp"):
        ev["timestamp"] = run["timestamp"]
    # drop null keys so Grail doesn't index empty attributes
    return {k: v for k, v in ev.items() if v is not None}


def iter_bizevents(doc):
    """A results doc is either one run object or a list of run objects."""
    runs = doc if isinstance(doc, list) else doc.get("runs", [doc])
    for run in runs:
        for r in run.get("results", []):
            yield result_to_bizevent(run, r)


def post(url, token, event):
    body = json.dumps(event).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Api-Token {token}" if token.startswith("dt0c01") else f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status


def main():
    ap = argparse.ArgumentParser(description="Emit eval scores to Dynatrace as gen_ai.evaluation.result bizevents")
    ap.add_argument("results", help="eval-results JSON (agentevals/phoenix export shape)")
    ap.add_argument("--dry-run", action="store_true", help="print events, do not send")
    args = ap.parse_args()

    with open(args.results) as f:
        doc = json.load(f)

    events = list(iter_bizevents(doc))
    if not events:
        print("no evaluator results found in input", file=sys.stderr)
        return 1

    if args.dry_run:
        for e in events:
            print(json.dumps(e))
        print(f"\n[dry-run] {len(events)} bizevents would be sent", file=sys.stderr)
        return 0

    url = os.environ.get("DT_BIZEVENTS_URL")
    token = os.environ.get("DT_API_TOKEN")
    if not url or not token:
        print("set DT_BIZEVENTS_URL and DT_API_TOKEN (bizevents.ingest scope)", file=sys.stderr)
        return 2

    sent = 0
    for e in events:
        code = post(url, token, e)
        if code not in (200, 202):
            print(f"ingest returned HTTP {code} for run {e.get('dt.eval.run_id')}", file=sys.stderr)
        else:
            sent += 1
    print(f"emitted {sent}/{len(events)} eval bizevents -> {url}")
    return 0 if sent == len(events) else 3


if __name__ == "__main__":
    sys.exit(main())
