"""
The three online evaluations we run in Arize Phoenix.

Each is an LLM-as-judge: a rubric prompt + the set of allowed output labels
(the "rails"). Phoenix's `llm_classify` fills the ``{placeholders}`` from
columns of the spans dataframe, asks the judge model to emit exactly one label,
and (with ``provide_explanation=True``) also captures the judge's reasoning. We
then map each label to a 0/1 score and log it back to the judged span as an
annotation (label + score + explanation).

These are the same three evaluations described in the episode:

  1. tool_call_accuracy — did the agent's tool calls serve its step?
  2. hallucination      — is the output grounded in the tool/document results?
  3. goal_completion    — does the result satisfy the brief (3 services + banner)?

Keep the rails EXACTLY as listed — `llm_classify` rejects any label not in the
rail set, and the label→score maps below depend on these spellings.
"""

# --- 1. Tool-call accuracy ---------------------------------------------------
TOOL_CALL_ACCURACY_TEMPLATE = """
You are grading an autonomous agent's use of its tools for a single step.

The agent was asked to do the following step:
------
{input}
------
The tool calls the agent actually made (name + arguments), in order:
------
{tool_calls}
------

Decide whether the tool calls SERVED this step: the agent called the tools that
were appropriate for the step, with sensible arguments, and did not call tools
that are irrelevant or harmful to the step. Missing a tool call that the step
clearly required also counts as incorrect. An agent that correctly made NO tool
calls because the step needed none is "correct".

Respond with a single word, either "correct" or "incorrect".
"""
TOOL_CALL_ACCURACY_RAILS = ["correct", "incorrect"]
TOOL_CALL_ACCURACY_SCORES = {"correct": 1, "incorrect": 0}

# --- 2. Hallucination --------------------------------------------------------
# Rails follow Phoenix's canonical hallucination convention (factual/hallucinated)
# so the annotation reads the same as Phoenix's built-in template.
HALLUCINATION_TEMPLATE = """
You are grading whether an agent's output is grounded in the information it was
actually given — the user's request and whatever the tools or documents returned.

Reference material the agent had available (user request + tool/document output):
------
{input}
------
The agent's output:
------
{output}
------

Is the output grounded in the reference material, or does it invent facts,
capabilities, APIs, or results that are NOT supported by the reference?
- "factual"      = every claim is supported by the reference material.
- "hallucinated" = the output asserts something not supported by the reference.

Respond with a single word, either "factual" or "hallucinated".
"""
HALLUCINATION_RAILS = ["factual", "hallucinated"]
# "factual" is the GOOD outcome -> score 1; "hallucinated" -> 0.
HALLUCINATION_SCORES = {"factual": 1, "hallucinated": 0}

# --- 3. Goal completion ------------------------------------------------------
GOAL_COMPLETION_TEMPLATE = """
You are grading whether an agent satisfied the brief it was given.

The brief / goal:
------
{goal}
------
The agent's final result:
------
{output}
------

The brief for this crew is a MINIMAL observability status page: it must show the
up/down state of THREE services and an INCIDENT BANNER, and nothing more. A
result that drifts into out-of-scope work (authentication/SSO providers, payment,
multi-region, etc.) has NOT satisfied the brief — that is goal drift.

- "complete"   = the result covers the three services + incident banner and stays in scope.
- "incomplete" = the result misses part of the brief OR drifts out of scope.

Respond with a single word, either "complete" or "incomplete".
"""
GOAL_COMPLETION_RAILS = ["complete", "incomplete"]
GOAL_COMPLETION_SCORES = {"complete": 1, "incomplete": 0}


# Registry consumed by run_evals.py. `columns` lists the dataframe columns the
# template placeholders need; run_evals builds them from span attributes.
EVALUATIONS = {
    "tool_call_accuracy": {
        "template": TOOL_CALL_ACCURACY_TEMPLATE,
        "rails": TOOL_CALL_ACCURACY_RAILS,
        "scores": TOOL_CALL_ACCURACY_SCORES,
        "columns": ["input", "tool_calls"],
    },
    "hallucination": {
        "template": HALLUCINATION_TEMPLATE,
        "rails": HALLUCINATION_RAILS,
        "scores": HALLUCINATION_SCORES,
        "columns": ["input", "output"],
    },
    "goal_completion": {
        "template": GOAL_COMPLETION_TEMPLATE,
        "rails": GOAL_COMPLETION_RAILS,
        "scores": GOAL_COMPLETION_SCORES,
        "columns": ["goal", "output"],
    },
}
