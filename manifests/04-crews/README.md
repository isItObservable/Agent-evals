# Deploy the two BMAD agent crews

This episode evaluates **two existing, OTel-instrumented BMAD crews**. Both expose
the same five BMAD roles (analyst, pm, architect, developer, qa), so the *same*
golden eval set scores both — that is the payoff of standardizing on
OpenInference / `gen_ai.*` semantic conventions.

Both crews export OTLP to the gateway collector Service you deployed in
`manifests/02-collector/` — e.g.
`http://otel-gateway-collector.observability.svc.cluster.local:4318` — which then
fans the traces out to Dynatrace **and** the eval backends.

---

## 1. Goose BMAD crew

Source + manifests: **https://github.com/isItObservable/Goose** (see its `k8s/`
and `recipes/bmad`). The crew runs as a single Deployment and emits Goose spans
(`reply` → `stream_response_from_provider` → `dispatch_tool_call`). Per-role
telemetry is split via the `gen_ai.agent.name` attribute.

Key env (set on the Goose Deployment):

```yaml
env:
  - name: OTEL_EXPORTER_OTLP_ENDPOINT
    value: "http://otel-gateway-collector.observability.svc.cluster.local:4318"
  - name: OTEL_EXPORTER_OTLP_PROTOCOL
    value: "http/protobuf"
  - name: OTEL_SERVICE_NAME
    value: "goose"
```

## 2. CrewAI BMAD crew

Source + manifests: **https://github.com/isItObservable/CrewAI** (see its `k8s/`).
Published image: `ghcr.io/isitobservable/bmad-crew:1.0.0` (public). The server is
`uvicorn bmad_crew.server:app` on `:8000` with `/healthz`, `/kickoff`,
`/kickoff/async`, `/stream/{run_id}`, `/run/{run_id}/result`.

Deploy:

```bash
kubectl create namespace bmad-crew
# ConfigMap carries MODEL / OLLAMA_BASE_URL / OTEL_* and the live-editable
# agents.yaml + tasks.yaml; Secret carries any API keys (none needed for Ollama).
kubectl -n bmad-crew apply -f <CrewAI-repo>/k8s/configmap.yaml
kubectl -n bmad-crew apply -f <CrewAI-repo>/k8s/service.yaml
kubectl -n bmad-crew apply -f <CrewAI-repo>/k8s/deployment.yaml
kubectl -n bmad-crew apply -f <CrewAI-repo>/k8s/hpa.yaml
```

Crew config highlights (ConfigMap):

```yaml
MODEL: "ollama/qwen3.6"
OLLAMA_BASE_URL: "http://<your-ollama-host>:11434"
OTEL_EXPORTER_OTLP_ENDPOINT: "http://otel-gateway-collector.observability.svc.cluster.local:4318"
OTEL_SERVICE_NAME: "bmad-crew"
CREWAI_INSTRUMENTATION: "openlit"   # openlit | openllmetry | native
CREWAI_DISABLE_TELEMETRY: "true"    # kill CrewAI's own anonymous analytics
BMAD_HUMAN_IN_LOOP: "false"         # fully automated server mode
```

Kick off a run (produces eval-able traces):

```bash
curl -s -X POST http://<bmad-crew-svc>/kickoff/async \
  -H 'Content-Type: application/json' \
  -d '{"project":"Observability Status Page","brief":"A minimal web status page ...","hierarchical":false}'
# -> {"run_id":"..."}  then GET /run/{run_id}/result
```

> ⚠️ **PVC footgun:** the crew's memory volume is `ReadWriteOnce`. With
> `replicas >= 2` on a multi-node cluster the pods may land on different nodes and
> the second pod will fail to mount. Use a single node pool for the crew, set
> `replicas: 1`, or switch the PVC to a RWX storage class.

---

## Instrumentation glue — OpenInference

Both crews ultimately emit OpenTelemetry spans carrying GenAI attributes
(`gen_ai.*`) and/or OpenInference attributes (`llm.*`, `openinference.span.kind`).
The collector's `transform/genai-normalize` processor
(`manifests/02-collector/`) reconciles the two so every downstream backend —
Dynatrace, Phoenix, agentevals — sees a uniform schema.
