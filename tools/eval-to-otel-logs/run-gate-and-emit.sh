#!/bin/sh
# -----------------------------------------------------------------------------
# run-gate-and-emit.sh — the offline/CI gate entrypoint for the eval-bridge image
# (ISI-8235).
#
# Before this, `agentevals run … --output json` printed its result document to
# the pod's stdout and it was dropped — nothing captured it for the emitter. This
# wrapper makes the gate Job emit its OWN scores in-cluster:
#
#   1. run agentevals, capturing the JSON result document (stdout) to a file and
#      PRESERVING the gate exit code (non-zero when a metric is sub-threshold);
#   2. reshape the agentevals-native document into the emit_evals bridge input
#      (agentevals_to_results.py — injects service.name/crew the native output
#      lacks);
#   3. run emit_evals.py ALWAYS (pass OR fail) so a failing run still publishes
#      its failing scores as gen_ai.evaluation.result log events;
#   4. exit with the agentevals gate code so the pipeline still blocks.
#
# ARGS: everything after the script name is passed straight to `agentevals run`
#       (trace file(s), --eval-set, -m metrics, --config, …). Do NOT pass
#       `--output` — this script appends `--output json` itself.
#
# ENV:
#   OTEL_EXPORTER_OTLP_ENDPOINT   base OTLP endpoint; /v1/logs is appended
#                                 (point at the gateway collector, or the debug
#                                 sink to eyeball the events locally)
#   EVAL_SERVICE_NAME  (bmad-crew)     service.name the scores join to
#   EVAL_CREW          (crewai-bmad)   logical gen_ai.crew label
#   EVAL_SET_ID        (bmad-status-page)
#   EVAL_JUDGE_PROVIDER / EVAL_JUDGE_MODEL   stamped on LLM-judge results
#   EMIT_ON_EMPTY      (false)  if "true", a run that yields no scored metric is
#                               a hard error (otherwise it is logged and skipped)
# -----------------------------------------------------------------------------
set -eu

APP="${APP_DIR:-/app}"
WORK="${WORK_DIR:-/tmp}"
NATIVE="$WORK/agentevals-native.json"
ERRLOG="$WORK/agentevals.err"
RESULTS="$WORK/eval-results.json"

echo "[gate] agentevals run $* --output json" >&2

# 1. run the gate. agentevals prints warnings to stderr and the JSON doc to
#    stdout, so capture them separately to keep NATIVE pure JSON. Preserve the
#    exit code rather than letting `set -e` abort on a sub-threshold gate.
set +e
agentevals run "$@" --output json 1>"$NATIVE" 2>"$ERRLOG"
GATE_EXIT=$?
set -e
[ -s "$ERRLOG" ] && cat "$ERRLOG" >&2 || true
echo "[gate] agentevals exit=$GATE_EXIT" >&2

# 2. reshape native -> bridge input (service.name/crew injected from env).
python3 "$APP/agentevals_to_results.py" "$NATIVE" -o "$RESULTS" \
  ${EVAL_JUDGE_PROVIDER:+--judge-provider "$EVAL_JUDGE_PROVIDER"} \
  ${EVAL_JUDGE_MODEL:+--judge-model "$EVAL_JUDGE_MODEL"} \
  || { echo "[gate] reshape failed — skipping emit, preserving gate exit" >&2; exit "$GATE_EXIT"; }

# 3. emit ALWAYS (pass or fail). A non-fatal emit failure must NOT mask the gate
#    signal, so we never let it change the exit code below.
if python3 "$APP/emit_evals.py" "$RESULTS"; then
  echo "[gate] emitted eval scores to ${OTEL_EXPORTER_OTLP_ENDPOINT:-<unset>}" >&2
else
  rc=$?
  # emit_evals returns 1 when the document has no evaluator results.
  if [ "$rc" = "1" ] && [ "${EMIT_ON_EMPTY:-false}" != "true" ]; then
    echo "[gate] no evaluator results to emit (run produced none)" >&2
  else
    echo "[gate] WARNING: emit failed (rc=$rc) — gate signal preserved" >&2
  fi
fi

# 4. block the pipeline on the gate's own verdict.
echo "[gate] exiting with agentevals gate code $GATE_EXIT" >&2
exit "$GATE_EXIT"
