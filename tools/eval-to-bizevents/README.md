# eval-to-bizevents — the eval-score bridge

agentevals (offline/CI) and Arize Phoenix (online) compute evaluation scores,
but neither forwards them to Dynatrace/Grail. The crews' runtime traces already
fan out to Dynatrace at the collector, so Grail knows *how the crew ran* — but
not *how well it ran*. This tool closes that gap.

`emit_evals.py` reads an eval-results document and re-emits each evaluator score
as a Dynatrace **business event** that conforms to Dynatrace's native
AI-evaluation semantic convention:

```
event.type == "gen_ai.evaluation.result"
```

Emitting to that contract is deliberate — the same records light up both the
built-in Dynatrace *AI Evaluations and LLM-as-judge* dashboard **and** the
custom crew-comparison dashboard in [`../../dashboards`](../../dashboards/).

## Field mapping

| eval result        | bizevent attribute                 |
|--------------------|------------------------------------|
| evaluator name     | `gen_ai.evaluation.name`           |
| evaluator category | `gen_ai.evaluation.type` (ready_made/custom/drift) |
| score (0..1)       | `gen_ai.evaluation.score.value`    |
| pass/fail          | `gen_ai.evaluation.score.label`    |
| method             | `gen_ai.evaluation.method`         |
| crew runtime svc   | `dt.service.name` (joins evals ↔ spans) |
| logical crew       | `gen_ai.crew`                      |
| agent/role         | `gen_ai.agent.name`                |
| run id             | `dt.eval.run_id`                   |
| judge provider/model | `gen_ai.provider.name` / `gen_ai.request.model` (LLM-judge only) |

## Input shape

A results document is one run object or `{ "runs": [ ... ] }`. This is the shape
produced by `agentevals run ... --output json` (structural evaluators) and by a
Phoenix LLM-judge export (content evaluators):

```json
{
  "run_id": "crewai-bmad-run-07",
  "service_name": "bmad-crew",
  "crew": "crewai-bmad",
  "eval_set": "bmad-status-page",
  "judge": { "provider": "openai", "model": "gpt-4o-mini" },
  "results": [
    { "evaluator": "tool_trajectory", "type": "ready_made", "method": "exact_match",
      "agent": "developer", "score": 0.55, "threshold": 0.7 },
    { "evaluator": "correctness", "type": "custom", "method": "llm_as_judge",
      "score": 0.6, "threshold": 0.7 }
  ]
}
```

## Usage

```bash
export DT_BIZEVENTS_URL="https://<env>.live.dynatrace.com/api/v2/bizevents/ingest"
export DT_API_TOKEN="dt0c01..."        # needs the bizevents.ingest scope

python3 emit_evals.py results.json             # emit
python3 emit_evals.py results.json --dry-run   # print, don't send
```

Wire it into CI so every eval run shows up in Grail:

```bash
agentevals run trace.json --eval-set eval-sets/bmad-status-page.eval-set.json --output json \
  | ... reshape to the results doc ... \
  | python3 emit_evals.py /dev/stdin
```

## Demo fixture

`make_demo_results.py` generates a representative multi-run dataset (both crews,
four evaluators, per-role trajectory, and a late-window CrewAI regression) spread
over 24h, so the dashboard's over-time and regression tiles have something to
show on a fresh cluster:

```bash
python3 make_demo_results.py > demo-results.json
python3 emit_evals.py demo-results.json
```

In production the same document is produced by real `agentevals`/Phoenix output
— the fixture only stands in when you don't yet have live eval runs.
