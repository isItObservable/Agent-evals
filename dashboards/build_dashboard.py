#!/usr/bin/env python3
"""Build the agent-evaluation observability dashboard JSON.

Eval tiles read gen_ai.evaluation.result OTel log events (emitted by
tools/eval-to-otel-logs/emit_evals.py over OTLP/HTTP logs). Runtime-correlation
tiles read the crews' OpenInference/gen_ai spans that fan out to Grail at the
collector.

All DQL validated live against Grail before committing (see the PR / issue
comment). No time-range filters in queries — the dashboard timeframe picker
owns the window. lineChart tiles set chartSettings.fieldMapping so the
numericArray from makeTimeseries renders (ISItObservable soak-dashboard lesson).
"""
import json

QS = {"maxResultRecords": 1000, "defaultScanLimitGbytes": 500,
      "maxResultMegaBytes": 100, "defaultSamplingRatio": 10, "enableSampling": False}

# eval-log-event base + the two dashboard variable filters.
# Multi-select variables carry non-empty defaults (all values), so in(x, array($Var))
# selects everything by default; deselecting narrows. No arraySize(...) escape clause —
# the dashboard-validator expands array($Var) to a comma list, which would break
# arraySize(array($Var)).
EBASE = (
    'fetch logs\n'
    '| filter event.name == "gen_ai.evaluation.result"\n'
    '| filter isNotNull(gen_ai.crew)\n'
    '| filter in(gen_ai.crew, array($Crew))\n'
    '| filter in(gen_ai.evaluation.name, array($Evaluator))\n'
)
ALL_CREWS = ["crewai-bmad", "goose-bmad"]
ALL_EVALUATORS = ["tool_trajectory", "response_match", "correctness", "hallucination"]
# runtime spans for the crews (service.name -> crew)
RBASE = (
    'fetch spans\n'
    '| filter in(service.name, array("bmad-crew", "goose"))\n'
)

PALETTE = lambda field: {"colorRules": [{"colorMode": "color-palette",
    "colorPalette": "purple-rain", "comparator": "= *value*",
    "field": field, "type": "string", "value": ""}]}

PCT = lambda ident: [{"baseUnit": "percent", "cascade": None, "decimals": 1,
    "delimiter": False, "displayUnit": "percent", "identifier": ident,
    "suffix": "", "unitCategory": "unspecified", "added": 1778586537620}]


def data(title, query, viz, vset, desc=None):
    t = {"type": "data", "title": title, "query": query, "visualization": viz,
         "visualizationSettings": vset, "querySettings": QS}
    if desc:
        t["description"] = desc
    return t


def md(content):
    return {"type": "markdown", "content": content}


def line(values, color_field):
    return {"autoSelectVisualization": False,
            "chartSettings": {"fieldMapping": {"leftAxisValues": values, "timestamp": "timeframe"},
                              "legend": {"position": "bottom"}, "xAxisLabel": "timeframe",
                              "xAxisScaling": "auto"},
            "coloring": PALETTE(color_field),
            "unitsOverrides": PCT(values[0]) if values[0] == "PassRate" else []}


def catbar(pct_field=None, color_field="gen_ai.crew"):
    v = {"autoSelectVisualization": False,
         "chartSettings": {"legend": {"position": "hidden"}},
         "coloring": PALETTE(color_field)}
    if pct_field:
        v["unitsOverrides"] = PCT(pct_field)
    return v


def single(label, field, pct=False):
    v = {"autoSelectVisualization": False,
         "singleValue": {"label": label, "recordField": field, "trend": {"isVisible": False}}}
    if pct:
        v["unitsOverrides"] = PCT(field)
    return v


tiles, layouts = {}, {}


def place(tid, tile, x, y, w, h):
    tiles[tid] = tile
    layouts[tid] = {"x": x, "y": y, "w": w, "h": h}


# ---- header ----
place("banner", md(
    "# Agent Evaluation Observability — Goose vs CrewAI BMAD\n"
    "Eval outcomes (pass/fail, scores per evaluator) from **agentevals**/**Phoenix**, re-emitted to Grail as "
    "`gen_ai.evaluation.result` OTel log events, correlated with the crews' OpenInference runtime spans. "
    "Part of the agent-evals episode."), 0, 0, 24, 2)

