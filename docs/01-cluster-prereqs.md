# 1. Cluster prerequisites

The tutorial assumes a Kubernetes cluster (1.28+) with the two operators below
and an OTLP pipeline to Grail. Any CNCF-conformant cluster works.

## 1.1 Dynatrace Operator

Install the Dynatrace Operator and a `DynaKube` for your tenant. The quickest
path (Helm):

```bash
helm install dynatrace-operator oci://public.ecr.aws/dynatrace/dynatrace-operator \
  --create-namespace --namespace dynatrace --atomic

kubectl apply -n dynatrace -f - <<'EOF'
apiVersion: dynatrace.com/v1beta3
kind: DynaKube
metadata:
  name: agent-evals-demo
  namespace: dynatrace
spec:
  apiUrl: https://YOUR_TENANT.live.dynatrace.com/api
  # tokens come from a secret named like the DynaKube (apiToken + dataIngestToken)
  activeGate:
    capabilities: ["routing", "kubernetes-monitoring", "dynatrace-api"]
EOF
```

You will also need an **OTLP ingest token** (scope: `openTelemetryTrace.ingest`,
`metrics.ingest`, `logs.ingest`). Store it for the collector:

```bash
kubectl -n observability create secret generic dynatrace-otlp \
  --from-literal=authorization="Api-Token dt0c01.XXXXXXXX.YYYYYYYY"
```

## 1.2 OpenTelemetry Operator

The collector in `manifests/02-collector/` is an `OpenTelemetryCollector` custom
resource, so the operator must be installed first. It depends on cert-manager.

```bash
# cert-manager (operator webhook dependency)
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/latest/download/cert-manager.yaml
kubectl -n cert-manager rollout status deploy/cert-manager-webhook

# OpenTelemetry Operator
kubectl apply -f https://github.com/open-telemetry/opentelemetry-operator/releases/latest/download/opentelemetry-operator.yaml
kubectl -n opentelemetry-operator-system rollout status deploy/opentelemetry-operator-controller-manager
```

## 1.3 What the collector collects

The gateway collector ingests **logs, traces, and metrics** over OTLP
(gRPC :4317 / HTTP :4318) and forwards:

- **logs**  → Dynatrace (Grail)
- **metrics** → Dynatrace (Grail), after `cumulativetodelta`
- **traces** → Dynatrace **and** Arize Phoenix **and** agentevals (fan-out)

The crews point their `OTEL_EXPORTER_OTLP_ENDPOINT` at this collector's Service,
e.g. `http://otel-gateway-collector.observability.svc.cluster.local:4318`.

## 1.4 Storage

Phoenix (SQLite demo) and the CrewAI crew memory each need a small
`ReadWriteOnce` PVC. The manifests default to `storageClassName: local-path`
(Rancher local-path provisioner) — change it to whatever your cluster provides.
For production Phoenix, drop the PVC and point `PHOENIX_SQL_DATABASE_URL` at
PostgreSQL instead.
