#!/usr/bin/env python3
"""
Run the three online evaluations against the crew spans stored in Phoenix and
write each verdict back as a Phoenix span annotation.

REST-FIRST (no arize-phoenix install)
-------------------------------------
This runner talks to Phoenix over the **Phoenix REST API** end to end — read
spans, write annotations — and calls the judge over the **OpenAI-compatible
chat API**. It deliberately does NOT import `arize-phoenix` / `px.Client` /
`arize-phoenix-evals`:

  * The deployed Phoenix is 20.19.0, and `arize-phoenix==20.19.0` requires
    `arize-phoenix-evals>=3.9.0` — a major API break from the 0.x
    `llm_classify` / `OpenAIModel` surface an earlier revision used. Pinning the
    client at all produced a `ResolutionImpossible` in the CronJob's pip step.
  * The read side already uses REST (see
    ../../tools/eval-to-otel-logs/phoenix_pull.py and TUTORIAL §6); doing the
    write side the same way kills the dependency hell and keeps the whole online
    path on one stable contract. Deps are just `requests` + `openai`.

It is designed to run as a Kubernetes CronJob (see
../../manifests/01-phoenix/phoenix-evaluators.yaml): every few minutes it pulls
the spans Phoenix ingested in the last LOOKBACK_MINUTES, runs the LLM-as-judge
rubrics in templates.py over the ones that carry model output, and POSTs the
scores back so they show up on the span's annotation panel in the Phoenix UI.

REST contract (Phoenix 20.19 / API v1):
  GET  /v1/projects                              -> resolve the project name -> identifier
  GET  /v1/projects/{project}/spans?limit=&cursor= -> spans (newest-first); each has
                                                     context.span_id (hex) + attributes
  POST /v1/span_annotations                      -> write {span_id, name, annotator_kind,
                                                     result:{label,score,explanation}}
  span_ids on annotations are the OTel hex context.span_id (NOT the base64 node id).

Judge model: by default we point the OpenAI-compatible client at the SAME keyless
in-cluster Ollama the crews use (OPENAI_BASE_URL=http://<ollama>:11434/v1,
JUDGE_MODEL=qwen3.6), so the demo needs no cloud API key. Swap JUDGE_MODEL /
OPENAI_BASE_URL / OPENAI_API_KEY to use any OpenAI-compatible judge.

Env knobs:
  PHOENIX_ENDPOINT   Phoenix base URL              (default http://phoenix.agent-evals.svc.cluster.local:6006)
  PHOENIX_PROJECT    Phoenix project name          (default "default")
  LOOKBACK_MINUTES   score spans newer than this   (default 15)
  OPENAI_BASE_URL    judge endpoint (OpenAI-compat) (default http://<ollama>:11434/v1 — EDIT)
  OPENAI_API_KEY     judge api key                 (default "ollama" — any non-empty string for Ollama)
  JUDGE_MODEL        judge model id                (default qwen3.6)
  MAX_SPANS          cap spans scored per pass      (default 200)
"""
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests
from openai import OpenAI

from templates import EVALUATIONS

PHOENIX_ENDPOINT = os.getenv(
    "PHOENIX_ENDPOINT", "http://phoenix.agent-evals.svc.cluster.local:6006"
).rstrip("/")
PHOENIX_PROJECT = os.getenv("PHOENIX_PROJECT", "default")
LOOKBACK_MINUTES = int(os.getenv("LOOKBACK_MINUTES", "15"))
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "qwen3.6")
MAX_SPANS = int(os.getenv("MAX_SPANS", "200"))

# Span attributes land under whichever of these the source crew used; we read
# the first present (the collector may normalize to gen_ai.* or OpenInference).
INPUT_KEYS = [
    "input.value",
    "gen_ai.input.messages",
    "llm.input_messages",
    "gen_ai.prompt",
]
OUTPUT_KEYS = [
    "output.value",
    "gen_ai.output.messages",
    "llm.output_messages",
    "gen_ai.completion",
]
TOOL_KEYS = [
    "llm.tools",
    "gen_ai.tool.name",
    "tool.name",
    "output.value",
]

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _first_attr(attrs, keys):
    """First non-empty attribute value among keys, as a string. Phoenix flattens
    span attributes to dotted keys ("attributes.input.value" in some exports,
    bare "input.value" in /v1/.../spans) — try both forms."""
    for k in keys:
        for cand in (k, f"attributes.{k}"):
            v = attrs.get(cand)
            if v not in (None, "") and str(v).strip():
                return str(v)
    return ""


def resolve_project(project):
    r = requests.get(f"{PHOENIX_ENDPOINT}/v1/projects", timeout=30)
    if r.ok:
        for p in r.json().get("data", []):
            if p.get("name") == project:
                return project  # name is a valid {project_identifier}
    return project


