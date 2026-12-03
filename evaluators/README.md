# The three evaluations — defined once, deployable on both products

The episode shows **three evaluations** scoring the BMAD crews, online in
**Phoenix** and offline in **agentevals**. This directory makes those three
concrete and deployable — not just described on screen.

| # | Evaluation | What it answers | Kind | Phoenix (online) | agentevals (offline / CI) |
|---|------------|-----------------|------|------------------|---------------------------|
| 1 | **tool_call_accuracy** | Did the agent's tool calls serve its step? | structural | `phoenix/templates.py` → `tool_call_accuracy` (LLM-judge) | `tool_trajectory_avg_score` (code, keyless) |
| 2 | **hallucination** | Is the output grounded in the tool/document results? | content / LLM-judge | `phoenix/templates.py` → `hallucination` | `hallucinations_v1` |
| 3 | **goal_completion** | Does the result satisfy the brief (3 services + incident banner)? | content / LLM-judge | `phoenix/templates.py` → `goal_completion` | `final_response_match_v2` |

Same three criteria, two engines: Phoenix runs them as LLM-as-judge templates on
live spans; agentevals runs the structural one as keyless code and the two
content ones as LLM-judge metrics against the golden eval set.

---

## Phoenix — online, as span annotations

`phoenix/` holds the rubric templates and a runner that scores Phoenix-ingested
spans and logs each verdict back as a span annotation (label + score +
explanation):

- [`phoenix/templates.py`](phoenix/templates.py) — the three LLM-as-judge rubrics (prompt + rails + label→score).
- [`phoenix/run_evals.py`](phoenix/run_evals.py) — pull recent spans → `llm_classify` each rubric → `log_evaluations`.
- [`phoenix/requirements.txt`](phoenix/requirements.txt) — pinned `arize-phoenix` + `arize-phoenix-evals`.

**Deploy** it as a CronJob (no image to build — the runner mounts from a
ConfigMap built from this directory):

```bash
kubectl -n agent-evals create configmap phoenix-evaluators \
  --from-file=evaluators/phoenix/run_evals.py \
  --from-file=evaluators/phoenix/templates.py \
  --from-file=evaluators/phoenix/requirements.txt
# EDIT manifests/01-phoenix/phoenix-evaluators.yaml: set OPENAI_BASE_URL to your Ollama /v1 endpoint
kubectl apply -f manifests/01-phoenix/phoenix-evaluators.yaml

# one-shot run instead of waiting for the schedule:
kubectl -n agent-evals create job --from=cronjob/phoenix-evaluators phoenix-evals-now
kubectl -n agent-evals logs -f job/phoenix-evals-now
```

The judge defaults to the **same keyless in-cluster Ollama the crews use**
(`JUDGE_MODEL=qwen3.6`, `OPENAI_BASE_URL=http://<ollama>:11434/v1`), so no cloud
key is required; swap those env vars for any OpenAI-compatible judge.

> Prefer the UI? Phoenix can also run these as online evaluators configured in
> its own UI — this CronJob is the reproducible, in-repo equivalent so the three
> evaluations survive a cluster rebuild.

---

## agentevals — offline, in the CI gate

The three criteria map to agentevals metrics in
[`../eval-sets/eval_config.llm-judge.yaml`](../eval-sets/eval_config.llm-judge.yaml).
The default [`../eval-sets/eval_config.yaml`](../eval-sets/eval_config.yaml) keeps
only the two **keyless code** metrics so the CI gate runs with no model key; the
`llm-judge` config adds the two LLM-judge metrics for full parity when you point
`--judge-model` at Ollama. See [`../docs/TUTORIAL.md`](../docs/TUTORIAL.md) §5.
