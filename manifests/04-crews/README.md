# Deploy the two BMAD agent crews

This episode evaluates **two OTel-instrumented BMAD crews**. Both expose the same
BMAD roles (analyst, pm, architect, developer, qa), so the *same* golden eval set
scores both — that is the payoff of standardizing on OpenInference / `gen_ai.*`
semantic conventions.

Everything you need is **vendored right here** — no hopping between repos, no
reassembling from other episodes. `kubectl apply` the directory for the crew you
want and you are done.

Both crews export OTLP to the gateway collector you deployed in
`manifests/02-collector/` —
`http://otel-gateway-collector.observability.svc.cluster.local:4318` — which then
fans traces out to Dynatrace **and** the eval backends.

> **Local models by design.** Both crews run against **your own Ollama** instance —
> no cloud LLM key required. You set the endpoint in exactly **one place** per crew
> (below). Pull the model first on your Ollama host, e.g. `ollama pull qwen3`.

> **Build the demo app.** The copy-paste prompts that drive each crew to build the
> teleprompter's status-page app (worded to pass the offline eval gate) live in
> [`PROMPTS.md`](PROMPTS.md).

---

## ⚙️ The one knob to change — point each crew at YOUR Ollama

| Crew | File | Field to edit |
|------|------|---------------|
| **CrewAI** | [`crewai/10-configmap.yaml`](crewai/10-configmap.yaml) | `data.OLLAMA_BASE_URL` (and `data.MODEL` for the model tag) |
| **Goose**  | [`goose/30-secret.example.yaml`](goose/30-secret.example.yaml) | `stringData.OLLAMA_BASE_URL` (and `stringData.OLLAMA_MODEL`) |

Both default to a clearly-marked placeholder `http://<YOUR-OLLAMA-HOST>:11434`.
Replace it with a URL your pods can reach, for example:

```yaml
# same cluster (Ollama running in-cluster):
OLLAMA_BASE_URL: "http://ollama.ollama.svc.cluster.local:11434"
# a host / workstation on your LAN:
OLLAMA_BASE_URL: "http://192.0.2.10:11434"   # <- your Ollama host IP/DNS
```

If you forget this step the crew pods start but every LLM call fails with a
connection error to `<YOUR-OLLAMA-HOST>` — that is the reminder.

---

## 1. CrewAI BMAD crew

A single FastAPI server (`uvicorn bmad_crew.server:app` on `:8000`, image
`ghcr.io/isitobservable/bmad-crew:1.0.0`, public) that runs the full
analyst → pm → ux → po → architect → sm → dev → qa pipeline per request. Agent
and task definitions live in the ConfigMap so you can retune roles without
rebuilding the image (`kubectl rollout restart deployment/bmad-crew -n bmad-crew`).

```bash
# Edit crewai/10-configmap.yaml -> OLLAMA_BASE_URL first (see knob table above).
kubectl apply -f crewai/00-namespace.yaml
kubectl apply -f crewai/10-configmap.yaml
cp crewai/20-secret.example.yaml crewai/20-secret.yaml   # optional keys; Ollama needs none
kubectl apply -f crewai/20-secret.yaml
kubectl apply -f crewai/30-pvc.yaml
kubectl apply -f crewai/40-deployment.yaml
kubectl apply -f crewai/50-service.yaml
kubectl apply -f crewai/60-hpa.yaml        # optional
```

Kick off a run (produces eval-able traces):

```bash
kubectl -n bmad-crew port-forward svc/bmad-crew 8080:80 &
curl -s -X POST http://localhost:8080/kickoff/async \
  -H 'Content-Type: application/json' \
  -d '{"project":"Observability Status Page","brief":"A minimal web status page ...","hierarchical":false}'
# -> {"run_id":"..."}  then GET /run/{run_id}/result
```

> ⚠️ **PVC footgun:** the crew's memory volume is `ReadWriteOnce`. With
> `replicas >= 2` on a multi-node cluster the pods may land on different nodes and
> the second pod fails to mount. Use a single node pool, set `replicas: 1`, or use
> a RWX storage class. The shipped `60-hpa.yaml` is optional and illustrative — the
> real bottleneck is the LLM backend, not pod CPU.

Secrets are **never** committed. `crewai/20-secret.example.yaml` ships with empty
placeholders; local Ollama needs no key at all.

## 2. Goose BMAD crew (ACP, per-role)

Five `goose serve` (ACP) Deployments — conductor, planner, researcher, executor,
reviewer (image `ghcr.io/aaif-goose/goose:latest`). The conductor dispatches to
the other roles at their in-cluster Service DNS; **each role sets its own
`OTEL_SERVICE_NAME`** (`goose-planner`, `goose-executor`, …) so per-role spans are
distinguishable in exactly the way the eval set needs. Role recipes are baked into
the `goose-recipes` ConfigMap — no generation script required.

```bash
# Edit goose/30-secret.example.yaml -> OLLAMA_BASE_URL first, then:
kubectl apply -f goose/00-namespace.yaml
kubectl apply -f goose/10-goose-config.configmap.yaml
kubectl apply -f goose/20-goose-recipes.configmap.yaml
cp goose/30-secret.example.yaml goose/30-secret.yaml   # fill OLLAMA_* + GOOSE_SERVER_SECRET_KEY
kubectl apply -f goose/30-secret.yaml
kubectl apply -f goose/40-bmad-conductor.yaml
kubectl apply -f goose/41-bmad-planner.yaml
kubectl apply -f goose/42-bmad-researcher.yaml
kubectl apply -f goose/43-bmad-executor.yaml
kubectl apply -f goose/44-bmad-reviewer.yaml
```

> **Trace note:** goose v1.52.0 does not yet forward `traceparent` across the ACP
> hop, so each role is its own trace. Per-role telemetry is still clean because
> every role carries a distinct `service.name` / `OTEL_SERVICE_NAME`.
>
> The canonical upstream for the Goose crew (recipes, MCP wiring, deploy scripts)
> is **https://github.com/isItObservable/Goose** (`k8s/goose/`); the manifests here
> are a self-contained, de-duplicated snapshot for this tutorial.

---

## Instrumentation glue — OpenInference

Both crews ultimately emit OpenTelemetry spans carrying GenAI attributes
(`gen_ai.*`) and/or OpenInference attributes (`llm.*`, `openinference.span.kind`).
The collector's `transform/genai-normalize` processor (`manifests/02-collector/`)
reconciles the two so every downstream backend — Dynatrace, Phoenix, agentevals —
sees a uniform schema and the one golden eval set scores both crews.
