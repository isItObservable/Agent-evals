#!/usr/bin/env python3
"""
make_demo_results.py — generate a representative eval-results document for the
episode demo, spread across the last 24h so the dashboard's over-time and
regression tiles have something to show.

This is a TEACHING fixture. In production the same document shape is produced by
`agentevals run ... --output json` (structural evaluators: tool_trajectory,
response_match) and the LLM-judge criteria layered on top. Pipe this into
emit_evals.py to publish the scores as gen_ai.evaluation.result OTel log events.

    python3 make_demo_results.py > demo-results.json
    OTEL_EXPORTER_OTLP_ENDPOINT=... python3 emit_evals.py demo-results.json

Scope note: this offline emitter feeds from **agentevals** JSON, which the
CrewAI BMAD crew produces. Goose has no offline eval format (online-only), so
its eval scores reach Grail via the online Phoenix path (ISI-8169 / TUTORIAL
§6), not through this fixture. The dashboard's per-crew tiles fill with Goose
once that online path is wired.
"""
import json
import random
import sys
from datetime import datetime, timedelta, timezone

random.seed(5566)  # deterministic fixture

ROLES = ["analyst", "pm", "architect", "developer", "qa"]

CREWS = [
    {"service_name": "bmad-crew", "crew": "crewai-bmad"},
]

THRESH = {"tool_trajectory": 0.7, "response_match": 0.6, "correctness": 0.7, "hallucination": 0.8}
JUDGE = {"provider": "ollama", "model": "qwen3.6"}

N_POINTS = 8  # one eval run per crew every 3h over 24h


def jitter(base, spread=0.05):
    return max(0.0, min(1.0, base + random.uniform(-spread, spread)))


def build():
    now = datetime.now(timezone.utc)
    runs = []
    for i in range(N_POINTS):
        # oldest first; point 0 == 24h ago, last == ~now
        ts = (now - timedelta(hours=(N_POINTS - 1 - i) * 3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        regressing = i >= N_POINTS - 2  # last two runs: CrewAI correctness regresses
        for c in CREWS:
            crew = c["crew"]
            run_id = f"{crew}-run-{i:02d}"
            results = []

            # tool_trajectory — structural, scored per role
            for role in ROLES:
                base = 0.82
                # CrewAI 'developer' flubs the github-MCP trajectory late in the window
                if role == "developer" and regressing:
                    base = 0.55
                results.append({
                    "evaluator": "tool_trajectory", "type": "ready_made",
                    "method": "exact_match", "agent": role,
                    "case_id": "status-page-happy-path",
                    "score": round(jitter(base), 3), "threshold": THRESH["tool_trajectory"],
                })

            # response_match — structural, crew-level
            results.append({
                "evaluator": "response_match", "type": "ready_made",
                "method": "string_match", "case_id": "status-page-happy-path",
                "score": round(jitter(0.72), 3), "threshold": THRESH["response_match"],
            })

            # correctness — LLM-as-judge, crew-level (CrewAI regresses at the end)
            base = 0.6 if regressing else 0.8
            results.append({
                "evaluator": "correctness", "type": "custom", "method": "llm_as_judge",
                "case_id": "status-page-happy-path",
                "score": round(jitter(base), 3), "threshold": THRESH["correctness"],
            })

            # hallucination (reported as groundedness: higher is better) — LLM-judge
            results.append({
                "evaluator": "hallucination", "type": "custom", "method": "llm_as_judge",
                "case_id": "status-page-happy-path",
                "score": round(jitter(0.86, 0.04), 3), "threshold": THRESH["hallucination"],
            })

            runs.append({
                "run_id": run_id, "service_name": c["service_name"], "crew": crew,
                "eval_set": "bmad-status-page", "judge": JUDGE, "timestamp": ts,
                "results": results,
            })
    return {"runs": runs}


if __name__ == "__main__":
    json.dump(build(), sys.stdout, indent=2)
    print()
