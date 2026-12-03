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
  exporters: [otlphttp/vendor, debug, otlp/phoenix, otlp/agentevals]
```

Exporter order is not significant (the collector fans a copy of each span to
every exporter), so a different ordering in your running pipeline is fine — what
matters is that all three eval backends (vendor/Dynatrace, Phoenix, agentevals)
are present.

```bash
kubectl apply -f manifests/02-collector/otel-collector-fanout.yaml
kubectl -n observability rollout status deploy/otel-gateway-collector
```

Smoke-test the whole path with a synthetic OpenInference span. The collector is a
ClusterIP Service, so its `*.svc.cluster.local` name only resolves **inside** the
cluster — send the span from a throwaway in-cluster pod (which has cluster DNS)
rather than `curl`-ing from your laptop:

```bash
kubectl run tmp-smoke --rm -i --restart=Never --image=busybox -- \
  wget -q -O- \
    --header='Content-Type: application/json' \
    --post-data='{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"agent-evals-smoketest"}},{"key":"agentevals.session_name","value":{"stringValue":"smoke"}}]},"scopeSpans":[{"spans":[{"traceId":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","spanId":"bbbbbbbbbbbbbbbb","name":"agent.reply","kind":1,"startTimeUnixNano":"1","endTimeUnixNano":"2","attributes":[{"key":"openinference.span.kind","value":{"stringValue":"AGENT"}}]}]}]}]}' \
    http://otel-gateway-collector.observability.svc.cluster.local:4318/v1/traces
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

Kick off a CrewAI run. The crew is a ClusterIP Service, so hit it from a throwaway
in-cluster pod (its `*.svc.cluster.local` name does not resolve from your laptop):

```bash
kubectl run tmp-kickoff --rm -i --restart=Never --image=busybox -- \
  wget -q -O- \
    --header='Content-Type: application/json' \
    --post-data='{"project":"Observability Status Page","brief":"A minimal web status page that shows up/down state of three services and an incident banner. Keep scope tiny.","hierarchical":false}' \
    http://bmad-crew.bmad-crew.svc.cluster.local/kickoff/async
```

Within seconds you will see real agent spans in Phoenix — `invoke_agent ...`,
`call_llm_and_parse`, `route_by_answer_type`, and SCM tool spans
(`scm.fetch.issues`, `scm.sync`, …) — grouped by `gen_ai.agent.name`.

---

## 5. Evaluate

### 5a. Offline / CI gate — agentevals

The gate scores a **recorded** crew trace against a **golden eval set** with no
agent re-run and no token burn, and fails the build (non-zero exit) if decision
quality regresses. Two fixtures ship in this repo:

- [`traces/bmad-status-page.trace.json`](../traces/bmad-status-page.trace.json) —
  a representative OTLP-JSON trace of a BMAD crew building the status page
  (`invoke_agent` + `chat`/tool spans from the `gen_ai.*` / OpenInference
  convention). This is the recorded run the gate scores.
- [`eval-sets/bmad-status-page.eval-set.json`](../eval-sets/bmad-status-page.eval-set.json) —
  the golden eval set in **ADK EvalSet format** (`eval_set_id` +
  `eval_cases[].conversation[]` with `user_content` / `final_response` /
  `intermediate_data.tool_uses`). `agentevals run --eval-set` requires this
  shape; a free-form schema is rejected by `POST /api/validate/eval-set`.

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

**Two code-based (keyless) metrics gate the build** — no LLM or cloud key is
needed, which matters because the demo stack ships with no model keys
(`GET /api/config` → `google/anthropic/openai: false`):

- `tool_trajectory_avg_score` — exact-match compare of the tool-call trajectory
  (use `--trajectory-match-type any_order` to tolerate re-ordering of
  non-dependent steps).
- `response_match_score` — ROUGE-1 overlap against the golden `final_response`.

