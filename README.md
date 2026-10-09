# Observing Agent Evaluation — agentevals + Arize Phoenix on OpenTelemetry

> A healthy trace does not mean the agent did the **right** thing. This tutorial
> stands up two OTel-instrumented BMAD agent crews, two evaluation products, and
> one OpenTelemetry pipeline that observes **decision quality** and **system
> health** side by side — all the way into Grail / Dynatrace.

This is the companion repository for the IsItObservable episode on **agent
evaluation**. Everything here is reproducible on any Kubernetes cluster.

---

## The idea in one picture

```
 ┌─────────────────┐     OTLP      ┌───────────────────────┐   ┌──────────────────────────────┐
 │ Goose BMAD crew │──────────────►│                       │──►│ Dynatrace OTLP (Grail)         │  system health
 ├─────────────────┤               │  OpenTelemetry        │   ├──────────────────────────────┤
 │ CrewAI BMAD crew│──────────────►│  Collector (gateway)  │──►│ Arize Phoenix (online evals)   │  decision quality
 └─────────────────┘  logs/traces/ │  — fan-out exporters  │   ├──────────────────────────────┤
                         metrics    │                       │──►│ agentevals (live + CI gate)    │  trajectory scoring
                                    └───────────────────────┘   └──────────────────────────────┘
```

Two evaluation modes, both driven off the **same** OpenTelemetry traces:

| Mode | Tool | What it answers | Where |
|------|------|-----------------|-------|
| **Offline / CI** | **agentevals** (`agentevals-dev`, aevals.ai) | "Did this change make the crew better or worse?" — score a recorded trace against a golden eval set, gate the pipeline. No agent re-run, no token burn. | `manifests/03-agentevals/ci-eval-job.yaml`, `.github/workflows/agentevals-ci.yml`, `eval-sets/` |
| **Online / production** | **Arize Phoenix** (self-hosted) | "Is the crew still good in prod?" — auto-score live crew traffic as traces arrive. | `manifests/01-phoenix/phoenix.yaml` |

The glue is **OpenInference** — OTel semantic conventions for LLM/agent spans —
which every backend here understands.

---

## Why two "agentevals" is a teaching moment

There are two unrelated projects named *agentevals*:

- **`agentevals-dev/agentevals`** (aevals.ai, Apache-2.0) — the **OpenTelemetry-native, trace-scoring** tool. This is the hero of an *observability* episode: it reads OTel traces and scores them. **This is what this tutorial uses.**
- **`langchain-ai/agentevals`** (MIT) — an in-code trajectory-evaluator library with **no OTel**. Great for unit-style tests inside LangChain apps, but it is not a telemetry tool.

We use the OTel-native one everywhere below.

---

## Quickstart

Prerequisites: a Kubernetes cluster with the **Dynatrace Operator** and the
**OpenTelemetry Operator** installed, and a Dynatrace OTLP token. See
[`docs/01-cluster-prereqs.md`](docs/01-cluster-prereqs.md).

```bash
# 1. Namespace for the eval products
kubectl apply -f manifests/00-namespace/namespace.yaml

# 2. Evaluation products
kubectl apply -f manifests/01-phoenix/phoenix.yaml          # Arize Phoenix (online)
kubectl apply -f manifests/03-agentevals/agentevals.yaml    # agentevals live receiver + UI

# 3. Collector fan-out  (edit YOUR_TENANT + create the dynatrace-otlp secret first)
kubectl apply -f manifests/02-collector/otel-collector-fanout.yaml

# 4. The two crews  (see manifests/04-crews/README.md — they live in their own repos)
#    Goose:  https://github.com/isItObservable/Goose
#    CrewAI: https://github.com/isItObservable/CrewAI  (ghcr.io/isitobservable/bmad-crew:1.0.0)

# 5. Kick off a crew run, then open the UIs
kubectl -n agent-evals port-forward svc/phoenix 6006:6006      # Phoenix UI  -> http://localhost:6006
kubectl -n agent-evals port-forward svc/agentevals 8001:8001   # agentevals  -> http://localhost:8001
```

Full walk-through: **[`docs/TUTORIAL.md`](docs/TUTORIAL.md)**.

---

## Two gotchas the design is built around

1. **Phoenix is a terminal OTLP backend, not a relay.** You cannot chain
   `Phoenix → Dynatrace`. Land spans in *both* by fanning out **at the
   collector** with two exporters — exactly what
   `manifests/02-collector/otel-collector-fanout.yaml` does.

2. **Eval scores are not auto-forwarded to Grail.** Phoenix stores them as span
   annotations; agentevals emits JSON scores. To observe eval results *in
   Dynatrace* you must **re-emit** them as OTel metrics / span attributes through
   the collector. See [`docs/TUTORIAL.md`](docs/TUTORIAL.md) §6.

> A third, practical gotcha you will hit: a privacy-minded collector often
> **redacts message bodies** (`input` / `user_message`). Content-based
> LLM-as-judge evaluators need that content. Either send a separate un-redacted
> pipeline branch to the eval backends only, or rely on structural
> (tool-trajectory) metrics. The collector manifest documents both paths.

---

## Repository layout

```
manifests/
  00-namespace/      agent-evals namespace
  01-phoenix/        Arize Phoenix self-hosted (UI :6006 + OTLP :6006/:4317)
  02-collector/      OpenTelemetry Collector with 3-way trace fan-out
  03-agentevals/     agentevals live receiver + UI, and the offline CI-gate Job
  04-crews/          how to deploy the Goose + CrewAI BMAD crews and wire their OTLP
eval-sets/           golden eval set(s) scored by agentevals
docs/                cluster prereqs + full tutorial
.github/workflows/   agentevals CI gate
```

## License

Apache-2.0. See [`LICENSE`](LICENSE).