# ---- KPI row ----
place("kpi-passrate", data("Overall pass rate",
    EBASE + '| summarize total = count(), passed = countIf(gen_ai.evaluation.score.label == "pass")\n'
            '| fieldsAdd PassRate = if(total > 0, (toDouble(passed) * 100.0) / toDouble(total), else: 0.0)\n'
            '| fields PassRate',
    "singleValue", single("Pass rate", "PassRate", pct=True)), 0, 2, 6, 4)
place("kpi-total", data("Evaluations",
    EBASE + '| summarize Evaluations = count()\n| fields Evaluations',
    "singleValue", single("Evaluations", "Evaluations")), 6, 2, 6, 4)
place("kpi-failed", data("Failed evaluations",
    EBASE + '| summarize Failed = countIf(gen_ai.evaluation.score.label != "pass")\n| fields Failed',
    "singleValue", single("Failed", "Failed")), 12, 2, 6, 4)
place("kpi-score", data("Avg quality score",
    EBASE + '| summarize AvgScore = avg(gen_ai.evaluation.score.value)\n| fields AvgScore',
    "singleValue", single("Avg score (0–1)", "AvgScore")), 18, 2, 6, 4)

# ---- eval outcomes ----
place("sec-evals", md("## Eval outcomes — per crew, per evaluator, per role"), 0, 6, 24, 1)
place("passrate-crew", data("Pass rate by crew",
    EBASE + '| summarize total = count(), passed = countIf(gen_ai.evaluation.score.label == "pass"), by: {gen_ai.crew}\n'
            '| fieldsAdd PassRate = if(total > 0, (toDouble(passed) * 100.0) / toDouble(total), else: 0.0)\n'
            '| fields gen_ai.crew, PassRate\n| sort PassRate desc',
    "categoricalBarChart", catbar("PassRate", "gen_ai.crew")), 0, 7, 12, 7)
place("score-evaluator", data("Avg score by evaluator",
    EBASE + '| summarize AvgScore = avg(gen_ai.evaluation.score.value), by: {gen_ai.evaluation.name}\n| sort AvgScore asc',
    "categoricalBarChart", catbar(None, "gen_ai.evaluation.name")), 12, 7, 12, 7)

place("passrate-trend-eval", data("Pass rate over time — by evaluator (regression view)",
    EBASE + '| makeTimeseries PassRate = avg(if(gen_ai.evaluation.score.label == "pass", 1.0, else: 0.0)), by: {gen_ai.evaluation.name}',
    "lineChart", line(["PassRate"], "gen_ai.evaluation.name")), 0, 14, 12, 7)
place("passrate-trend-crew", data("Pass rate over time — by crew",
    EBASE + '| makeTimeseries PassRate = avg(if(gen_ai.evaluation.score.label == "pass", 1.0, else: 0.0)), by: {gen_ai.crew}',
    "lineChart", line(["PassRate"], "gen_ai.crew")), 12, 14, 12, 7)

place("trajectory-role", data("Tool-trajectory score by role (agent)",
    EBASE + '| filter gen_ai.evaluation.name == "tool_trajectory"\n| filter isNotNull(gen_ai.agent.name)\n'
            '| summarize AvgScore = avg(gen_ai.evaluation.score.value), by: {gen_ai.agent.name, gen_ai.crew}\n| sort AvgScore asc',
    "categoricalBarChart", catbar(None, "gen_ai.crew")), 0, 21, 12, 7)
place("matrix", data("Evaluator × crew matrix",
    EBASE + '| summarize AvgScore = avg(gen_ai.evaluation.score.value), Total = count(), '
            'Passed = countIf(gen_ai.evaluation.score.label == "pass"), '
            'Failures = countIf(gen_ai.evaluation.score.label != "pass"), '
            'by: {Crew = gen_ai.crew, Evaluator = gen_ai.evaluation.name}\n'
            '| fieldsAdd PassRate = if(Total > 0, (toDouble(Passed) * 100.0) / toDouble(Total), else: 0.0)\n'
            '| fields Crew, Evaluator, AvgScore, PassRate, Failures, Total\n| sort Failures desc',
    "table", {"autoSelectVisualization": False, "table": {"rowDensity": "comfortable"},
              "coloring": {"colorRules": [
                  {"colorMode": "custom-color", "comparator": "≥", "customColor": "#C4233B", "field": "PassRate", "value": 0, "type": "double"},
                  {"colorMode": "custom-color", "comparator": "≥", "customColor": "#ECA440", "field": "PassRate", "value": 80, "type": "double"},
                  {"colorMode": "custom-color", "comparator": "≥", "customColor": "#2F6863", "field": "PassRate", "value": 95, "type": "double"}]}}),
      12, 21, 12, 7)

