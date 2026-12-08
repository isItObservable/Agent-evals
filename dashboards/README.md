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

**Eval outcomes** (read from `gen_ai.evaluation.result` OTel log events):
- KPIs: overall pass rate, total evaluations, failed evaluations, avg quality score
- Pass rate by crew; avg score by evaluator
- Pass rate over time by evaluator (the regression view) and by crew
- Tool-call accuracy by role (`service.name`) — per-crew service breakdown
- Evaluator × crew matrix; recent runs; worst failures

**Runtime correlation** (read from the crews' OpenInference/`gen_ai` spans):
- Agent latency p95 and agent-invocation throughput over time
- Input / output token totals

Two variables — **Crew** and **Evaluator** — filter every eval tile.

## The eval-data contract

The dashboard does **not** invent a metric schema. It reads the vendor-neutral
**OTel GenAI events** semantic convention: log events with
`event.name == "gen_ai.evaluation.result"` carrying `gen_ai.evaluation.name`,
`gen_ai.evaluation.score.value`, `gen_ai.evaluation.score.label`,
`service.name` (resource attr — joins evals ↔ runtime spans),
`gen_ai.trace.id`, etc. Every eval tile queries `fetch logs | filter
event.name == "gen_ai.evaluation.result"`.

**Pass convention.** `gen_ai.evaluation.score.label` is **per-evaluator**
(`complete`/`factual`/`correct` on pass; `incomplete`/`hallucinated`/`incorrect`
on fail) — there is no literal `"pass"` label. Tiles therefore treat
`gen_ai.evaluation.score.value == 1` as a pass (the value is a clean binary:
1 = pass, 0 = fail across all evaluators). The emitted evaluator set is
`goal_completion`, `tool_call_accuracy`, `hallucination` — the **Crew** and
**Evaluator** variable defaults match those live values.

> Emission gaps (current): the bridge does **not** populate
> `gen_ai.evaluation.run_id` or `gen_ai.agent.name` on eval events. Until it
> does, the "recent runs" tile groups by `gen_ai.trace.id` (one trace ≈ one run)
> and the per-role tile breaks down by `service.name`. Add those attributes in
> `../tools/eval-to-otel-logs` to restore run-id / per-agent granularity.

agentevals and Phoenix don't forward scores to Grail on their own, so
[`../tools/eval-to-otel-logs`](../tools/eval-to-otel-logs/) bridges the gap: it
re-emits eval scores as those OTel log events over OTLP/HTTP.

> Dynatrace's **built-in** *AI Evaluations and LLM-as-judge* app reads Grail
> **bizevents**, not log events, so it is not lit up by this log-event path. If
> you want that app too, add an OPTIONAL OpenPipeline rule that reclassifies the
> `gen_ai.evaluation.result` log event into a bizevent — see
> [`../tools/eval-to-otel-logs/README.md`](../tools/eval-to-otel-logs/README.md).
> This custom dashboard needs no such rule.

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
