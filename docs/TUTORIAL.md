# Tutorial — observing agent evaluation end to end

This walk-through takes you from an empty cluster to a running pipeline that
scores two BMAD agent crews and lands both **decision-quality evals** and
**system-health telemetry** in one place.

Sections:

1. [Prereqs](#1-prereqs)
2. [Deploy the evaluation products](#2-deploy-the-evaluation-products)
3. [Fan out the collector](#3-fan-out-the-collector)
4. [Deploy and run the two crews](#4-deploy-and-run-the-two-crews)
5. [Evaluate — create an eval in the UI (Phoenix & agentevals), then automate it](#5-evaluate)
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

The goal of this section is to **create an evaluation yourself, by hand, in the
UI** — not to run a script. You do it twice: once in Phoenix, once in
agentevals. Both follow the same five moves: **pick the spans/sessions you care
about → curate them into a dataset/eval set → point the judge model at the
in-cluster Ollama (`qwen3.6`, no cloud key) → test the judge on a sample → save
it.** Once you trust the eval you built here, section 5c runs that *same* eval
set headless in CI.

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
>   token usage but *not* message bodies** — see the Goose note in 5b — so Goose
>   is scored by structural/token metrics, not content judges, until that is fixed.

### 5a. Create an evaluation in the Phoenix UI (online)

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

### 5b. Create an evaluation in the agentevals UI (same principle)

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
   eval set. That saved eval set is precisely what the headless CI gate in 5c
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

### 5c. Automate it — the offline CI gate (agentevals CLI)

Once you trust the eval set you built and saved in 5b, run that *same* eval set
headless so it gates every build. The gate scores a **recorded** crew trace
against a **golden eval set** with no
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

#### Deploy the three evaluations headless (Phoenix CronJob — online)

The eval you authored by hand in **5a** can also ship as repo-committed rubrics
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
and writes the scores back via Phoenix's `log_evaluations` API. Open any crew
span in the Phoenix UI (`:6006`) and the three annotations — label, 0/1 score,
and the judge's written explanation — are on its annotation panel. Swap the
`JUDGE_MODEL` / `OPENAI_BASE_URL` env in the CronJob for any OpenAI-compatible
judge. The same three criteria map onto the agentevals side via
[`eval-sets/eval_config.llm-judge.yaml`](../eval-sets/eval_config.llm-judge.yaml)
— see [`evaluators/README.md`](../evaluators/README.md) for the mapping. (The
message-content / redaction caveat in 5b applies here too — these three judges
all read the message bodies.)

**Because both crews speak the same OpenInference / `gen_ai.*` convention, one
eval set scores either** — the live CrewAI crew carries its BMAD personas on
`gen_ai.agent.name` (Product Manager, Solution Architect, Senior Software
Engineer, …), and Goose (now live too) is scored per `service.name`
(`goose-conductor`, …) with the structural `tool_trajectory_avg_score` over its
`execute_tool` spans until Goose message-body capture is fixed.

---

## 6. Observe the eval

The payoff: treat eval results as **first-class telemetry** so they sit next to
latency, token cost, and errors in Grail — on **one schema for both crews**.

Neither Phoenix annotations nor agentevals JSON auto-push to any backend. The
bridge re-emits every verdict as the **same** vendor-neutral OTel log event —

```
event.name == "gen_ai.evaluation.result"
```

— over OTLP/HTTP logs to the collector you fanned out in §3, which already
forwards logs to the vendor. Because both routes below produce that one event,
CrewAI and Goose land on the same fields (`gen_ai.crew`, `gen_ai.evaluation.name`,
`gen_ai.evaluation.score.value`/`.label`, `gen_ai.agent.name`) and feed the same
dashboard. There are two routes — pick by what the product can emit.

### 6a. Offline route — agentevals JSON → OTel log events (**CrewAI only**)

`agentevals run … --output json` produces a results document; pipe it through
the bridge to re-emit each score as a `gen_ai.evaluation.result` log event:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT="http://<gateway-collector>:4318"  # /v1/logs appended
pip install -r tools/eval-to-otel-logs/requirements.txt
python3 tools/eval-to-otel-logs/emit_evals.py results.json            # add --dry-run to inspect
```

This is **CrewAI only**. agentevals needs a recorded trace / golden eval-set,
and **Goose has no offline recorded-trace or eval-set format** — so there is no
Goose offline fixture here by design. Goose is scored *online* instead (§6b).
The CI gate (§5c) can pipe `agentevals run` straight into this tool so every CI
run shows up in Grail.

### 6b. Online route — Phoenix annotations read via REST → OTel log events (**CrewAI + Goose**)

The Phoenix CronJob (§5c) scores live spans and writes each verdict back as a
Phoenix **span annotation** (`evaluators/phoenix/run_evals.py`, via `px.Client`
/ `POST /v1/span_annotations`). Those annotations do not leave Phoenix on their
own. `tools/eval-to-otel-logs/phoenix_pull.py` READs them back over the
**Phoenix REST API** (not `px.Client` — the REST surface is the stable,
dependency-light contract) and re-emits each one through the *same* bridge:

```bash
export PHOENIX_ENDPOINT="http://phoenix.agent-evals.svc.cluster.local:6006"
export OTEL_EXPORTER_OTLP_ENDPOINT="http://<gateway-collector>:4318"
# all crews:
python3 tools/eval-to-otel-logs/phoenix_pull.py
# Goose only (online is Goose's ONLY route onto the shared schema):
python3 tools/eval-to-otel-logs/phoenix_pull.py --service-glob 'goose-*'
```

The REST contract, verified live on **Phoenix 20.19 / API v1**:

| call | returns |
|------|---------|
| `GET /v1/projects` | resolve the project `name` (`default`) → identifier |
| `GET /v1/projects/{project}/spans?limit=&cursor=` | crew spans, newest-first; each has `context.span_id` (hex) + `attributes` |
| `GET /v1/projects/{project}/span_annotations?span_ids=<id,…>` | the eval verdicts: `name`, `annotator_kind`, `result.{label,score,explanation}`, `span_id` |

Two things to get right (both verified against the live API):

- **Span-id form.** `span_ids` is the **OpenTelemetry hex span id**
  (`context.span_id`, e.g. `4bbd34d5dbe5db8e`) — **not** the Phoenix base64 node
  id (`span["id"]`), which 404s.
- **Status codes.** Omitting `span_ids`/`identifier` → **422**; span ids that
  match nothing → **404** ("None of the supplied span_ids exist"); a real span
  with no annotations yet → **200** with `{"data": []}`. So 404 means *wrong id
  form / not ingested*, empty-200 means *ingested but unscored*.

Because the annotation carries the exact span it scored, the re-emitted event
keeps `gen_ai.span.id` + `gen_ai.trace.id` — a tighter eval↔runtime join than
`service.name` alone. **Goose is online-only**: it emits no message bodies
(verified live), so its online scores are structural, but they ride the exact
same event and schema as CrewAI — which is the whole point.

> **Optional — Dynatrace built-in app.** The custom dashboard below reads the
> OTel log events directly (`fetch logs | filter event.name == …`). If you also
> want Dynatrace's built-in *AI Evaluations & LLM-as-judge* app (which reads
> Grail **bizevents**, not log events), add an OpenPipeline rule that
> reclassifies the `gen_ai.evaluation.result` log event into a bizevent — a
> vendor add-on, not part of the core path. See
> [`tools/eval-to-otel-logs/README.md`](../tools/eval-to-otel-logs/).

### 6c. The dashboard

Build it on these signals: eval score over time per agent/role, tool-call
accuracy trend, hallucination rate, goal-completion %, eval cost/latency,
pass/fail gate history — **correlated on the same traces as system health**.
Both routes write one event name, so the per-crew and per-evaluator tiles fill
for CrewAI (offline + online) and Goose (online) from a single query. One pane:
*right thing × healthy system*. The ready-made board is in
[`dashboards/`](../dashboards/).