# ---- runtime correlation ----
place("sec-rt", md("## Runtime correlation — crew OpenInference spans (`bmad-crew`, `goose`)\n"
                   "How the crew *ran* (latency, agent throughput, tokens) next to how well it *scored* above."), 0, 28, 24, 1)
place("rt-p95", data("Agent latency p95 over time",
    RBASE + '| filter gen_ai.operation.name == "invoke_agent"\n'
            '| makeTimeseries p95 = percentile(duration, 95), by: {service.name}',
    "lineChart", line(["p95"], "service.name")), 0, 29, 8, 7)
place("rt-throughput", data("Agent invocations over time",
    RBASE + '| filter gen_ai.operation.name == "invoke_agent"\n'
            '| makeTimeseries invocations = count(), by: {service.name}',
    "lineChart", line(["invocations"], "service.name")), 8, 29, 8, 7)
place("rt-in-tokens", data("Input tokens",
    RBASE + '| summarize InputTokens = sum(gen_ai.usage.input_tokens)\n| fields InputTokens',
    "singleValue", single("Input tokens", "InputTokens")), 16, 29, 4, 7)
place("rt-out-tokens", data("Output tokens",
    RBASE + '| summarize OutputTokens = sum(gen_ai.usage.output_tokens)\n| fields OutputTokens',
    "singleValue", single("Output tokens", "OutputTokens")), 20, 29, 4, 7)

# ---- runs & triage ----
place("sec-runs", md("## Runs & failure triage"), 0, 36, 24, 1)
place("recent-runs", data("Recent eval runs",
    EBASE + '| filter isNotNull(gen_ai.evaluation.run_id)\n'
            '| summarize Crew = takeAny(gen_ai.crew), Evals = count(), '
            'Passed = countIf(gen_ai.evaluation.score.label == "pass"), '
            'AvgScore = avg(gen_ai.evaluation.score.value), LastSeen = takeMax(timestamp), by: {RunId = gen_ai.evaluation.run_id}\n'
            '| fieldsAdd PassRate = if(Evals > 0, (toDouble(Passed) * 100.0) / toDouble(Evals), else: 0.0)\n'
            '| fields RunId, Crew, Evals, PassRate, AvgScore, LastSeen\n| sort LastSeen desc\n| limit 25',
    "table", {"autoSelectVisualization": False, "table": {"rowDensity": "comfortable"}}), 0, 37, 12, 8)
place("worst-failures", data("Worst failures (newest first)",
    EBASE + '| filter gen_ai.evaluation.score.label != "pass"\n'
            '| fields timestamp, gen_ai.crew, gen_ai.evaluation.name, gen_ai.agent.name, gen_ai.evaluation.score.value, gen_ai.evaluation.run_id\n'
            '| sort timestamp desc\n| limit 50',
    "table", {"autoSelectVisualization": False, "table": {"rowDensity": "comfortable"}}), 12, 37, 12, 8)

variables = [
    {"version": 2, "key": "Crew", "type": "query", "visible": True, "editable": True,
     "input": 'fetch logs\n| filter event.name == "gen_ai.evaluation.result"\n'
              '| filter isNotNull(gen_ai.crew)\n| summarize crews = collectDistinct(gen_ai.crew)\n| expand crews',
     "multiple": True, "defaultValue": ALL_CREWS},
    {"version": 2, "key": "Evaluator", "type": "query", "visible": True, "editable": True,
     "input": 'fetch logs\n| filter event.name == "gen_ai.evaluation.result"\n'
              '| filter isNotNull(gen_ai.evaluation.name)\n| summarize evaluators = collectDistinct(gen_ai.evaluation.name)\n| expand evaluators',
     "multiple": True, "defaultValue": ALL_EVALUATORS},
]

dashboard = {
    "name": "Agent Evaluation Observability — Goose vs CrewAI BMAD",
    "type": "dashboard",
    "content": {"version": 21, "variables": variables, "tiles": tiles, "layouts": layouts,
                "settings": {"gridLayout": {"columnsCount": 24}}},
}

with open("dashboards/agent-evals-observability.dashboard.json", "w") as f:
    json.dump(dashboard, f, indent=2)
print("tiles:", len(tiles), "layouts:", len(layouts))
