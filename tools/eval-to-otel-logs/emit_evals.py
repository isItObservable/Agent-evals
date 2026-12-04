#!/usr/bin/env python3
"""
emit_evals.py — the eval-score bridge for the agent-evals episode.

WHY THIS EXISTS
---------------
agentevals (offline/CI) computes evaluation scores, but it does not forward
those scores to any observability backend. The crews' runtime traces fan out to
the vendor at the collector, so Grail already has *how the crew ran* (latency,
tool calls, tokens, errors) — but not *how well it ran* (did it follow the
expected trajectory, was the answer correct, did it hallucinate).

This tool closes that gap, vendor-neutrally. It reads an eval-results document
(the shape emitted by `agentevals run ... --output json`) and re-emits each
evaluator score as an **OpenTelemetry log event** that follows the OTel GenAI
events semantic convention:

    event.name == "gen_ai.evaluation.result"

It ships the log events over **OTLP/HTTP logs** to the gateway collector
(`${OTEL_EXPORTER_OTLP_ENDPOINT}/v1/logs`). The collector already has a logs
pipeline (manifests/02-collector/otel-collector-fanout.yaml: OTLP :4318 ->
otlphttp/vendor), so the eval log events land in Grail alongside the crews'
runtime spans with no DT-specific ingest API and no bizevents.ingest token.

"Instrument once, export everywhere": emitting OTel log events instead of a
Dynatrace bizevent keeps the bridge vendor-neutral. Any OTLP logs backend can
consume them. (Dynatrace's built-in *AI Evaluations and LLM-as-judge* app reads
Grail *bizevents*, not log events — see README for the OPTIONAL OpenPipeline
rule that reclassifies this log event into a bizevent if you want that app too.)

This offline emitter feeds from **agentevals** JSON (CrewAI only). Goose is
online-only (it has no offline eval format); its eval scores reach Grail via the
online Phoenix path — see ISI-8169 / TUTORIAL §6.

FIELD MAPPING (eval result -> gen_ai.evaluation.result log event)
    (log event name)      -> event.name = "gen_ai.evaluation.result"
    crew runtime service  -> service.name   (RESOURCE attr; joins evals to spans)
    evaluator name        -> gen_ai.evaluation.name
    evaluator category    -> gen_ai.evaluation.type   (ready_made|custom|drift)
    score (0..1)          -> gen_ai.evaluation.score.value
    pass/fail label       -> gen_ai.evaluation.score.label  ("pass"|"fail")
    scoring format        -> gen_ai.evaluation.scoring_format ("score_0_to_1")
    method                -> gen_ai.evaluation.method
    logical crew          -> gen_ai.crew       (readable crew split in tiles)
    agent/role            -> gen_ai.agent.name (per-role breakdown)
    run id                -> gen_ai.evaluation.run_id
    judge provider/model  -> gen_ai.provider.name / gen_ai.request.model

The DT-only keys of the old bizevent bridge are gone: `dt.service.name` ->
`service.name` (a standard resource attribute, so the eval log records attribute
to the same service as the runtime spans), `dt.eval.run_id` ->
`gen_ai.evaluation.run_id`, and `event.type` -> `event.name`.

USAGE
    export OTEL_EXPORTER_OTLP_ENDPOINT="http://otel-gateway-collector.observability.svc.cluster.local:4318"
    # optional: OTEL_EXPORTER_OTLP_LOGS_ENDPOINT (full URL incl. /v1/logs) overrides the above
    # optional: OTEL_EXPORTER_OTLP_HEADERS="api-token=..."  (collector in-cluster needs none)
    python3 emit_evals.py results.json              # emit
    python3 emit_evals.py results.json --dry-run    # print, do not send

The CI gate (.github/workflows/agentevals-ci.yml) can pipe `agentevals run`
output straight into this tool so every CI eval run shows up in Grail.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

EVENT_NAME = "gen_ai.evaluation.result"
SCORING_FORMAT = "score_0_to_1"


def label_for(score, threshold):
    """pass when the score meets the eval-set threshold, else fail."""
    try:
        return "pass" if float(score) >= float(threshold) else "fail"
    except (TypeError, ValueError):
        return "fail"


def parse_ts_nanos(ts):
    """ISO-8601 timestamp -> epoch nanoseconds; None -> now."""
    if not ts:
        dt = datetime.now(timezone.utc)
    else:
        # accept trailing Z and fractional seconds
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000_000)


def result_to_attrs(run, r):
    """Map one evaluator result (within a run) to log-event attributes.

    service.name is handled at the resource level (see group_by_service), so it
    is NOT returned here.
    """
    judge = run.get("judge") or {}
    score = r.get("score")
    threshold = r.get("threshold", 0.5)
    attrs = {
        "event.name": EVENT_NAME,
        "event.provider": "agent-evals",
        "gen_ai.evaluation.name": r["evaluator"],
        "gen_ai.evaluation.type": r.get("type", "custom"),
        "gen_ai.evaluation.scoring_format": SCORING_FORMAT,
        "gen_ai.evaluation.score.value": round(float(score), 4),
        "gen_ai.evaluation.score.label": r.get("label") or label_for(score, threshold),
        "gen_ai.evaluation.threshold": threshold,
        "gen_ai.crew": run.get("crew", run["service_name"]),
        "gen_ai.evaluation.run_id": run["run_id"],
        "eval.set": run.get("eval_set"),
        "eval.case.id": r.get("case_id"),
    }
    if r.get("method"):
        attrs["gen_ai.evaluation.method"] = r["method"]
    if r.get("agent"):
        attrs["gen_ai.agent.name"] = r["agent"]
    # Only LLM-as-judge evaluators carry a judge identity; structural evaluators
    # (exact-match trajectory, string response-match) have no model behind them.
    if r.get("method") == "llm_as_judge":
        if judge.get("provider"):
            attrs["gen_ai.provider.name"] = judge["provider"]
        if judge.get("model"):
            attrs["gen_ai.request.model"] = judge["model"]
    # drop null keys so the backend doesn't index empty attributes
    return {k: v for k, v in attrs.items() if v is not None}


def iter_records(doc):
    """A results doc is either one run object or a list / {"runs": [...]}.

    Yields (service_name, timestamp_nanos, body, attrs) tuples.
    """
    runs = doc if isinstance(doc, list) else doc.get("runs", [doc])
    for run in runs:
        ts_nanos = parse_ts_nanos(run.get("timestamp"))
        for r in run.get("results", []):
            attrs = result_to_attrs(run, r)
            body = "{name}={value} ({label})".format(
                name=attrs["gen_ai.evaluation.name"],
                value=attrs["gen_ai.evaluation.score.value"],
                label=attrs["gen_ai.evaluation.score.label"],
            )
            yield run["service_name"], ts_nanos, body, attrs


def emit_otlp(records, endpoint):
    """Emit log events over OTLP/HTTP, one LoggerProvider per service.name so the
    eval records attribute to the same service as that crew's runtime spans."""
    from collections import defaultdict

    from opentelemetry._logs import SeverityNumber
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    by_service = defaultdict(list)
    for service_name, ts_nanos, body, attrs in records:
        by_service[service_name].append((ts_nanos, body, attrs))

    sent = 0
    for service_name, items in by_service.items():
        resource = Resource.create({"service.name": service_name})
        provider = LoggerProvider(resource=resource)
        exporter = OTLPLogExporter(endpoint=endpoint)
        provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        logger = provider.get_logger("agent-evals-bridge")
        for ts_nanos, body, attrs in items:
            base = dict(
                timestamp=ts_nanos,
                observed_timestamp=ts_nanos,
                severity_number=SeverityNumber.INFO,
                severity_text="INFO",
                body=body,
                attributes=attrs,
            )
            # Prefer the native log-event name (OTel GenAI events semconv). The
            # same value is also carried in the `event.name` attribute so the
            # backend surfaces it as a field regardless of how it maps EventName.
            try:
                logger.emit(event_name=attrs["event.name"], **base)
            except TypeError:
                logger.emit(**base)
            sent += 1
        provider.force_flush()
        provider.shutdown()
    return sent