def pull_spans(project, cutoff, max_spans):
    """Paginate /spans newest-first; stop at the time cutoff or max_spans."""
    spans, cursor = [], None
    while len(spans) < max_spans:
        params = {"limit": min(1000, max_spans - len(spans))}
        if cursor:
            params["cursor"] = cursor
        r = requests.get(
            f"{PHOENIX_ENDPOINT}/v1/projects/{project}/spans", params=params, timeout=60
        )
        if not r.ok:
            print(f"[phoenix-evals] GET spans -> HTTP {r.status_code}: {r.text[:200]}",
                  file=sys.stderr)
            break
        body = r.json()
        batch = body.get("data", [])
        if not batch:
            break
        stop = False
        for s in batch:
            if _span_start(s) < cutoff:
                stop = True  # newest-first: the rest are older too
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


def prepare(span):
    """Flatten the span into the friendly fields the templates reference."""
    attrs = span.get("attributes") or {}
    inp = _first_attr(attrs, INPUT_KEYS)
    out = _first_attr(attrs, OUTPUT_KEYS)
    return {
        "input": inp,
        "output": out,
        "tool_calls": _first_attr(attrs, TOOL_KEYS),
        "goal": inp,  # the brief rides in the user turn
    }


def judge(client, prompt, rails):
    """Ask the judge for exactly one rail label + a one-line justification.
    Returns (label, explanation). Falls back to the negative rail if unparsable."""
    msg = (
        prompt.strip()
        + f"\n\nAnswer on two lines. Line 1: exactly one of these labels: "
        + ", ".join(rails)
        + ". Line 2: a one-sentence justification."
    )
    resp = client.chat.completions.create(
        model=JUDGE_MODEL,
        temperature=0.0,
        messages=[{"role": "user", "content": msg}],
    )
    text = _THINK.sub("", resp.choices[0].message.content or "").strip()
    lower = text.lower()
    # Prefer the earliest-appearing rail so "not incorrect, it's correct" still
    # resolves to the label the judge led with.
    hit = min(
        (rails_pos for rails_pos in ((lower.find(r), r) for r in rails) if rails_pos[0] >= 0),
        default=None,
    )
    label = hit[1] if hit else rails[-1]  # rails[-1] is the negative/score-0 label
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    explanation = ""
    for ln in lines:
        if ln.lower().strip(" .:-") not in rails:  # skip the bare-label line
            explanation = ln
            break
    if not explanation:
        explanation = text[:500] or "no justification returned"
    return label, explanation


def post_annotations(project, rows):
    """POST verdicts back as span annotations (batched)."""
    if not rows:
        return 0
    r = requests.post(
        f"{PHOENIX_ENDPOINT}/v1/span_annotations",
        params={"sync": "true"},
        json={"data": rows},
        timeout=60,
    )
    if not r.ok:
        print(f"[phoenix-evals] POST annotations -> HTTP {r.status_code}: {r.text[:300]}",
              file=sys.stderr)
        return 0
    return len(rows)


def main():
    judge_base = os.getenv("OPENAI_BASE_URL", "<set OPENAI_BASE_URL to your Ollama /v1 endpoint>")
    print(f"[phoenix-evals] Phoenix={PHOENIX_ENDPOINT} project={PHOENIX_PROJECT} "
          f"judge={JUDGE_MODEL} @ {judge_base} lookback={LOOKBACK_MINUTES}m (REST-first)")

    project = resolve_project(PHOENIX_PROJECT)
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)
    spans = pull_spans(project, cutoff, MAX_SPANS)
    if not spans:
        print(f"[phoenix-evals] no spans in the last {LOOKBACK_MINUTES}m — nothing to score.")
        return 0

    # Only score spans that actually carry model output — the judges need content.
    scorable = []
    for s in spans:
        ctx = s.get("context") or {}
        span_id = ctx.get("span_id")
        fields = prepare(s)
        if span_id and fields["output"]:
            scorable.append((span_id, fields))
    print(f"[phoenix-evals] {len(spans)} spans pulled, {len(scorable)} scorable (have output).")
    if not scorable:
        return 0

    # OpenAIModel is gone; use the openai client directly against the OpenAI-
    # compatible judge. For Ollama, OPENAI_API_KEY just needs to be non-empty.
    client = OpenAI(
        base_url=os.getenv("OPENAI_BASE_URL"),
        api_key=os.getenv("OPENAI_API_KEY", "ollama"),
    )

    for name, spec in EVALUATIONS.items():
        rows, passed = [], 0
        for span_id, fields in scorable:
            prompt = spec["template"].format(**{c: fields.get(c, "") for c in spec["columns"]})
            try:
                label, explanation = judge(client, prompt, spec["rails"])
            except Exception as e:  # judge hiccup on one span shouldn't sink the pass
                print(f"[phoenix-evals] {name} judge error on {span_id}: {e}", file=sys.stderr)
                continue
            score = float(spec["scores"].get(label, 0))
            passed += int(score >= 1)
            rows.append({
                "span_id": span_id,
                "name": name,
                "annotator_kind": "LLM",
                "result": {"label": label, "score": score, "explanation": explanation},
                "metadata": {"judge_model": JUDGE_MODEL, "eval": name},
            })
        written = post_annotations(project, rows)
        print(f"[phoenix-evals] {name}: scored {len(rows)} spans, {passed} passed, "
              f"{written} annotations written.")

    print("[phoenix-evals] done — annotations are visible on each span in the Phoenix UI.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
