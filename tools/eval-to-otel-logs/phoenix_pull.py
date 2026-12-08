#!/usr/bin/env python3
"""
phoenix_pull.py — the *online* half of the eval-score bridge.

WHY THIS EXISTS
---------------
`emit_evals.py` (the offline half) reads **agentevals** JSON and re-emits each
score as a `gen_ai.evaluation.result` OTel log event. That path is CrewAI only —
agentevals needs a recorded trace / golden eval-set, and **Goose has no offline
eval format**. Goose is evaluated *online* instead: its live `goose-*` spans are
scored in Phoenix (LLM-as-judge), and the verdicts land as Phoenix **span
annotations** — which, like agentevals JSON, do not auto-push to any backend.

This tool closes that gap for the online path. It READS the eval verdicts back
out of Phoenix over the **Phoenix REST API** (not `px.Client` — the REST surface
is the stable, dependency-light contract) and re-emits each annotation through
**the same ISI-8168 emitter** (`emit_evals.emit_otlp`) as the *same*
`gen_ai.evaluation.result` OTel log event CrewAI produces offline. That is how
Goose joins CrewAI on one eval schema in Grail.

    Phoenix annotations ──REST read──▶ phoenix_pull ──emit_otlp──▶ collector ──▶ vendor
                                         (same event.name, same fields)

PHOENIX REST CONTRACT (verified live on Phoenix 20.19 / API v1)
    GET /v1/projects
        -> {"data":[{"name":"default","id":"UHJvamVjdDox"}, ...]}  (resolve a name)
    GET /v1/projects/{project}/spans?limit=&cursor=
        -> {"data":[{ "id": <phoenix-node-id>,
                      "context": {"trace_id": <hex>, "span_id": <hex>},
                      "name":..., "start_time":..., "attributes": {...} }],
            "next_cursor": <str|null>}            (newest-first; paginate on cursor)
    GET /v1/projects/{project}/span_annotations?span_ids=<id>&span_ids=<id>...
        -> {"data":[{ "name":"hallucination", "annotator_kind":"LLM",
                      "result": {"label":..,"score":..,"explanation":..},
                      "span_id": <hex>, ... }], "next_cursor": <str|null>}
        NB: span_ids must be *repeated* query params, one per id. A single
        comma-joined value ("span_ids=a,b") is read as one id "a,b" that matches
        no span -> HTTP 404. (verified live on 20.19)

SPAN-ID FORM — the thing the plan said to "nail at impl" (verified live):
    span_annotations wants the **OpenTelemetry hex span id** (`context.span_id`,
    e.g. "4bbd34d5dbe5db8e"), NOT the Phoenix base64 node id (`span["id"]`,
    e.g. "U3Bhbjo1MTYzNTQ5"). The base64 form returns 404.
    - no span_ids / identifier        -> HTTP 422
    - span_ids that match no span      -> HTTP 404 "None of the supplied span_ids exist"
    - a real span with zero annotations -> HTTP 200 with {"data": []}
    So 404 means "wrong id form / span not ingested", 200+empty means "span is
    there, just not scored yet" — this tool treats both as "no annotations".

GOOSE IS ONLINE ONLY
    Pass --service-glob 'goose-*' to keep only Goose's spans. Goose emits no
    message bodies (verified live), so its online scores are structural — but
    they ride the exact same event + schema, which is the whole point.

USAGE
    export PHOENIX_ENDPOINT="http://phoenix.agent-evals.svc.cluster.local:6006"
    export OTEL_EXPORTER_OTLP_ENDPOINT="http://otel-gateway-collector.observability.svc.cluster.local:4318"
    python3 phoenix_pull.py --service-glob 'goose-*'            # Goose online evals -> Grail
    python3 phoenix_pull.py --dry-run                           # print, do not send
    python3 phoenix_pull.py --lookback-minutes 180 --crew goose # wider window, force crew label
"""
import argparse
import fnmatch
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Reuse the ISI-8168 emitter verbatim: same OTLP/HTTP logs transport, same
# one-LoggerProvider-per-service.name, same gen_ai.evaluation.result event.
from emit_evals import (
    EVENT_NAME,
    SCORING_FORMAT,
    emit_otlp,
    parse_ts_nanos,
    resolve_endpoint,
)

PHOENIX_ENDPOINT = os.getenv(
    "PHOENIX_ENDPOINT", "http://phoenix.agent-evals.svc.cluster.local:6006"
)
PHOENIX_PROJECT = os.getenv("PHOENIX_PROJECT", "default")

# Phoenix exposes resource/service + role under whichever of these the source
# crew used. We read the first that is present (collector may normalize either).
SERVICE_NAME_KEYS = [
    "service.name",
    "resource.service.name",
    "openinference.resource.attributes.service.name",
]
AGENT_NAME_KEYS = [
    "gen_ai.agent.name",
    "openinference.agent.name",
    "ksquad.agent.name",
    "agent.name",
]
# Map the three tutorial evals to their category; anything else is "custom".
EVAL_TYPE_BY_NAME = {
    "tool_call_accuracy": "structural",
    "tool_trajectory": "structural",
    "hallucination": "content",
    "goal_completion": "content",
}