def resolve_endpoint():
    """Full OTLP logs URL. Prefer the logs-specific env var; else append /v1/logs
    to the base OTLP endpoint (the OTLP spec's own convention)."""
    logs_url = os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
    if logs_url:
        return logs_url
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not base:
        return None
    return base.rstrip("/") + "/v1/logs"


def main():
    ap = argparse.ArgumentParser(
        description="Emit eval scores to an OTLP backend as gen_ai.evaluation.result log events")
    ap.add_argument("results", help="eval-results JSON (agentevals export shape)")
    ap.add_argument("--dry-run", action="store_true", help="print log events, do not send")
    args = ap.parse_args()

    with open(args.results) as f:
        doc = json.load(f)

    records = list(iter_records(doc))
    if not records:
        print("no evaluator results found in input", file=sys.stderr)
        return 1

    if args.dry_run:
        for service_name, ts_nanos, body, attrs in records:
            print(json.dumps({"service.name": service_name, "timeUnixNano": ts_nanos,
                              "body": body, "attributes": attrs}))
        print(f"\n[dry-run] {len(records)} OTel log events would be sent", file=sys.stderr)
        return 0

    endpoint = resolve_endpoint()
    if not endpoint:
        print("set OTEL_EXPORTER_OTLP_ENDPOINT (base, /v1/logs is appended) or "
              "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT (full URL)", file=sys.stderr)
        return 2

    sent = emit_otlp(records, endpoint)
    print(f"emitted {sent}/{len(records)} eval log events -> {endpoint}")
    return 0 if sent == len(records) else 3


if __name__ == "__main__":
    sys.exit(main())
