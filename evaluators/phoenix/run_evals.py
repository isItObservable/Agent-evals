#!/usr/bin/env python3
"""Run the three LLM-as-judge evaluations over recent Phoenix spans and log each
verdict back as a span annotation.

Uses the slim packages (arize-phoenix-client + arize-phoenix-evals >= 2):
  - phoenix.client.Client          -> fetch spans, log annotations
  - phoenix.evals.LLM / create_classifier / evaluate_dataframe -> judging

Env: PHOENIX_ENDPOINT, PHOENIX_PROJECT, LOOKBACK_MINUTES,
     OPENAI_BASE_URL, OPENAI_API_KEY, JUDGE_MODEL, MAX_CHARS
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import httpx
from phoenix.client import Client
from phoenix.evals import LLM, create_classifier, evaluate_dataframe
import json
import numpy as np

from templates import EVALUATIONS

PHOENIX_ENDPOINT = os.getenv(
    "PHOENIX_ENDPOINT", "http://phoenix.agent-evals.svc.cluster.local:6006")
PHOENIX_PROJECT = os.getenv("PHOENIX_PROJECT", "default")
LOOKBACK_MINUTES = int(os.getenv("LOOKBACK_MINUTES", "15"))
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "qwen3.6")
JUDGE_BASE_URL = os.getenv("OPENAI_BASE_URL")
JUDGE_API_KEY = os.getenv("OPENAI_API_KEY", "ollama")
MAX_CHARS = int(os.getenv("MAX_CHARS", "6000"))  # keep judge prompts bounded
# Phoenix's span/annotation REST calls are multi-second on a large span table;
# the httpx default (~5s read) makes the sync annotation write and the dedupe
# lookup ReadTimeout. Give the client a generous timeout.
HTTP_TIMEOUT = float(os.getenv("PHOENIX_HTTP_TIMEOUT", "120"))


def _to_text(val) -> str:
    """Turn any span attribute value (str, list, dict, ndarray) into text."""
    if val is None:
        return ""
    if isinstance(val, np.ndarray):
        val = val.tolist()
    if isinstance(val, (list, tuple, dict)):
        if len(val) == 0:
            return ""
        try:
            return json.dumps(val, default=str, ensure_ascii=False)
        except Exception:
            return str(val)
    try:
        if pd.isna(val):
            return ""
    except (TypeError, ValueError):
        pass
    return str(val)


def _first_col(row: pd.Series, candidates: list[str]) -> str:
    for col in candidates:
        if col in row.index:
            text = _to_text(row[col]).strip()
            if text:
                return text[:MAX_CHARS]
    return ""


def _prepare(df: pd.DataFrame) -> pd.DataFrame:
    """Flatten span attributes into the columns the templates reference."""
    out = pd.DataFrame(index=df.index)
    out["input"] = df.apply(lambda r: _first_col(r, [
        "attributes.input.value", "attributes.gen_ai.input.messages",
        "attributes.llm.input_messages", "attributes.gen_ai.prompt"]), axis=1)
    out["output"] = df.apply(lambda r: _first_col(r, [
        "attributes.output.value", "attributes.gen_ai.output.messages",
        "attributes.llm.output_messages", "attributes.gen_ai.completion"]), axis=1)
    out["tool_calls"] = df.apply(lambda r: _first_col(r, [
        "attributes.llm.tools", "attributes.gen_ai.tool.name",
        "attributes.tool.name", "attributes.output.value"]), axis=1)
    out["goal"] = out["input"]
    out["span_id"] = df.index.astype(str)  # index is context.span_id
    return out


SPAN_TIMEOUT = int(os.getenv("SPAN_TIMEOUT", "120"))
SPAN_LIMIT = int(os.getenv("SPAN_LIMIT", "500"))


def _get_spans(client: Client, start: datetime) -> pd.DataFrame:
    kwargs = dict(start_time=start, limit=SPAN_LIMIT, timeout=SPAN_TIMEOUT)
    try:
        return client.spans.get_spans_dataframe(
            project_identifier=PHOENIX_PROJECT, **kwargs
        )
    except TypeError:  # older signature
        return client.spans.get_spans_dataframe(
            project_name=PHOENIX_PROJECT, **kwargs
        )


def _already_scored(client: Client, spans: pd.DataFrame, name: str) -> set[str]:
    """Span ids that already carry an annotation called `name`. Best effort."""
    try:
        ann = client.spans.get_span_annotations_dataframe(
            spans_dataframe=spans, project_identifier=PHOENIX_PROJECT
        )
    except Exception as e:  # dedupe is an optimisation, never fatal
        print(f"[phoenix-evals] dedupe lookup skipped: {e}")
        return set()
    if ann is None or ann.empty:
        return set()
    name_col = "annotation_name" if "annotation_name" in ann.columns else "name"
    if name_col not in ann.columns:
        return set()
    hit = ann[ann[name_col] == name]
    ids = hit["span_id"] if "span_id" in hit.columns else hit.index
    return set(map(str, ids))


def _field(cell, key):
    """evaluate_dataframe stores a Score per cell; read it as dict or object."""
    if cell is None or (isinstance(cell, float) and pd.isna(cell)):
        return None
    if isinstance(cell, dict):
        return cell.get(key)
    return getattr(cell, key, None)


def main() -> int:
    print(f"[phoenix-evals] Phoenix={PHOENIX_ENDPOINT} project={PHOENIX_PROJECT} "
          f"judge={JUDGE_MODEL} @ {JUDGE_BASE_URL} lookback={LOOKBACK_MINUTES}m", flush=True)
    # A custom http_client must carry base_url itself — the Client's own
    # base_url is not applied to a supplied client.
    client = Client(base_url=PHOENIX_ENDPOINT, http_client=httpx.Client(
        base_url=PHOENIX_ENDPOINT, timeout=HTTP_TIMEOUT))
    start = datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)
    spans = _get_spans(client, start)
    if spans is None or spans.empty:
        print(f"[phoenix-evals] no spans in the last {LOOKBACK_MINUTES}m, nothing to score.")
        return 0
    df = _prepare(spans)
    scorable = df[df["output"].str.len() > 0].reset_index(drop=True)
    print(f"[phoenix-evals] {len(spans)} spans pulled, {len(scorable)} scorable.", flush=True)
    if scorable.empty:
        return 0
    llm = LLM(provider="openai", model=JUDGE_MODEL,
              base_url=JUDGE_BASE_URL, api_key=JUDGE_API_KEY)
    for name, spec in EVALUATIONS.items():
        todo = scorable[~scorable["span_id"].isin(_already_scored(client, spans, name))]
        todo = todo.reset_index(drop=True)
        if todo.empty:
            print(f"[phoenix-evals] {name}: nothing new to score.")
            continue
        classifier = create_classifier(
            name=name,
            prompt_template=spec["template"],
            llm=llm,
            choices={label: float(spec["scores"][label]) for label in spec["rails"]},
        )
        results = evaluate_dataframe(dataframe=todo, evaluators=[classifier])
        col = f"{name}_score"
        rows = pd.DataFrame({
            "span_id": todo["span_id"],
            "label": results[col].apply(lambda c: _field(c, "label")),
            "score": results[col].apply(lambda c: _field(c, "score")),
            "explanation": results[col].apply(lambda c: _field(c, "explanation")),
        })
        ok = rows.dropna(subset=["label", "score"])
        if ok.empty:
            print(f"[phoenix-evals] {name}: judge returned no usable results "
                  f"({len(rows)} rows failed).")
            continue
        # sync=True: persist synchronously and wait for the insert. The default
        # (async) enqueues the POST and returns immediately, so a short-lived
        # one-shot Job can exit before Phoenix flushes — the verdicts never land.
        client.spans.log_span_annotations_dataframe(
            dataframe=ok, annotation_name=name, annotator_kind="LLM", sync=True
        )
        print(f"[phoenix-evals] {name}: logged {len(ok)}/{len(rows)} "
              f"({ok['label'].value_counts().to_dict()})", flush=True)
    print("[phoenix-evals] done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