# Phoenix's span_annotations GET is multi-second on a large span table; 30s
# ReadTimeouts and crashes the run once the query actually hits annotations
# (rather than 404-ing instantly on the old comma-joined id form).
HTTP_TIMEOUT = float(os.getenv("PHOENIX_HTTP_TIMEOUT", "120"))


def _get(url):
    """GET url -> (status, parsed-json-or-text). Never raises on 4xx."""
    import json

    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


def resolve_project(base, project):
    """Return a REST path-safe project identifier. Prefer the given name as-is;
    fall back to the base64 node id only if the name is not in /v1/projects."""
    status, body = _get(f"{base}/v1/projects")
    if status == 200 and isinstance(body, dict):
        for p in body.get("data", []):
            if p.get("name") == project:
                return project  # name is a valid {project_identifier}
    return project  # trust the caller (name or id both accepted by the API)


def pull_spans(base, project, cutoff, max_spans):
    """Paginate /spans newest-first; stop at the time cutoff or max_spans."""
    spans = []
    cursor = None
    pquoted = urllib.parse.quote(project, safe="")
    while len(spans) < max_spans:
        q = {"limit": min(1000, max_spans - len(spans))}
        if cursor:
            q["cursor"] = cursor
        url = f"{base}/v1/projects/{pquoted}/spans?" + urllib.parse.urlencode(q)
        status, body = _get(url)
        if status != 200 or not isinstance(body, dict):
            print(f"[phoenix-pull] GET spans -> HTTP {status}: {body}", file=sys.stderr)
            break
        batch = body.get("data", [])
        if not batch:
            break
        stop = False
        for s in batch:
            if _span_start(s) < cutoff:
                stop = True  # newest-first: everything after this is older too
                break
            spans.append(s)
        cursor = body.get("next_cursor")
        if stop or not cursor:
            break
    return spans


def _span_start(s):
    ts = s.get("start_time")
    if not ts:
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _first_attr(attrs, keys):
    for k in keys:
        v = attrs.get(k)
        if v not in (None, ""):
            return str(v)
    return None


def crew_for(service_name, override):
    """Logical crew label the dashboard splits on (gen_ai.crew)."""
    if override:
        return override
    if not service_name:
        return None
    s = service_name.lower()
    if s.startswith("goose"):
        return "goose"
    if "crewai" in s or s == "bmad-crew":
        return "crewai-bmad"
    return service_name


def pull_annotations(base, project, span_ids, batch=25):
    """GET span_annotations for hex span ids, batched. 404/empty -> no rows.

    batch is kept small (25): the annotations endpoint is slow on a large span
    table, and a 100-id query can exceed even a 120s timeout."""
    pquoted = urllib.parse.quote(project, safe="")
    out = []
    for i in range(0, len(span_ids), batch):
        chunk = span_ids[i : i + batch]
        cursor = None
        while True:
            # span_ids must be REPEATED params (?span_ids=a&span_ids=b), not a
            # comma-joined value — Phoenix 20.19 reads "a,b" as one id -> 404.
            q = {"span_ids": chunk, "limit": 1000}
            if cursor:
                q["cursor"] = cursor
            url = f"{base}/v1/projects/{pquoted}/span_annotations?" + urllib.parse.urlencode(q, doseq=True)
            status, body = _get(url)
            if status == 404:
                break  # none of this chunk's spans exist (wrong id form / not ingested)
            if status != 200 or not isinstance(body, dict):
                print(f"[phoenix-pull] GET annotations -> HTTP {status}: {body}", file=sys.stderr)
                break
            out.extend(body.get("data", []))
            cursor = body.get("next_cursor")
            if not cursor:
                break
    return out


