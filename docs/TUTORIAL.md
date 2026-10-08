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
  exporters: [otlphttp/vendor, otlp/phoenix, otlp/agentevals, debug]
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

Kick off a CrewAI run:

```bash
curl -s -X POST http://<bmad-crew-svc>/kickoff/async \
  -H 'Content-Type: application/json' \
  -d '{"project":"Observability Status Page","brief":"A minimal web status page that shows up/down state of three services and an incident banner. Keep scope tiny.","hierarchical":false}'
```

Within seconds you will see real agent spans in Phoenix — `invoke_agent ...`,
`call_llm_and_parse`, `route_by_answer_type`, and SCM tool spans
(`scm.fetch.issues`, `scm.sync`, …) — grouped by `gen_ai.agent.name`.

---

## 5. Evaluate

### 5a. Offline / CI gate — agentevals

Export a representative crew trace (OTLP/Jaeger JSON) and author a **golden eval
set** declaring the expected tool trajectory + expected answer. Example:
[`eval-sets/bmad-status-page.eval-set.json`](../eval-sets/bmad-status-page.eval-set.json).

Run it as a one-shot Job:

```bash
kubectl -n agent-evals create configmap bmad-eval-fixtures \
  --from-file=eval-sets/bmad-status-page.eval-set.json \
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

### 5b. Online — Phoenix

Phoenix auto-ingests the live crew traces (via the collector fan-out). In the
Phoenix UI (`:6006`) configure **server-side evaluators** — tool-call accuracy,
hallucination, goal completion — to auto-score incoming spans. Results attach to
spans as annotations (label + score + explanation).

> **Redaction caveat (important):** if your collector strips message bodies
> (`input` / `user_message`) for privacy, Phoenix / agentevals content-based
> judges will warn *"GenAI spans but missing message content."* Either:
> (a) add a parallel **un-redacted** pipeline branch that exports only to the
> eval backends (never to Grail), or (b) use structural metrics (tool-trajectory)
> that do not need message bodies. The collector manifest shows both.

---

## 6. Observe the eval

The payoff: treat eval results as **first-class telemetry** so they sit next to
latency, token cost, and errors in Grail.

Neither Phoenix annotations nor agentevals JSON auto-push to Dynatrace. Two
routes to land them:

1. **Read-then-re-emit.** Query Phoenix eval annotations (client/REST) or parse
   agentevals JSON, and re-emit as OTel **metrics** (e.g. `eval.tool_call_accuracy`,
   `eval.hallucination.score`, `eval.goal_completion`) keyed by
   `gen_ai.agent.name` / session, exported through the same collector → Grail.
2. **Evaluate on your own OTel path.** Run `arize-phoenix-evals` / Ragas /
   DeepEval in a small eval service that writes scores **directly** as OTel
   metrics/attributes, fanned out to both Phoenix and Dynatrace.

Build the dashboard (WS3) on these signals: eval score over time per agent/role,
tool-call accuracy trend, hallucination rate, goal-completion %, eval
cost/latency, pass/fail gate history — **correlated on the same traces as system
health**. One pane: *right thing × healthy system*.