Select them with `-m` flags (as the Job / CI workflow do) **or** with
[`eval-sets/eval_config.yaml`](../eval-sets/eval_config.yaml) via `--config` —
the two forms are equivalent. For LLM-judge metrics (`final_response_match_v2`,
`hallucinations_v1`, …) point `--judge-model` at the in-cluster keyless Ollama
the crews already use (e.g. `--judge-model ollama/qwen3.6` against
`http://<ollama-host>:11434`) rather than a cloud default like
`gemini-2.5-flash`, which would fail with no key. A ready-made config with those
two judge metrics (the offline mirror of the three Phoenix evaluations) ships as
[`eval-sets/eval_config.llm-judge.yaml`](../eval-sets/eval_config.llm-judge.yaml):

```bash
OLLAMA_API_BASE=http://<ollama-host>:11434 \
agentevals run traces/bmad-status-page.trace.json \
  --eval-set eval-sets/bmad-status-page.eval-set.json \
  --config   eval-sets/eval_config.llm-judge.yaml \
  --judge-model ollama/qwen3.6
```

> **Fixture gotcha — invocation count must match.** ADK scoring aligns the
> golden `conversation[]` turns 1-for-1 with the invocations the converter
> extracts from the trace. If the trace yields N invocations (one per
> `invoke_agent`) but the golden has 1, both metrics return `NOT_EVALUATED`
> (*"actual_invocations and expected_invocations must have the same length"*).
> The shipped trace converges to **one** invocation to match the one-turn
> golden. To score your own crew run, export it (see below) and either shape the
> golden to the same number of turns or evaluate per-invocation.

#### Multi-invocation batch — fractional `tool_trajectory_avg_score`

`tool_trajectory_avg_score` is **binary per invocation**: an invocation scores
`1.0` only if its tool-call trajectory matches the golden, else `0.0`. The
"avg" is the mean **across invocations** — so a *single*-invocation eval set can
only ever score `1.00` or `0.00`. A **fractional** score (e.g. a partially
regressed batch) needs a **multi-invocation** eval set. Two more fixtures ship
for exactly this:

- [`eval-sets/bmad-status-page-batch.eval-set.json`](../eval-sets/bmad-status-page-batch.eval-set.json)
  — one eval case whose `conversation[]` has **17 turns** (invocations), each
  expecting the same `create_repository → create_or_update_file` trajectory.
- [`traces/bmad-status-page-batch.trace.json`](../traces/bmad-status-page-batch.trace.json)
  — 17 `invoke_agent` invocations: **7 scaffold the repo** (full trajectory,
  score `1.0`) and **10 goal-drift** with no GitHub tool call (score `0.0`).

```bash
agentevals run traces/bmad-status-page-batch.trace.json \
  --eval-set eval-sets/bmad-status-page-batch.eval-set.json \
  -m tool_trajectory_avg_score -m response_match_score
# Trace: b4c1f0773e8a0441   Invocations: 17
# [FAIL] tool_trajectory_avg_score  0.4118  FAILED   (7×1.0 + 10×0.0)/17 = 7/17
# [PASS] response_match_score       0.6017  PASSED   (0.8632×7 + 0.4186×10)/17
# exit 1   — the gate blocks on the trajectory metric alone
```

The drifted runs still share boilerplate wording with the golden, so
`response_match_score` averages `0.6017` and *passes* the `0.3` gate — the build
is blocked by the **structural** trajectory metric, which catches the skipped
GitHub scaffolding that the text-similarity metric misses. Raise the
`response_match_score` threshold in `eval_config.yaml` if you want it to gate too.

> **Dedup gotcha — give each invocation a distinct user message.** The converter
> (`genai_converter._deduplicate_invocations`) *merges* invocations that share
> identical user text (sub-agents re-log the same conversation history), which
> would collapse a batch to one scored invocation. Each turn in the batch
> fixtures carries a unique `gen_ai.input.messages` user brief (and a matching
> `user_content` in the golden) so all 17 survive. Confirm the extracted count
> with `POST /api/convert` (multipart `trace_files=@trace.json`) before scoring.

**Export your own trace:** agentevals auto-ingests live crew spans on its OTLP
receiver (fanned from the collector). The agentevals UI is a ClusterIP Service, so
query it from a throwaway in-cluster pod (its `*.svc.cluster.local` name does not
resolve from your laptop). List sessions and pull one as OTLP-JSON:

```bash
# find a sessionId:
kubectl run tmp-sessions --rm -i --restart=Never --image=busybox -- \
  wget -q -O- http://agentevals.agent-evals.svc.cluster.local:8001/api/streaming/sessions

# pull that session's trace:
kubectl run tmp-trace --rm -i --restart=Never --image=busybox -- \
  wget -q -O- \
    --header='Content-Type: application/json' \
    --post-data='{"session_id":"<sessionId>"}' \
    http://agentevals.agent-evals.svc.cluster.local:8001/api/streaming/get-trace
```

For the converter to build invocations, the crew spans must carry
`gen_ai.input.messages` (a `user` message) and `gen_ai.output.messages`, plus
`gen_ai.tool.name` / `gen_ai.tool.args` / `gen_ai.tool.call.id` for each tool
call — otherwise spans are dropped with *"no LLM call spans"* / *"no user
message found"*. Confirm with `POST /api/convert` before committing a fixture.

**Because both crews expose the same five BMAD roles, the same eval set scores
both** — the point of standardizing on OpenInference / `gen_ai.*`.

### 5b. Online — Phoenix

Phoenix auto-ingests the live crew traces (via the collector fan-out). We then
run **three evaluations** over the stored spans and attach each verdict back to
its span as an annotation (label + score + explanation):

1. **tool_call_accuracy** — did the agent's tool calls serve its step?
2. **hallucination** — is the output grounded in the tool/document results?
3. **goal_completion** — does the result satisfy the brief (three services + an incident banner)?

These are **not** hand-configured in the UI and lost on the next rebuild — they
ship in the repo as LLM-as-judge rubrics and a deployable runner under
[`evaluators/phoenix/`](../evaluators/phoenix/), and run as a CronJob:

```bash
# mount the rubrics + runner from the repo (no image to build):
kubectl -n agent-evals create configmap phoenix-evaluators \
  --from-file=evaluators/phoenix/run_evals.py \
  --from-file=evaluators/phoenix/templates.py \
  --from-file=evaluators/phoenix/requirements.txt

# EDIT manifests/01-phoenix/phoenix-evaluators.yaml → set OPENAI_BASE_URL to your
# Ollama /v1 endpoint (the same keyless host the crews use), then:
kubectl apply -f manifests/01-phoenix/phoenix-evaluators.yaml

# score what's already ingested now, instead of waiting for the 5-min schedule:
kubectl -n agent-evals create job --from=cronjob/phoenix-evaluators phoenix-evals-now
kubectl -n agent-evals logs -f job/phoenix-evals-now
```

Each pass pulls spans from the last `LOOKBACK_MINUTES`, runs the three rubrics
with the keyless in-cluster Ollama as the judge model (`JUDGE_MODEL=qwen3.6`),
and writes the scores back via Phoenix's `log_evaluations` API. Open any crew
span in the Phoenix UI (`:6006`) and the three annotations — label, 0/1 score,
and the judge's written explanation — are on its annotation panel. Swap the
`JUDGE_MODEL` / `OPENAI_BASE_URL` env in the CronJob for any OpenAI-compatible
judge. The same three criteria map onto the agentevals side via
[`eval-sets/eval_config.llm-judge.yaml`](../eval-sets/eval_config.llm-judge.yaml)
— see [`evaluators/README.md`](../evaluators/README.md) for the mapping.

> **Message content & redaction:** content-based judges (hallucination, goal
> completion, `response_match_score`) need the message bodies (`input` /
> `output` / `user_message`) on the spans. This pipeline keeps spans
> **full-fidelity** — no `redaction` processor on the traces pipeline — so those
> judges work directly and the exported fixtures carry real `gen_ai.input.messages`
> / `gen_ai.output.messages`. If you *re-introduce* a redaction processor to
> strip bodies for privacy, content judges will warn *"GenAI spans but missing
> message content"*; in that case either (a) add a parallel **un-redacted**
> branch that exports only to the eval backends (never to Grail), or (b) fall
> back to the structural `tool_trajectory_avg_score`, which needs no bodies.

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

Build the dashboard on these signals: eval score over time per agent/role,
tool-call accuracy trend, hallucination rate, goal-completion %, eval
cost/latency, pass/fail gate history — **correlated on the same traces as system
health**. One pane: *right thing × healthy system*.