def annotation_to_record(ann, span_meta, crew_override):
    """One Phoenix annotation -> the (service, ts, body, attrs) tuple emit_otlp
    consumes. Same schema the offline agentevals path emits."""
    span_id = ann.get("span_id")
    meta = span_meta.get(span_id, {})
    service_name = meta.get("service_name") or "unknown"
    result = ann.get("result") or {}
    score = result.get("score")
    label = result.get("label")
    annotator = ann.get("annotator_kind", "LLM")
    method = {"LLM": "llm_as_judge", "CODE": "code", "HUMAN": "human"}.get(
        annotator, "llm_as_judge"
    )
    name = ann.get("name", "unknown")

    attrs = {
        "event.name": EVENT_NAME,
        "event.provider": "phoenix",
        "gen_ai.evaluation.name": name,
        "gen_ai.evaluation.type": EVAL_TYPE_BY_NAME.get(name, "custom"),
        "gen_ai.evaluation.method": method,
        "gen_ai.evaluation.scoring_format": SCORING_FORMAT,
        "gen_ai.evaluation.score.label": label,
        "gen_ai.evaluation.source": "phoenix-online",
        "gen_ai.annotator.kind": annotator,
        "gen_ai.crew": crew_for(service_name, crew_override),
        # The online path has a far tighter join than service.name alone: the
        # annotation carries the exact runtime span it scored. Keep both ids so
        # the eval event links straight to that span/trace in the backend.
        "gen_ai.span.id": span_id,
        "gen_ai.trace.id": meta.get("trace_id"),
        "gen_ai.agent.name": meta.get("agent_name"),
        "phoenix.project": meta.get("project"),
        "phoenix.annotation.id": ann.get("id"),
    }
    if score is not None:
        try:
            attrs["gen_ai.evaluation.score.value"] = round(float(score), 4)
        except (TypeError, ValueError):
            pass
    if result.get("explanation"):
        attrs["gen_ai.evaluation.explanation"] = result["explanation"]
    attrs = {k: v for k, v in attrs.items() if v is not None}

    ts_nanos = parse_ts_nanos(ann.get("updated_at") or meta.get("start_time"))
    score_str = attrs.get("gen_ai.evaluation.score.value", label)
    body = f"{name}={score_str} ({label})"
    return service_name, ts_nanos, body, attrs


def main():
    ap = argparse.ArgumentParser(
        description="Read Phoenix span annotations over REST and re-emit them as "
        "gen_ai.evaluation.result OTel log events (the online eval path)."
    )
    ap.add_argument("--project", default=PHOENIX_PROJECT, help="Phoenix project name/id")
    ap.add_argument("--phoenix-endpoint", default=PHOENIX_ENDPOINT, help="Phoenix base URL")
    ap.add_argument("--lookback-minutes", type=int, default=int(os.getenv("LOOKBACK_MINUTES", "60")))
    ap.add_argument("--max-spans", type=int, default=5000, help="cap spans scanned")
    ap.add_argument("--service-glob", default=None,
                    help="keep only spans whose service.name matches this glob, e.g. 'goose-*'")
    ap.add_argument("--crew", default=None,
                    help="force the gen_ai.crew label (else derived from service.name)")
    ap.add_argument("--dry-run", action="store_true", help="print log events, do not send")
    args = ap.parse_args()

    base = args.phoenix_endpoint.rstrip("/")
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=args.lookback_minutes)
    project = resolve_project(base, args.project)
    print(f"[phoenix-pull] Phoenix={base} project={project} "
          f"lookback={args.lookback_minutes}m service-glob={args.service_glob or '*'}",
          file=sys.stderr)

    spans = pull_spans(base, project, cutoff, args.max_spans)
    print(f"[phoenix-pull] {len(spans)} spans in window", file=sys.stderr)
    if not spans:
        return 0

    # Build span_id (hex) -> metadata, applying the service-glob filter here so we
    # only ask for annotations on the spans we actually care about.
    span_meta = {}
    skipped_no_svc = 0
    for s in spans:
        ctx = s.get("context") or {}
        span_id = ctx.get("span_id")
        if not span_id:
            continue
        attrs = s.get("attributes") or {}
        service_name = _first_attr(attrs, SERVICE_NAME_KEYS)
        if args.service_glob:
            if not service_name:
                skipped_no_svc += 1
                continue
            if not fnmatch.fnmatch(service_name, args.service_glob):
                continue
        span_meta[span_id] = {
            "service_name": service_name,
            "trace_id": ctx.get("trace_id"),
            "agent_name": _first_attr(attrs, AGENT_NAME_KEYS),
            "start_time": s.get("start_time"),
            "project": project,
        }
    if args.service_glob and skipped_no_svc:
        print(f"[phoenix-pull] note: {skipped_no_svc} spans had no resolvable "
              f"service.name attribute and were skipped by --service-glob",
              file=sys.stderr)
    if not span_meta:
        print("[phoenix-pull] no spans matched the filter — nothing to pull", file=sys.stderr)
        return 0

    annotations = pull_annotations(base, project, list(span_meta.keys()))
    print(f"[phoenix-pull] {len(annotations)} annotations across "
          f"{len(span_meta)} spans", file=sys.stderr)
    if not annotations:
        return 0

    records = [annotation_to_record(a, span_meta, args.crew) for a in annotations]

    if args.dry_run:
        import json
        for service_name, ts_nanos, body, attrs in records:
            print(json.dumps({"service.name": service_name, "timeUnixNano": ts_nanos,
                              "body": body, "attributes": attrs}))
        print(f"\n[dry-run] {len(records)} OTel log events would be sent", file=sys.stderr)
        return 0

    endpoint = resolve_endpoint()
    if not endpoint:
        print("set OTEL_EXPORTER_OTLP_ENDPOINT (base, /v1/logs appended) or "
              "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT (full URL)", file=sys.stderr)
        return 2

    sent = emit_otlp(records, endpoint)
    print(f"emitted {sent}/{len(records)} Phoenix eval log events -> {endpoint}")
    return 0 if sent == len(records) else 3


if __name__ == "__main__":
    sys.exit(main())
