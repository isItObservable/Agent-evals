# eval-to-otel-logs — the eval-score bridge

agentevals (offline/CI) computes evaluation scores, but it does not forward them
to any observability backend. The crews' runtime traces already fan out to the
vendor at the collector, so Grail knows *how the crew ran* — but not *how well it
ran*. This tool closes that gap, **vendor-neutrally**.

`emit_evals.py` reads an eval-results document and re-emits each evaluator score
as an **OpenTelemetry log event** that follows the OTel GenAI events semantic
convention:

```
event.name == "gen_ai.evaluation.result"
```

It ships the events over **OTLP/HTTP logs** to the gateway collector
(`${OTEL_EXPORTER_OTLP_ENDPOINT}/v1/logs`). The collector already has a logs
pipeline (`manifests/02-collector/otel-collector-fanout.yaml`: OTLP :4318 →
`otlphttp/vendor`), so eval log events land in Grail next to the crews' runtime
spans — **no DT-specific bizevents API and no `bizevents.ingest` token**.

> Earlier revisions of this bridge POSTed Dynatrace *business events* to
> `/api/v2/bizevents/ingest`. That was vendor-specific. Emitting OTel log events
> keeps the bridge portable: any OTLP logs backend can consume them.

## Field mapping

| eval result        | log-event attribute                |
|--------------------|------------------------------------|
| (log event name)   | `event.name = "gen_ai.evaluation.result"` |
| crew runtime svc   | `service.name` *(resource attr; joins evals ↔ spans)* |
| evaluator name     | `gen_ai.evaluation.name`           |
| evaluator category | `gen_ai.evaluation.type` (ready_made/custom/drift) |
| score (0..1)       | `gen_ai.evaluation.score.value`    |
| pass/fail          | `gen_ai.evaluation.score.label`    |
| method             | `gen_ai.evaluation.method`         |
| logical crew       | `gen_ai.crew`                      |
| agent/role         | `gen_ai.agent.name`                |
| run id             | `gen_ai.evaluation.run_id`         |
| judge provider/model | `gen_ai.provider.name` / `gen_ai.request.model` (LLM-judge only) |

The DT-only keys are gone: `dt.service.name` → `service.name` (a standard
resource attribute), `dt.eval.run_id` → `gen_ai.evaluation.run_id`, and
`event.type` → `event.name`.

## Input shape

A results document is one run object or `{ "runs": [ ... ] }`. This is the shape
produced by `agentevals run ... --output json` (CrewAI only — see the scope note
below):

```json
{
  "run_id": "crewai-bmad-run-07",
  "service_name": "bmad-crew",
  "crew": "crewai-bmad",
  "eval_set": "bmad-status-page",
  "judge": { "provider": "ollama", "model": "qwen3.6" },
  "results": [
    { "evaluator": "tool_trajectory", "type": "ready_made", "method": "exact_match",
      "agent": "developer", "score": 0.55, "threshold": 0.7 },
    { "evaluator": "correctness", "type": "custom", "method": "llm_as_judge",
      "score": 0.6, "threshold": 0.7 }
  ]
}
```

**Scope:** this is the *offline* emitter, fed from agentevals JSON (the CrewAI
BMAD crew produces it). **Goose has no offline eval format (online-only)**, so
its eval scores reach Grail via the online Phoenix path — see ISI-8169 /
`docs/TUTORIAL.md` §6, not this tool.

## Deploy in-cluster (the workloads — start here)

In a cluster you don't run these by hand; you deploy them as k8s workloads that
either **receive** agentevals output or **pull** Phoenix over the API, and emit
to the gateway collector. Scripts mount from a ConfigMap built from this repo
(no image to build — same pattern as the Phoenix evaluators):

```bash
kubectl -n agent-evals create configmap eval-bridge-scripts \
  --from-file=tools/eval-to-otel-logs/emit_evals.py \
  --from-file=tools/eval-to-otel-logs/phoenix_pull.py \
  --from-file=tools/eval-to-otel-logs/agentevals_to_results.py \
  --from-file=tools/eval-to-otel-logs/apply_dashboard.py \
  --from-file=tools/eval-to-otel-logs/requirements.txt
```

| Workload | Manifest | What it does |
|----------|----------|--------------|
| **Phoenix-pull CronJob** (online) | `manifests/03-agentevals/eval-bridge-phoenix-cronjob.yaml` | every 15 min: pull Phoenix annotations over REST → emit log events. Goose's only route; also CrewAI online. |
| **CI gate Job** (offline) | `manifests/03-agentevals/ci-eval-job.yaml` | score a recorded trace → reshape → emit (pass **or** fail) → still exit non-zero on regression to block the pipeline. |
| **Debug/file sink** (optional) | `manifests/03-agentevals/eval-logs-debug-sink.yaml` | an OTLP collector with `debug`+`file` exporters so you can *see* the eval log events land in-cluster with no vendor backend. |
| **Dashboard-apply Job** | `manifests/03-agentevals/dashboard-apply-job.yaml` | apply the Agent-Evaluation dashboard to the DT tenant (Documents API; needs a `dt-documents` Secret — the one tenant-direct step). |

