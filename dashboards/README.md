# Agent Evaluation Observability dashboard

A Dynatrace dashboard that shows **how to observe agent evaluation results**
alongside agent runtime telemetry, for both BMAD crews in this episode
(Goose BMAD vs CrewAI BMAD).

- `agent-evals-observability.dashboard.json` — build output / source of truth.
- `agent-evals-observability.dashboard.yaml` — IaC form for `dtctl apply`
  (scrubbed: no `id`/`owner`/`modificationInfo`/`version`, so applying it
  **creates** a fresh dashboard in your tenant).
- `build_dashboard.py` — regenerates the JSON (tiles, layout, validated DQL).

## What it shows

**Eval outcomes** (read from `gen_ai.evaluation.result` bizevents):
- KPIs: overall pass rate, total evaluations, failed evaluations, avg quality score
- Pass rate by crew; avg score by evaluator
- Pass rate over time by evaluator (the regression view) and by crew
- Tool-trajectory score by role/agent (analyst, pm, architect, developer, qa)
- Evaluator × crew matrix; recent runs; worst failures

**Runtime correlation** (read from the crews' OpenInference/`gen_ai` spans):
- Agent latency p95 and agent-invocation throughput over time
- Input / output token totals

Two variables — **Crew** and **Evaluator** — filter every eval tile.

## The eval-data contract

The dashboard does **not** invent a metric schema. It reads Dynatrace's native
AI-evaluation semantic convention: business events with
`event.type == "gen_ai.evaluation.result"` carrying `gen_ai.evaluation.name`,
`gen_ai.evaluation.score.value`, `gen_ai.evaluation.score.label`,
`dt.service.name`, `dt.eval.run_id`, etc. Because it targets that contract, the
**same** eval records also light up Dynatrace's built-in *AI Evaluations and
LLM-as-judge* dashboard.

agentevals and Phoenix don't forward scores to Grail on their own, so
[`../tools/eval-to-bizevents`](../tools/eval-to-bizevents/) bridges the gap: it
re-emits eval scores as those bizevents.

## Deploy

```bash
# requires dtctl configured against your tenant
python3 build_dashboard.py          # regenerate JSON (optional)
dtctl apply -f agent-evals-observability.dashboard.yaml
```

## Notes / lessons baked in

- No time-range filters in tile queries — the dashboard timeframe picker owns the window.
- `lineChart` tiles set `chartSettings.fieldMapping` (`timestamp` + `leftAxisValues`)
  so the `makeTimeseries` numericArray renders.
- Multi-select variables carry non-empty defaults (all values) and tiles use
  `in(field, array($Var))` — no `arraySize(array($Var)) == 0` escape clause.
- Every tile's DQL was validated live against Grail before commit.
