#!/usr/bin/env bash
# REST equivalent of the `agentevals run` CLI gate — same scores, as JSON, for
# your own tooling. Scores a recorded OTLP-JSON trace against a golden ADK
# eval set via the in-process evaluator on the running `agentevals serve`.
#
# Endpoint:  POST /api/evaluate/json   (JSON body; the multipart POST /api/evaluate
#            is the file-upload variant). Both code-based metrics need no model key.
# Body:      {traces:<otlp-json>, evalSet:<adk-eval-set>, config:{evaluators:[…]}}
# Response:  .data.traceResults[].metricResults[] -> {metricName, score, evalStatus}
#
# Usage:
#   scripts/rest-evaluate.sh [TRACE] [EVAL_SET] [BASE_URL]
# Defaults reproduce the PASS demo against the in-cluster service:
#   TRACE=traces/bmad-status-page.trace.json
#   EVAL_SET=eval-sets/bmad-status-page.eval-set.json
#   BASE_URL=http://agentevals:8001           # from inside the cluster
# For the failing batch:
#   scripts/rest-evaluate.sh traces/bmad-status-page-batch.trace.json \
#                            eval-sets/bmad-status-page-batch.eval-set.json
set -euo pipefail

TRACE="${1:-traces/bmad-status-page.trace.json}"
EVAL_SET="${2:-eval-sets/bmad-status-page.eval-set.json}"
BASE_URL="${3:-http://agentevals:8001}"

jq -n \
  --slurpfile t "$TRACE" \
  --slurpfile e "$EVAL_SET" \
  '{traces:$t[0], evalSet:$e[0], config:{evaluators:[
      {type:"builtin",name:"tool_trajectory_avg_score",threshold:0.7,trajectoryMatchType:"any_order"},
      {type:"builtin",name:"response_match_score",threshold:0.3}]}}' \
| curl -s -X POST "$BASE_URL/api/evaluate/json" \
       -H 'Content-Type: application/json' -d @- \
| jq '.data.traceResults[]
      | {traceId, numInvocations,
         metrics: [.metricResults[] | {name:.metricName, score, status:.evalStatus}]}'
