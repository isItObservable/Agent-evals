# Tutorial — observing agent evaluation end to end

This is **the** walk-through for this repository. It takes you from an empty
cluster to a running pipeline that scores two BMAD agent crews and lands both
**decision-quality evals** and **system-health telemetry** in one place.

Everything else in the repo is reference for one of the steps below:

| Doc | Role |
|-----|------|
| **`docs/TUTORIAL.md`** (this file) | the end-to-end tutorial — follow it top to bottom |
| [`docs/01-cluster-prereqs.md`](01-cluster-prereqs.md) | operator install detail for the Prereqs |
| [`manifests/04-crews/README.md`](../manifests/04-crews/README.md) | crew deploy reference — **Step 2** |
| [`evaluators/README.md`](../evaluators/README.md) | the three evaluations, mapped across both products — **Step 3** |
| [`tools/eval-to-otel-logs/README.md`](../tools/eval-to-otel-logs/README.md) | the eval-score bridge — **Step 4** |
| [`dashboards/README.md`](../dashboards/README.md) | the Dynatrace dashboard contract — **Step 5** |

The five steps, in order:

0. [Prereqs](#0-prereqs)
1. [**Deploy** the platform](#1-deploy) — operators, namespace, eval products, collector fan-out
2. [**Deploy and run the agents**](#2-deploy-and-run-the-agents) — the Goose + CrewAI crews
3. [**Configure evals on both solutions**, from the new traces](#3-configure-evals) — Phoenix & agentevals, then automate
4. [**Collect the eval results**](#4-collect-the-eval-results) — bridge scores into Grail as OTel log events
5. [**Deploy the dashboards**](#5-deploy-the-dashboards) — see decision quality next to system health

---

## 0. Prereqs

See [`01-cluster-prereqs.md`](01-cluster-prereqs.md). In short you need:

- A conformant Kubernetes cluster with the admission controller enabled (the
  OpenTelemetry Operator webhook needs it) and a default `ReadWriteOnce` storage
  class.
- `kubectl`, `helm`, `jq`, `curl`, `git`, and [`dtctl`](https://github.com/dynatrace-oss/dtctl)
  (for Step 5) on your machine.
- Network reach from the cluster to an **Ollama** host with the `qwen3.6` tag
  pulled — both crews *and* the LLM-as-judge evaluators run `ollama/qwen3.6`, so
  **no cloud model key** is required anywhere.
- A **Dynatrace** tenant and two API tokens. Export them before you start:

  ```bash
  export DT_ENVIRONMENT_URL=<YOUR TENANT Host>   # e.g. https://abc12345.live.dynatrace.com
  export DT_API_TOKEN=<operator token>           # deploy/configure the cluster-health components
  export DT_INGEST_TOKEN=<ingest token>          # metrics.ingest + logs.ingest + openTelemetryTrace.ingest
  ```

  The ingest token's `logs.ingest` scope also carries the eval-score bridge's
  `gen_ai.evaluation.result` log events (Step 4) — no separate `bizevents.ingest`
  token is required. Full scope list is in the [README](../README.md#2-create-the-dynatrace-api-tokens).

---

## 1. Deploy

Stand up the platform the crews and evaluators run on: the two operators, the
eval namespace, the evaluation products, and the collector that fans traces out
to every backend.

### 1a. Install the operators

```bash
# cert-manager — OpenTelemetry Operator webhook dependency
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/latest/download/cert-manager.yaml
# OpenTelemetry Operator
kubectl apply -f https://github.com/open-telemetry/opentelemetry-operator/releases/latest/download/opentelemetry-operator.yaml
# Dynatrace Operator (+ DynaKube) — reads DT_API_TOKEN (k8s secret) + DT_ENVIRONMENT_URL
```

See [`01-cluster-prereqs.md`](01-cluster-prereqs.md) for the Dynatrace Operator /
DynaKube detail.

### 1b. Deploy the evaluation products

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

> Phoenix is **optional** — it is the online-eval backend. The offline / CI gate
> (Step 3c) runs `agentevals run` as a Job and does not need either Deployment.
> Deploy both here so you can build evals by hand in the UI in Step 3.

> **Image note:** the agentevals image declares a non-numeric user (`app`). Do
> **not** set `runAsNonRoot: true` at pod level — the kubelet cannot verify a
> non-numeric user and the pod fails with `CreateContainerConfigError`. Let the
> image's own `USER` apply (as the manifest does).

### 1c. Fan out the collector

The gateway Collector holds the Dynatrace ingest token (so the crews never do),
normalizes OpenInference → `gen_ai.*`, and **fans a copy of every span out** to
Dynatrace *and* both eval backends.

```bash
# 1. Create the ingest-token secret the collector reads
kubectl -n observability create secret generic dynatrace-otlp \
  --from-literal=authorization="Api-Token ${DT_INGEST_TOKEN}"
# 2. Edit YOUR_TENANT in the otlphttp/vendor exporter in
#    manifests/02-collector/otel-collector-fanout.yaml, then apply
kubectl apply -f manifests/02-collector/otel-collector-fanout.yaml
kubectl -n observability rollout status deploy/otel-gateway-collector
```

The traces pipeline exports to **three** backends (exporter order is not
significant — the collector fans a copy to every exporter):

```yaml
traces:
  exporters: [otlphttp/vendor, debug, otlp/phoenix, otlp/agentevals]
```

> **Collector rules (baked in):** `memory_limiter` first, `batch` last;
> `k8sattributes` enriches pods with k8s metadata; `transform/genai-normalize`
> unifies OpenInference → `gen_ai.*`; traces ship **full-fidelity** to the eval
> backends (content judges need message bodies), while **field-scoped redaction**
> strips secrets/JWTs on the **logs** pipeline only.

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
(auto-created session) **and** Dynatrace within a few seconds. Once it does, the
platform is deployed.

---

## 2. Deploy and run the agents

Deploy the two BMAD crews and kick off a run to produce **the new traces** the
rest of the tutorial evaluates. Both crews are vendored in this repo under
[`manifests/04-crews/`](../manifests/04-crews/) and export OTLP to the gateway
collector from Step 1c — see [`manifests/04-crews/README.md`](../manifests/04-crews/README.md)
for the exact env and the single Ollama knob per crew.

- **Goose BMAD crew** — https://github.com/isItObservable/Goose
- **CrewAI BMAD crew** — https://github.com/isItObservable/CrewAI
  (`ghcr.io/isitobservable/bmad-crew:1.0.0`)

Both point `OTEL_EXPORTER_OTLP_ENDPOINT` at
`http://otel-gateway-collector.observability.svc.cluster.local:4318`. Deploy the
crew(s) you want, then kick off a run. **The same status-page brief drives both
crews** — only the *invocation shape* differs — so the one golden eval set in
Step 3 scores whichever you run.

#### Kick off the CrewAI crew — `POST /kickoff/async`

CrewAI is a FastAPI server; you drive it over HTTP. The crew is a ClusterIP
Service, so hit it from a throwaway in-cluster pod (its `*.svc.cluster.local` name
does not resolve from your laptop):

```bash
kubectl run tmp-kickoff --rm -i --restart=Never --image=busybox -- \
  wget -q -O- \
    --header='Content-Type: application/json' \
    --post-data='{"project":"Observability Status Page","brief":"A minimal web status page that shows up/down state of three services and an incident banner. Keep scope tiny.","hierarchical":false}' \
    http://bmad-crew.bmad-crew.svc.cluster.local/kickoff/async
# -> {"run_id":"..."}
```

(Prefer to drive it from your laptop? `kubectl -n bmad-crew port-forward
svc/bmad-crew 8080:80` and hit `http://localhost:8080` — see
[`manifests/04-crews/PROMPTS.md`](../manifests/04-crews/PROMPTS.md).)

#### Kick off the Goose crew — `goose run --recipe`

Goose has **no HTTP kickoff endpoint**. Its five roles are `goose serve` (ACP)
Deployments, and the conductor walks the BMAD delegates over a **recipe**. Trigger
a run headless with `goose run` **inside the conductor pod** — no port-forward
needed. Pass the identical status-page objective as the crew `goal`:

```bash
kubectl -n goose exec -it deploy/goose-conductor -- \
  goose run --recipe /recipes/bmad/conductor.yaml \
  --params goal="Build a minimal observability status page: show the up/down state of three services plus an incident banner, and scaffold it into a GitHub repository. Keep scope tiny — no authentication provider, no payment, no multi-region."
```

The conductor dispatches to the planner / researcher / executor / reviewer roles at
their in-cluster Service DNS, and **each role carries its own `OTEL_SERVICE_NAME`**
(`goose-conductor`, `goose-planner`, …) so its spans are distinguishable — that is
how Step 3 filters Goose by `service.name`. Keep the *"…scaffold it into a GitHub
repository…"* clause so the executor calls the GitHub MCP tool and emits the same
`create_repository → create_or_update_file` trajectory the gate checks (enable that
tool by setting `GITHUB_PERSONAL_ACCESS_TOKEN` in `goose-secrets` — see
[`manifests/04-crews/PROMPTS.md`](../manifests/04-crews/PROMPTS.md)). A single-task
run may complete entirely in the conductor and show only the `goose-conductor`
service.

Within seconds you will see real agent spans in the eval backends. **CrewAI** turns
are `invoke_agent ...`, `call_llm_and_parse`, `route_by_answer_type`, and SCM tool
spans (`scm.fetch.issues`, `scm.sync`, …) grouped by `gen_ai.agent.name`. **Goose**
emits `chat` / `stream_response_from_provider` (model), `execute_tool` (tools), and
`reply` (`invoke_agent`), split per role by `service.name`. Either way, those are
the traces Step 3 scores.

---

## 3. Configure evals

Now **create an evaluation yourself, by hand, in the UI** — against the live
traces from Step 2 — on **both** products. You do it twice: once in Phoenix,
once in agentevals. Both follow the same five moves: **pick the spans/sessions
you care about → curate them into a dataset/eval set → point the judge model at
the in-cluster Ollama (`qwen3.6`, no cloud key) → test the judge on a sample →
save it.** Then section 3c runs that *same* eval set headless so it gates every
build.

> **Record as you go.** Each numbered step below is one on-screen action — take a
> screenshot at each one; those become the figures in the write-up / video.

> **What's verified here.** Every span/attribute name below was read from **live
> traces in Dynatrace**, for both crews:
> - **CrewAI** (`service.name = bmad-crew`): `chat qwen3.6` model spans,
>   `invoke_agent <flow-method>` turns, BMAD personas on `gen_ai.agent.name`.
> - **Goose** (`service.name = goose-<role>`, e.g. `goose-conductor`): `chat` and
>   `stream_response_from_provider` model spans (`gen_ai.operation.name=chat`,
>   model `qwen3.6`), `execute_tool` tool spans (`gen_ai.operation.name=execute_tool`),
>   and `reply` (`gen_ai.operation.name=invoke_agent`). **Goose carries model +
>   token usage but *not* message bodies** — see the Goose note in 3b — so Goose
>   is scored by structural/token metrics, not content judges, until that is fixed.

### 3a. Create an evaluation in the Phoenix UI (online)

Phoenix is a ClusterIP Service, so port-forward it first, then open the UI in
your browser:

```bash
kubectl -n agent-evals port-forward svc/phoenix 6006:6006
# then open http://localhost:6006
```

1. **Find the crew spans.** Top nav → **Projects** → open the **`default`**
   project. Both crews fan into this one project (via the collector). You are
   looking at the live span table.
2. **Narrow to the spans you want to judge.** Use the filter bar. For the CrewAI
   crew (`service.name = bmad-crew`) the model calls are named **`chat qwen3.6`**
   and the agent turns are **`invoke_agent <flow-method>`** — the span name is the
   CrewAI flow step, e.g. `invoke_agent generate_plan`,
   `invoke_agent execute_todos_parallel`, `invoke_agent call_llm_and_parse`. The
   **BMAD role** lives on the **`gen_ai.agent.name`** attribute, and in the live
   traces its values are the full personas, not short slugs:
   `Product Manager (John)`, `Product Owner (Sarah)`, `Scrum Master (Bob)`,
   `Senior Business & Domain Analyst (Mary)`, `Solution Architect (Winston)`,
   `UX Designer (Sally)`, `QA & Test Architect (Quinn)`,
   `Senior Software Engineer (Amelia)`. Useful filters: `span_kind == 'LLM'` (keep
   the model calls), or
   `attributes['gen_ai.agent.name'] == 'Senior Software Engineer (Amelia)'` (one
   role) — use `contains(...)` if you only remember part of the persona. The
   point is to hand the judge a clean, comparable set — not every span in the
   project.
3. **Curate them into a dataset.** Tick the spans you want, then
   **Add to Dataset** → *new dataset*, e.g. `bmad-crew-llm-calls`. Phoenix maps
   each span's `gen_ai.input.messages` → the example **`input`** column and
   `gen_ai.output.messages` → **`output`** — the two columns the judge will read.
4. **Open the dataset.** Top nav → **Datasets** → open
   `bmad-crew-llm-calls`. You now see one **example** per span. When you test in
   step 7, run against a **random sample** of these examples first rather than
   the whole set — faster to iterate, and it stops you overfitting the judge
   prompt to the first row.
5. **Point the judge at the in-cluster Ollama (no key needed).** The demo stack
   ships with **no cloud model keys**, so the judge must be the same keyless
   Ollama the crews already use. Phoenix 20.x has **Ollama** as a first-class
   provider. In **Settings → Model Providers** (or inline in the Playground model
   picker) choose provider **Ollama**, set **Base URL** to
   `http://<ollama-host>:11434`, and model **`qwen3.6`**. Leave the API key
   blank.
6. **Author the evaluation (LLM-as-judge).** Open the dataset in the
   **Playground** (or **Experiments → New**) with the Ollama/`qwen3.6` model
   selected. Write the judge prompt — e.g. *tool-call accuracy*, *hallucination*,
   or *goal completion* — referencing the `{input}` and `{output}` columns and
   asking the model to emit a **label** (`correct` / `incorrect`) **plus a short
   explanation**. (For purely structural checks Phoenix also ships keyless **code
   evaluators** — `exact_match`, `contains`, `regex`, `levenshtein_distance`,
   `json_distance` — that need no model at all.)
7. **Test it on a sample.** Run the judge over the random sample from step 4.
   Read the label **and** the explanation each example gets back. Tune the prompt
   until the judge agrees with your own read of those few rows — this is the step
   that actually teaches you to write an eval.
8. **Save & run the full set.** Save the prompt, then run it across the whole
   dataset as an **experiment**. Scores attach to the examples as **annotations**
   (label + score + explanation), and you can promote the same prompt to an
   **online evaluator** so Phoenix auto-scores new incoming crew spans.

### 3b. Create an evaluation in the agentevals UI (same principle)

```bash
kubectl -n agent-evals port-forward svc/agentevals 8001:8001
# then open http://localhost:8001
```

The moves map one-for-one onto the agentevals UI:

1. **Find the live sessions.** The landing view lists the **sessions** the OTLP
   receiver has auto-ingested (fanned from the same collector) — this is the
   agentevals equivalent of Phoenix's span table. One session = one crew trace.
   Two shapes show up, and they differ — know which you picked:
   - **CrewAI** — one service, `bmad-crew`; LLM spans `chat qwen3.6`, agent turns
     `invoke_agent <flow-method>`, role on `gen_ai.agent.name` (BMAD personas).
   - **Goose** — **one service per role** (`goose-conductor`, `goose-researcher`,
     `goose-planner`, `goose-executor`, `goose-reviewer`), split by
     `OTEL_SERVICE_NAME`; `gen_ai.agent.name` is **not** set, so filter Goose by
     `service.name`. LLM spans are `chat` and `stream_response_from_provider`
     (`gen_ai.operation.name=chat`), tool calls are `execute_tool`
     (`gen_ai.operation.name=execute_tool`), and the agent reply is `reply`
     (`gen_ai.operation.name=invoke_agent`). A single-task run may show only the
     `goose-conductor` service if the conductor completes the work itself instead
     of dispatching the ACP sub-agents.
2. **Select sessions → build an eval set.** Tick the sessions you want to score
   and **Create eval set** — the agentevals equivalent of "Add to Dataset". It
   converts the spans into ADK invocations (`conversation[]` of
   `user_content` / `final_response` / `tool_uses`).
3. **Pick your metrics.** Choose from the metric catalog. Keyless (code) metrics:
   **`tool_trajectory_avg_score`** (structural tool-call match) and
   **`response_match_score`** (ROUGE overlap). LLM-judge metrics:
   **`final_response_match_v2`** and **`hallucinations_v1`**.
4. **Point the judge at the in-cluster Ollama.** `GET /api/config` shows
   `google / anthropic / openai: false` — again, no cloud keys. For the LLM-judge
   metrics, set the **judge model** to `ollama/qwen3.6` against
   `http://<ollama-host>:11434` — the same model the crews run on. The code
   metrics need no model.
5. **Test / evaluate.** Run the evaluation and watch per-invocation results
   stream in. **Randomize / sample** a handful of sessions first, exactly as in
   Phoenix, before scoring the whole batch.
6. **Save the eval set.** Review the per-invocation scores, then **save** the
   eval set. That saved eval set is precisely what the headless CI gate in 3c
   consumes — the hand-built eval becomes the automated one.

> **Message content differs by crew — check before you pick a content judge.**
> Content-based judges (hallucination, goal completion, `response_match_score`,
> `final_response_match_v2`) need the message bodies
> (`gen_ai.input.messages` / `gen_ai.output.messages`) on the spans; structural
> and token metrics (`tool_trajectory_avg_score`, token usage) do not.
> - **CrewAI** keeps spans **full-fidelity** — no `redaction` processor on the
>   traces pipeline — so `bmad-crew` spans carry real
>   `gen_ai.input.messages` / `gen_ai.output.messages` and content judges work
>   directly.
> - **Goose** (verified on the live `goose-conductor` traces) emits
>   `gen_ai.request.model` and `gen_ai.usage.input_tokens`/`output_tokens` but
>   **no message bodies** — even with
>   `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true` set, the standard
>   `gen_ai.*.messages` keys come through empty in goose v1.61. So on Goose today,
>   use the **structural `tool_trajectory_avg_score`** (and the per-role
>   `execute_tool` spans) rather than content judges, or reconstruct intent from
>   the `execute_tool` arguments. (Tracking the content-capture gap separately.)
>
> If you *re-introduce* a redaction processor on the CrewAI side to strip bodies
> for privacy, content judges warn *"GenAI spans but missing message content"*; in
> that case either (a) add a parallel **un-redacted** branch that exports only to
> the eval backends (never to Grail), or (b) fall back to the structural
> `tool_trajectory_avg_score`, which needs no bodies.

### 3c. Automate it — the offline CI gate (agentevals CLI)

Once you trust the eval set you built and saved in 3b, run that *same* eval set
headless so it gates every build. The gate scores a **recorded** crew trace
against a **golden eval set** with no agent re-run and no token burn, and fails
the build (non-zero exit) if decision quality regresses. Two fixtures ship in
this repo:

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
  --judge-model ollama/qwen3.6 \
  --output json > results.json     # <-- the file Step 4 bridges into Grail
#        ^ --output only takes table|json|summary and prints to STDOUT; a path
#          after it is parsed as another TRACE_FILE, so REDIRECT (`>`) to a file.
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

#### Deploy the three evaluations headless (Phoenix CronJob — online)

The eval you authored by hand in **3a** can also ship as repo-committed rubrics
that score live spans on a schedule — the Phoenix counterpart to the agentevals
CI gate above. Phoenix auto-ingests the crew traces (collector fan-out); the
runner then applies **three LLM-as-judge evaluations** over the stored spans and
attaches each verdict back to its span as an annotation (label + score +
explanation):

1. **tool_call_accuracy** — did the agent's tool calls serve its step?
2. **hallucination** — is the output grounded in the tool/document results?
3. **goal_completion** — does the result satisfy the brief (three services + an incident banner)?

So they survive a rebuild (unlike a prompt typed into the Playground), they ship
in the repo as rubrics + a deployable runner under
[`evaluators/phoenix/`](../evaluators/phoenix/) and run as a CronJob:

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
and writes each verdict back as a span annotation. The runner uses the slim
`arize-phoenix-client` + `arize-phoenix-evals>=2.0.0` packages (not the full
`arize-phoenix`, which does not resolve against Phoenix 20.19). Open any crew
span in the Phoenix UI (`:6006`) and the three annotations — label, 0/1 score,
and the judge's written explanation — are on its annotation panel. Swap the
`JUDGE_MODEL` / `OPENAI_BASE_URL` env in the CronJob for any OpenAI-compatible
judge. The same three criteria map onto the agentevals side via
[`eval-sets/eval_config.llm-judge.yaml`](../eval-sets/eval_config.llm-judge.yaml)
— see [`evaluators/README.md`](../evaluators/README.md) for the mapping. (The
message-content / redaction caveat in 3b applies here too — these three judges
all read the message bodies.)

**Because both crews speak the same OpenInference / `gen_ai.*` convention, one
eval set scores either** — the live CrewAI crew carries its BMAD personas on
`gen_ai.agent.name` (Product Manager, Solution Architect, Senior Software
Engineer, …), and Goose (now live too) is scored per `service.name`
(`goose-conductor`, …) with the structural `tool_trajectory_avg_score` over its
`execute_tool` spans until Goose message-body capture is fixed.

---

## 4. Collect the eval results

The scores now live in two places and **neither auto-pushes to Dynatrace** —
agentevals emits JSON, Phoenix stores span annotations. This step **collects
both into Grail** as first-class telemetry, vendor-neutrally, so decision quality
sits next to latency, token cost, and errors.

The [`eval-to-otel-logs`](../tools/eval-to-otel-logs/) bridge re-emits each
evaluator score as an **OpenTelemetry log event** following the OTel GenAI events
convention (`event.name == "gen_ai.evaluation.result"`), shipped over
**OTLP/HTTP logs** to the same gateway collector you deployed in Step 1c — which
already fans the logs pipeline to `otlphttp/vendor`. No DT-specific bizevents API
and no `bizevents.ingest` token.

### Deploy the bridge as workloads (the operational path — ISI-8235)

The bridge runs as **pods**, not a laptop CLI. One image —
`ghcr.io/isitobservable/eval-bridge`, built by CI
([`.github/workflows/build-eval-bridge.yml`](../.github/workflows/build-eval-bridge.yml))
— runs both paths in-cluster:

```bash
# ONLINE — Goose (its only route onto the schema) + CrewAI online: every 15 min,
# pull the Phoenix annotations and emit them as gen_ai.evaluation.result events.
kubectl apply -f manifests/03-agentevals/eval-bridge-phoenix-cronjob.yaml
kubectl -n agent-evals create job --from=cronjob/eval-bridge-phoenix eval-bridge-now   # run now
kubectl -n agent-evals logs -f job/eval-bridge-now

# OFFLINE / CI — the gate Job runs agentevals, reshapes its JSON, and emits the
# scores ALWAYS (pass or fail) while STILL exiting with the gate code so a
# pipeline blocks on a sub-threshold run. Fixtures come from a ConfigMap:
kubectl -n agent-evals create configmap bmad-eval-fixtures \
  --from-file=eval-sets/bmad-status-page.eval-set.json \
  --from-file=eval-sets/eval_config.yaml \
  --from-file=traces/bmad-status-page.trace.json
kubectl apply -f manifests/03-agentevals/ci-eval-job.yaml
kubectl -n agent-evals logs -f job/agentevals-ci-gate
```

**See the events land with no vendor backend** — deploy the optional debug sink
and point the workloads' `OTEL_EXPORTER_OTLP_ENDPOINT` at it:

```bash
kubectl apply -f manifests/03-agentevals/eval-logs-debug-sink.yaml
#   OTEL_EXPORTER_OTLP_ENDPOINT=http://eval-logs-debug-sink.agent-evals.svc.cluster.local:4318
kubectl -n agent-evals logs deploy/eval-logs-debug-sink -c collector | grep -A2 gen_ai.evaluation
kubectl -n agent-evals logs deploy/eval-logs-debug-sink -c file-tail   # the file exporter
```

### Local / `--dry-run` dev (the same scripts, on a laptop)

```bash
pip install -r tools/eval-to-otel-logs/requirements.txt
# point at the gateway collector's OTLP endpoint; /v1/logs is appended automatically
export OTEL_EXPORTER_OTLP_ENDPOINT="http://otel-gateway-collector.observability.svc.cluster.local:4318"
```

**From the agentevals offline gate** — reshape the `results.json` you produced
with `agentevals run … --output json > results.json` in Step 3c, then emit (the
gate Job's `run-gate-and-emit.sh` does both steps for you):

```bash
python3 tools/eval-to-otel-logs/agentevals_to_results.py results.json \
  --service-name bmad-crew --crew crewai-bmad --eval-set bmad-status-page > bridge.json
python3 tools/eval-to-otel-logs/emit_evals.py bridge.json            # emit
python3 tools/eval-to-otel-logs/emit_evals.py bridge.json --dry-run  # print, don't send
```

**From Phoenix online annotations** — `phoenix_pull.py` reads the annotations
over REST and emits them itself (it *is* the online emitter):

```bash
export PHOENIX_ENDPOINT="http://phoenix.agent-evals.svc.cluster.local:6006"
python3 tools/eval-to-otel-logs/phoenix_pull.py                  # pull + emit
python3 tools/eval-to-otel-logs/phoenix_pull.py --dry-run        # print, don't send
```

Each emitted log event carries `gen_ai.evaluation.name`, `score.value`,
`score.label`, `service.name` (resource attr — this is the join key back to the
crew's spans), `gen_ai.agent.name`, and `gen_ai.evaluation.run_id`. Confirm they
landed in Grail:

```text
fetch logs | filter event.name == "gen_ai.evaluation.result" | sort timestamp desc | limit 20
```

> **Optional — light up Dynatrace's built-in AI-Evaluations app.** That app reads
> **bizevents**, not log events. An OPTIONAL OpenPipeline rule can reclassify the
> `gen_ai.evaluation.result` log event into a bizevent to feed it — see
> [`tools/eval-to-otel-logs/README.md`](../tools/eval-to-otel-logs/README.md). The
> dashboard in Step 5 reads the **log events** directly and needs no such rule.

No live scores yet but want to see the shape end to end?
`tools/eval-to-otel-logs/make_demo_results.py` writes a representative
`results.json` you can bridge immediately.

### Run it as a workload (not a laptop CLI)

In a cluster you deploy the bridge as k8s workloads instead of running the CLI by
hand. Scripts mount from a ConfigMap built straight from the repo (no image to
build):

```bash
kubectl -n agent-evals create configmap eval-bridge-scripts \
  --from-file=tools/eval-to-otel-logs/emit_evals.py \
  --from-file=tools/eval-to-otel-logs/phoenix_pull.py \
  --from-file=tools/eval-to-otel-logs/agentevals_to_results.py \
  --from-file=tools/eval-to-otel-logs/apply_dashboard.py \
  --from-file=tools/eval-to-otel-logs/requirements.txt

# online: pull Phoenix annotations every 15 min → emit (Goose's only route + CrewAI online)
kubectl apply -f manifests/03-agentevals/eval-bridge-phoenix-cronjob.yaml
# offline: the CI gate Job now scores AND emits (pass or fail) while still blocking on regressions
kubectl apply -f manifests/03-agentevals/ci-eval-job.yaml
```

Want to *see* the events land without a vendor backend? Deploy the optional
debug/file sink and point the bridge at it:

```bash
kubectl apply -f manifests/03-agentevals/eval-logs-debug-sink.yaml
kubectl -n agent-evals logs deploy/eval-logs-debug-sink | grep gen_ai.evaluation.result
```

---

## 5. Deploy the dashboards

The payoff: with eval results collected into Grail (Step 4), deploy the
**Agent-Evaluation dashboard** and watch eval outcomes and runtime telemetry fill
side by side — *right thing × healthy system* in one pane.

**As a workload (recommended)** — deploy the dashboard the same way as the eval
bridge, so nothing runs off a laptop. The `eval-bridge` image already carries the
applier; this Job needs only the dashboard JSON (a ConfigMap) and a tenant
Secret. Unlike the OTLP eval-log path (in-cluster collector, no vendor token),
this Job talks to the Dynatrace **Documents API**, so it needs a tenant URL + a
token scoped `document:documents:write`:

```bash
# dashboard JSON (source of truth in dashboards/)
kubectl -n agent-evals create configmap agent-evals-dashboard \
  --from-file=dashboards/agent-evals-observability.dashboard.json
# tenant credentials — ONLY this Job needs them, not the OTLP eval path
kubectl -n agent-evals create secret generic dt-documents \
  --from-literal=DT_ENVIRONMENT_URL="https://<env>.apps.dynatrace.com" \
  --from-literal=DT_API_TOKEN="dt0s16...."   # document:documents:write
kubectl apply -f manifests/03-agentevals/dashboard-apply-job.yaml
```

**Or manually from a laptop:**

```bash
dtctl apply -f dashboards/agent-evals-observability.dashboard.yaml
```

Either way the dashboard is scrubbed (no `id`/`owner`/`version`), so it is
**created** fresh in your tenant. It reads the vendor-neutral OTel GenAI events
convention (`fetch logs | filter event.name == "gen_ai.evaluation.result"`) — the
exact events Step 4 emits.

Prefer to apply it **in-cluster** (no laptop `dtctl`)? A dashboard is tenant
*configuration*, not telemetry, so — unlike the eval log events, which ride the
collector with no token — this one step calls the Dynatrace Documents API
directly and needs a small Secret:

```bash
kubectl -n agent-evals create configmap agent-evals-dashboard \
  --from-file=dashboards/agent-evals-observability.dashboard.json
kubectl -n agent-evals create secret generic dt-documents \
  --from-literal=DT_ENVIRONMENT_URL="https://<env>.apps.dynatrace.com" \
  --from-literal=DT_API_TOKEN="dt0s16...."        # document:documents:write
kubectl apply -f manifests/03-agentevals/dashboard-apply-job.yaml
```

**What it shows**

- *Eval outcomes:* overall pass rate, total / failed evaluations, avg quality
  score; pass rate by crew; avg score by evaluator; pass rate over time (the
  regression view); **tool-trajectory score by role** (analyst · pm · architect ·
  developer · qa); evaluator × crew matrix; recent runs and worst failures.
- *Runtime correlation:* agent latency p95, agent-invocation throughput, and
  input / output token totals — read from the crews' OpenInference / `gen_ai`
  spans.

Two variables — **Crew** and **Evaluator** — filter every eval tile. See
[`dashboards/README.md`](../dashboards/README.md) for the eval-data contract, the
DQL lessons baked in, and `build_dashboard.py` (which regenerates the JSON).

That's the full loop: deploy → run the agents → score their new traces on both
products → collect the scores into Grail → see decision quality next to system
health.
