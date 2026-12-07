# -----------------------------------------------------------------------------
# eval-bridge — one image, both eval-score bridge paths in-cluster (ISI-8235).
#
#   ghcr.io/isitobservable/eval-bridge
#
# ONLINE path  : phoenix_pull.py  — pull Phoenix span annotations over REST and
#                re-emit them as gen_ai.evaluation.result OTel log events
#                (Goose's only route onto the schema, + CrewAI online). Run as a
#                CronJob (manifests/03-agentevals/eval-bridge-phoenix-cronjob.yaml).
#   OFFLINE path: run-gate-and-emit.sh — run the agentevals gate, reshape its
#                native JSON, and emit the scores (pass OR fail) while still
#                exiting with the gate code. Run as a Job
#                (manifests/03-agentevals/ci-eval-job.yaml).
#
# The emitter (emit_evals.py) needs the OTLP/HTTP log exporter + SDK; phoenix_pull
# uses only the stdlib. The offline gate additionally needs the agentevals CLI, so
# both are installed here — one image runs either entrypoint.
#
# The PyPI distribution is `agentevals-cli` (the importable/CLI name is
# `agentevals`); it requires Python >= 3.11, so the slim 3.12 base is fine. (The
# short name `agentevals` on PyPI is an UNRELATED package — do not use it.)
#
# VERSION LOCK: agentevals-cli 0.9.12 pins opentelemetry-sdk/api to 1.45.2 and
# does NOT ship the OTLP/HTTP log exporter. The otel packages are version-locked,
# so install agentevals-cli FIRST (it fixes sdk/api at 1.45.2), THEN the matching
# exporter 1.45.2 — a loose `-r requirements.txt` (>=1.31) alongside it makes the
# resolver fail. requirements.txt stays the LOCAL/standalone contract (laptop
# emit / phoenix_pull, no agentevals); the image pins to agentevals-cli's set.
#
# Built and pushed by CI (.github/workflows/build-eval-bridge.yml), not a laptop.
# -----------------------------------------------------------------------------
FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_DIR=/app \
    WORK_DIR=/tmp

WORKDIR /app

COPY requirements.txt /app/requirements.txt
# 1. the offline gate CLI (pins opentelemetry-sdk/api == 1.45.2)
RUN pip install "agentevals-cli==0.9.12" \
    # 2. the emitter's OTLP/HTTP log exporter, version-matched to that sdk
    && pip install "opentelemetry-exporter-otlp-proto-http==1.45.2"

# 3. the bridge scripts (both paths, plus the dashboard applier)
COPY emit_evals.py \
     phoenix_pull.py \
     make_demo_results.py \
     agentevals_to_results.py \
     apply_dashboard.py \
     run-gate-and-emit.sh \
     /app/
RUN chmod +x /app/run-gate-and-emit.sh

# non-root (restricted-PSA compatible; manifests set the rest of the context)
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app
USER 10001

# No default ENTRYPOINT/CMD: the CronJob runs `python3 phoenix_pull.py …` and the
# gate Job runs `/app/run-gate-and-emit.sh …`. Each workload picks its own.