All four emit through the gateway collector (`OTEL_EXPORTER_OTLP_ENDPOINT`), so
no Dynatrace token is needed on the eval-data path — only the dashboard-apply
Job needs a tenant Secret.

## Local dev / CLI

The scripts below also run standalone (laptop, `--dry-run`, ad-hoc). This is for
local development; in-cluster use the workloads above.

### Install

```bash
pip install -r requirements.txt   # opentelemetry-sdk + OTLP/HTTP log exporter
```

### Usage

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT="http://otel-gateway-collector.observability.svc.cluster.local:4318"
# optional: OTEL_EXPORTER_OTLP_LOGS_ENDPOINT   full URL incl. /v1/logs, overrides the above
# optional: OTEL_EXPORTER_OTLP_HEADERS         e.g. "api-token=..."  (in-cluster collector needs none)

python3 emit_evals.py results.json             # emit
python3 emit_evals.py results.json --dry-run   # print, don't send
```

Wire it into CI so every eval run shows up in Grail:

```bash
agentevals run trace.json --eval-set eval-sets/bmad-status-page.eval-set.json --output json \
  | ... reshape to the results doc ... \
  | python3 emit_evals.py /dev/stdin
```

This offline path is **CrewAI only** — agentevals needs a recorded trace /
golden eval-set, and Goose has no offline format. Goose reaches the same schema
through the online path below.

## Online path — Phoenix annotations over REST (`phoenix_pull.py`)

`emit_evals.py` is the offline half (agentevals JSON → log events). The online
half reads eval verdicts that the Phoenix CronJob
([`../../evaluators/phoenix/run_evals.py`](../../evaluators/phoenix/run_evals.py))
wrote back as **span annotations**, pulls them over the **Phoenix REST API**
(not `px.Client`), and re-emits each through the *same* emitter
(`emit_evals.emit_otlp`) as the *same* `gen_ai.evaluation.result` log event:

```bash
export PHOENIX_ENDPOINT="http://phoenix.agent-evals.svc.cluster.local:6006"
export OTEL_EXPORTER_OTLP_ENDPOINT="http://otel-gateway-collector.observability.svc.cluster.local:4318"
python3 phoenix_pull.py                       # all crews
python3 phoenix_pull.py --service-glob 'goose-*'   # Goose only (its ONLY route onto this schema)
python3 phoenix_pull.py --dry-run             # print, don't send
```

REST contract (verified live on Phoenix 20.19 / API v1):

- `GET /v1/projects` → resolve the project name (`default`).
- `GET /v1/projects/{project}/spans` → spans, each with the hex `context.span_id`.
- `GET /v1/projects/{project}/span_annotations?span_ids=<hex,…>` → the verdicts
  (`name`, `annotator_kind`, `result.{label,score,explanation}`, `span_id`).

`span_ids` is the **OpenTelemetry hex span id** (`context.span_id`), *not* the
Phoenix base64 node id (that 404s). No `span_ids` → 422; non-matching ids → 404;
a real span with no annotations → 200 `{"data":[]}`. The re-emitted event keeps
`gen_ai.span.id` + `gen_ai.trace.id` so it joins to the exact runtime span. Run
it as a sidecar/CronJob next to `run_evals.py`, or ad hoc after a demo run. Full
walkthrough: [`../../docs/TUTORIAL.md`](../../docs/TUTORIAL.md) §6b.

## Demo fixture

`make_demo_results.py` generates a representative multi-run CrewAI dataset (four
evaluators, per-role trajectory, and a late-window CrewAI regression) spread over
24h, so the dashboard's over-time and regression tiles have something to show on
a fresh cluster:

```bash
python3 make_demo_results.py > demo-results.json
python3 emit_evals.py demo-results.json
```

In production the same document is produced by real `agentevals` output — the
fixture only stands in when you don't yet have live eval runs.

## Optional: also feed Dynatrace's built-in AI-Evaluations app

The custom dashboard in [`../../dashboards`](../../dashboards/) reads these log
events directly (`fetch logs | filter event.name == "gen_ai.evaluation.result"`).

Dynatrace's **built-in** *AI Evaluations and LLM-as-judge* app, however, reads
Grail **bizevents**, not log events. If you want that app lit up too — a
vendor-specific add-on, **not** the core path — add a Dynatrace **OpenPipeline**
rule on the `logs` pipeline that matches `event.name == "gen_ai.evaluation.result"`
and emits a business event with `event.type == "gen_ai.evaluation.result"`,
copying the `gen_ai.evaluation.*` / `gen_ai.crew` / `service.name` fields across.
The OTel log event stays the source of truth; the bizevent is a derived
projection for the one vendor app that still requires it.
