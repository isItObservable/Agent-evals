#!/usr/bin/env python3
"""
Run the three online evaluations against the crew spans stored in Phoenix and
log each verdict back as a span annotation.

This is the *deployable* Phoenix side of the tutorial. It is designed to run as
a Kubernetes CronJob (see ../../manifests/01-phoenix/phoenix-evaluators.yaml):
every few minutes it pulls the spans Phoenix ingested in the last LOOKBACK_MINUTES,
runs the LLM-as-judge rubrics in templates.py over them, and writes the scores
back so they show up on the span's annotation panel in the Phoenix UI.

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
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import phoenix as px
from phoenix.evals import OpenAIModel, llm_classify
from phoenix.trace import SpanEvaluations

from templates import EVALUATIONS

PHOENIX_ENDPOINT = os.getenv(
    "PHOENIX_ENDPOINT", "http://phoenix.agent-evals.svc.cluster.local:6006"
)
PHOENIX_PROJECT = os.getenv("PHOENIX_PROJECT", "default")
LOOKBACK_MINUTES = int(os.getenv("LOOKBACK_MINUTES", "15"))
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "qwen3.6")


def _first_col(row: pd.Series, candidates: list[str]) -> str:
    """Return the first non-empty column value from candidates, as a string."""
    for col in candidates:
        if col in row and pd.notna(row[col]) and str(row[col]).strip():
            return str(row[col])
    return ""


def _prepare(df: pd.DataFrame) -> pd.DataFrame:
    """
    Flatten the OpenInference / gen_ai span attributes into the friendly columns
    the templates reference: input, output, tool_calls, goal.

    Phoenix exposes span attributes as dotted columns. We read whichever of the
    gen_ai.* or OpenInference (input.value/output.value/llm.*) forms is present,
    because the collector may normalize to either depending on the source crew.
    """
    out = pd.DataFrame(index=df.index)
    out["input"] = df.apply(
        lambda r: _first_col(
            r,
            [
                "attributes.input.value",
                "attributes.gen_ai.input.messages",
                "attributes.llm.input_messages",
                "attributes.gen_ai.prompt",
            ],
        ),
        axis=1,
    )
    out["output"] = df.apply(
        lambda r: _first_col(
            r,
            [
                "attributes.output.value",
                "attributes.gen_ai.output.messages",
                "attributes.llm.output_messages",
                "attributes.gen_ai.completion",
            ],
        ),
        axis=1,
    )
    out["tool_calls"] = df.apply(
        lambda r: _first_col(
            r,
            [
                "attributes.llm.tools",
                "attributes.gen_ai.tool.name",
                "attributes.tool.name",
                "attributes.output.value",
            ],
        ),
        axis=1,
    )
    # The brief/goal is the top-level user request; reuse `input` as the goal
    # context (the status-page brief rides in the user turn).
    out["goal"] = out["input"]
    out["span_name"] = df.get("name", "")
    return out


def main() -> int:
    judge_base = os.getenv("OPENAI_BASE_URL", "<set OPENAI_BASE_URL to your Ollama /v1 endpoint>")
    print(f"[phoenix-evals] Phoenix={PHOENIX_ENDPOINT} project={PHOENIX_PROJECT} "
          f"judge={JUDGE_MODEL} @ {judge_base} lookback={LOOKBACK_MINUTES}m")

    client = px.Client(endpoint=PHOENIX_ENDPOINT)
    start = datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)

    # Pull the recently-ingested spans. get_spans_dataframe is the stable export
    # entrypoint; project_name/start_time are honored across Phoenix 4.x–20.x.
    try:
        spans = client.get_spans_dataframe(
            project_name=PHOENIX_PROJECT, start_time=start
        )
    except TypeError:
        # Older signature without project_name kwarg.
        spans = client.get_spans_dataframe(start_time=start)

    if spans is None or spans.empty:
        print(f"[phoenix-evals] no spans in the last {LOOKBACK_MINUTES}m — nothing to score.")
        return 0

    df = _prepare(spans)
    # Only score spans that actually carry model output — the judges need content.
    scorable = df[df["output"].str.len() > 0]
    print(f"[phoenix-evals] {len(spans)} spans pulled, {len(scorable)} scorable (have output).")
    if scorable.empty:
        return 0

    # OpenAIModel reads OPENAI_API_KEY + OPENAI_BASE_URL from the env; for Ollama
    # OPENAI_API_KEY just needs to be a non-empty string.
    model = OpenAIModel(model=JUDGE_MODEL, temperature=0.0)

    for name, spec in EVALUATIONS.items():
        results = llm_classify(
            dataframe=scorable,
            template=spec["template"],
            model=model,
            rails=spec["rails"],
            provide_explanation=True,
        )
        results["score"] = results["label"].map(spec["scores"])
        client.log_evaluations(SpanEvaluations(eval_name=name, dataframe=results))
        passed = int(results["score"].sum())
        print(f"[phoenix-evals] {name}: scored {len(results)} spans, {passed} passed "
              f"({results['label'].value_counts().to_dict()})")

    print("[phoenix-evals] done — annotations are visible on each span in the Phoenix UI.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
