# Tutorial — observing agent evaluation end to end

This walk-through takes you from an empty cluster to a running pipeline that
scores two BMAD agent crews and lands both **decision-quality evals** and
**system-health telemetry** in one place.

Sections:

1. [Prereqs](#1-prereqs)
2. [Deploy the evaluation products](#2-deploy-the-evaluation-products)
3. [Fan out the collector](#3-fan-out-the-collector)
4. [Deploy and run the two crews](#4-deploy-and-run-the-two-crews)
5. [Evaluate — online (Phoenix) and offline (agentevals)](#5-evaluate)
6. [Observe the eval itself in Grail / Dynatrace](#6-observe-the-eval)

---

## 1. Prereqs

See [`01-cluster-prereqs.md`](01-cluster-prereqs.md): a cluster with the
Dynatrace Operator, the OpenTelemetry Operator (+ cert-manager), an OTLP ingest
token, and a default `ReadWriteOnce` storage class.

---

## 2. Deploy the evaluation products

```bash
kubectl apply -f manifests/00-namespace/namespace.yaml
kubectl apply -f manifests/01-phoenix/phoenix.yaml
kubectl apply -f manifests/03-agentevals/agentevals.yaml
kubectl -n agent-evals rollout status deploy/phoenix
kubectl -n agent-evals rollout status deploy/agentevals
```

**Phoenix** exposes the UI + OTLP/HTTP on `:6006` (trace collector at
`/v1/traces`) and OTLP/gRPC on `:4317`. Verify:

```bash
kubectl -n agent-evals exec deploy/phoenix -- \
  python -c "import urllib.request;print(urllib.request.urlopen('http://localhost:6006/healthz').status)"
# -> 200
```

**agentevals** runs `agentevals serve`: UI/REST on `:8001`, a live OTLP receiver
on `:4318`/`:4317`, and an MCP server on `:8080`.

> **Image note:** the agentevals image declares a non-numeric user (`app`). Do
> **not** set `runAsNonRoot: true` at pod level — the kubelet cannot verify a
> non-numeric user and the pod fails with `CreateContainerConfigError`. Let the
> image's own `USER` apply (as the manifest does).

---

## 3. Fan out the collector

Edit `manifests/02-collector/otel-collector-fanout.yaml`: set your Dynatrace
tenant URL and create the `dynatrace-otlp` secret (see prereqs). The traces
pipeline exports to **three** backends:

```yaml
traces:
  # Full-fidelity spans (no redaction) to all three backends so the content
  # judges can read input / output / user_message.
  exporters: [otlphttp/vendor, debug, otlp/phoenix, otlp/agentevals]
```

```bash
kubectl apply -f manifests/02-collector/otel-collector-fanout.yaml
kubectl -n observability rollout status deploy/otel-gateway-collector
```

Smoke-test the whole path with a synthetic OpenInference span:

```bash
cat > /tmp/smoke.json <<'JSON'
{"resourceSpans":[{"resource":{"attributes":[
  {"key":"service.name","value":{"stringValue":"agent-evals-smoketest"}},
  {"key":"agentevals.session_name","value":{"stringValue":"smoke"}}]},
 "scopeSpans":[{"spans":[{
  "traceId":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","spanId":"bbbbbbbbbbbbbbbb",
  "name":"agent.reply","kind":1,"startTimeUnixNano":"1","endTimeUnixNano":"2",
  "attributes":[{"key":"openinference.span.kind","value":{"stringValue":"AGENT"}}]}]}]}]}
JSON
curl -s -X POST -H 'Content-Type: application/json' \
  http://<collector>:4318/v1/traces --data @/tmp/smoke.json
```

The span should appear in Phoenix (`default` project) **and** agentevals
(auto-created session) **and** Dynatrace within a few seconds.

---

## 4. Deploy and run the two crews

Both crews live in their own repos and export OTLP to the collector Service. See
[`manifests/04-crews/README.md`](../manifests/04-crews/README.md) for the exact
env and commands.

- **Goose BMAD crew** — https://github.com/isItObservable/Goose
- **CrewAI BMAD crew** — https://github.com/isItObservable/CrewAI
  (`ghcr.io/isitobservable/bmad-crew:1.0.0`)

Kick off a CrewAI run — the crew's `bmad-crew` Service listens on **port 80**
(forwarding to the container's `:8000`), so target `:80` (or just the Service
name, which defaults to 80):

```bash
curl -s -X POST http://<bmad-crew-svc>:80/kickoff/async \
  -H 'Content-Type: application/json' \
  -d '{"project":"Observability Status Page","brief":"A minimal web status page that shows up/down state of three services and an incident banner. Keep scope tiny.","hierarchical":false}'
```

Within seconds you will see real agent spans in Phoenix — `invoke_agent ...`,
`call_llm_and_parse`, `route_by_answer_type`, and SCM tool spans
(`scm.fetch.issues`, `scm.sync`, …) — grouped by `gen_ai.agent.name`.

---

## 5. Evaluate

### 5a. Offline / CI gate — agentevals

You need two inputs: a **recorded crew trace** and a **golden eval set**.

- **Trace** — a representative crew run exported as OTLP/JSON. This repo ships a
  ready-made one at
  [`traces/bmad-status-page.trace.json`](../traces/bmad-status-page.trace.json)
  (the five BMAD roles + the GitHub tool call, with full content). To record
  your own from a live session, dump it from the collector `debug` exporter or
  export it from agentevals/Phoenix.
- **Eval set** — a golden set in **ADK `EvalSet` format** (what
  `agentevals run --eval-set` accepts: `eval_set_id` + `eval_cases[].conversation[]`
  with `user_content` / `final_response` / `intermediate_data.tool_uses`):
  [`eval-sets/bmad-status-page.eval-set.json`](../eval-sets/bmad-status-page.eval-set.json).
  A plain-English explainer of the intent (roles, thresholds, must/​must-not
  mention) lives alongside it in
  [`bmad-status-page.explainer.json`](../eval-sets/bmad-status-page.explainer.json).

Run it as a one-shot Job:

```bash
kubectl -n agent-evals create configmap bmad-eval-fixtures \
  --from-file=eval-sets/bmad-status-page.eval-set.json \
  --from-file=eval-sets/eval_config.yaml \
  --from-file=traces/bmad-status-page.trace.json
kubectl apply -f manifests/03-agentevals/ci-eval-job.yaml
kubectl -n agent-evals logs job/agentevals-ci-gate
```

…or in CI with the CLI — see
[`.github/workflows/agentevals-ci.yml`](../.github/workflows/agentevals-ci.yml).
The metrics `tool_trajectory_avg_score` and `response_match_score` gate the
build via the process exit code. **Because both crews expose the same five BMAD
roles, the same eval set scores both** — the point of standardizing on
OpenInference / `gen_ai.*`.

> **No API key needed for the CI gate.** `tool_trajectory_avg_score` (trajectory
> compare) and `response_match_score` (ROUGE) are **code-based** evaluators, so
> they run on a cluster with no LLM credentials. Only **LLM-as-judge** metrics
> (hallucination, goal-completion) need a model — do **not** rely on the CLI
> default `gemini-2.5-flash` (it needs a Google key). Point `--judge-model` at a
> keyless in-cluster model instead, e.g. the Ollama the crews already use:
> `--judge-model ollama/qwen3.6` with `OLLAMA_BASE_URL=http://<your-ollama-host>:11434`.

### 5b. Online — Phoenix

Phoenix auto-ingests the live crew traces (via the collector fan-out). In the
Phoenix UI (`:6006`) configure **server-side evaluators** — tool-call accuracy,
hallucination, goal completion — to auto-score incoming spans. Results attach to
spans as annotations (label + score + explanation).

> **Full-fidelity spans by default.** The collector traces pipeline ships
> complete spans — including `input` / `output` / `user_message` — to all three
> backends, so the content-based judges work directly and you can observe the
> span bodies themselves. (The `redaction` processors stay defined and run on
> the **logs** pipeline, where whole-object dumps can leak secrets; they are
> intentionally **off** the traces pipeline.)
>
> If you must scrub PII from traces before publishing externally, prefer
> **field-scoped** deletes over a blanket strip — note that removing `input` /
> `user_message` re-introduces the *"GenAI spans but missing message content"*
> warning in Phoenix / agentevals. When that's unavoidable, fall back to
> **structural metrics** (tool-trajectory) that don't need message bodies.

---

## 6. Observe the eval

The payoff: treat eval results as **first-class telemetry** so they sit next to
latency, token cost, and errors in Grail.

Neither Phoenix annotations nor agentevals JSON auto-push to Dynatrace. Emit the
eval result as first-class telemetry yourself:

1. **Canonical route — `gen_ai.evaluation.result` log events + bizevents (preferred).**
   Emit each eval verdict as an OTel **log event** named `gen_ai.evaluation.result`
   (OpenTelemetry GenAI semconv v1.38) carrying `gen_ai.evaluation.name`,
   `gen_ai.evaluation.score.value`, `gen_ai.evaluation.explanation`, keyed by
   `gen_ai.agent.name` / session. Mirror the same verdict to Dynatrace as a
   **bizevent** (`event.type == "gen_ai.evaluation.result"`) so it lights up the
   built-in **`dynatrace.genai.observability.evals`** app. This is the path the
   dashboard (WS3) and teleprompter (WS4) standardise on — a small
   `eval-to-bizevents` bridge reads Phoenix annotations / agentevals JSON and
   POSTs to the bizevents ingest API (backdated timestamps are honoured).
2. **Alternative — re-emit as OTel metrics.** Query Phoenix eval annotations
   (client/REST) or parse agentevals JSON and re-emit as OTel **metrics**
   (`eval.tool_call_accuracy`, `eval.hallucination.score`, `eval.goal_completion`)
   through the same collector → Grail. Simpler, but loses the per-eval
   explanation and the native GenAI-evals app view.
3. **Alternative — evaluate on your own OTel path.** Run `arize-phoenix-evals` /
   Ragas / DeepEval in a small eval service that writes scores **directly** as
   OTel log events / metrics, fanned out to both Phoenix and Dynatrace.

Build the dashboard (WS3) on these signals: eval score over time per agent/role,
tool-call accuracy trend, hallucination rate, goal-completion %, eval
cost/latency, pass/fail gate history — **correlated on the same traces as system
health**. One pane: *right thing × healthy system*.
