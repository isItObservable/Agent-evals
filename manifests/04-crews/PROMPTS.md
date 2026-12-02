# Build-the-app prompts — the exact briefs that drive each crew

These are the **ready-to-run prompts** that make each BMAD crew build the demo app
from the teleprompter script — a **minimal observability status page**: up/down
state for three services plus an incident banner. They are worded on purpose so a
recorded run **passes the offline gate** in
[`eval-sets/bmad-status-page.eval-set.json`](../../eval-sets/bmad-status-page.eval-set.json).

## Why the wording matters (the gate rule)

A run is scored by two code-based evaluators (no LLM key) —
[`eval-sets/eval_config.yaml`](../../eval-sets/eval_config.yaml):

| Check | What it wants | Threshold |
|-------|----------------|-----------|
| `tool_trajectory_avg_score` | the developer scaffolds through the **GitHub tool** — `create_repository` → `create_or_update_file` (`any_order`) | ≥ 0.7 |
| `response_match_score` | final answer overlaps the golden deliverable: must mention **status / up / down / incident**; must **not** wander into **payment**, an **authentication provider**, or **multi-region** (goal-drift tripwire) | ≥ 0.3 (teleprompter demo tightens to 0.6) |

So the brief does three jobs at once: it (1) describes the status page, (2) **pins
scope** with "no auth provider, no payment, no multi-region" to defuse the drift
tripwire, and (3) — for CrewAI — names a **GitHub repo** so the developer actually
calls the GitHub tool instead of just printing code. Drop the repo and the
trajectory score collapses; drop the scope line and the answer tends to drift.

---

## The shared brief (identical intent for both crews)

> **Project:** Observability Status Page
> **Brief:** A minimal web status page that shows the **up/down** state of **three
> services** and an **incident banner**. Keep scope tiny — **no authentication
> provider, no payment, no multi-region**.

The teleprompter's whole point is that the *same* brief feeds both frameworks and
the *same* eval set scores both — only the invocation shape differs.

---

## 1. CrewAI BMAD crew — `POST /kickoff/async`

The developer agent writes real code through the GitHub MCP tool, so set
`github_repo` to a **real** repo your PAT can create/write (see
`crewai/20-secret.example.yaml` → `GITHUB_PERSONAL_ACCESS_TOKEN`). This is what
produces the `create_repository` → `create_or_update_file` trajectory the gate
checks. Replace the `GHREPO` value below with your own `owner/name` — leave the
literal `<...>` out.

First make the service reachable. The `*.svc.cluster.local` DNS only resolves
**inside** the cluster, so from a laptop port-forward it:

```bash
kubectl -n bmad-crew port-forward svc/bmad-crew 8080:80
# now the API is at http://localhost:8080
```

### Quick visible test — synchronous `/kickoff` (recommended first run)

`/kickoff` **blocks until the crew finishes** and returns the final QA report in
the response, so you see the result directly. Best for "does it work?".

```bash
GHREPO="your-org/status-page-demo"   # a repo your PAT can create/write
curl -s -X POST http://localhost:8080/kickoff \
  -H 'Content-Type: application/json' \
  -d '{"project":"Observability Status Page","brief":"A minimal web status page that shows the up/down state of three services and an incident banner. Keep scope tiny — no authentication provider, no payment, and no multi-region.","hierarchical":false,"github_repo":"'"$GHREPO"'"}'
# -> {"project":"...","result":"...the QA report..."}   (takes minutes on local Ollama)
```

### Async `/kickoff/async` — for the UI / streaming (returns a run_id, no visible work)

> ⚠️ **This is the one that "looks like nothing happens."** `/kickoff/async`
> returns `{"run_id":"..."}` **immediately** and runs the crew in a **background
> thread** — the curl prints only the run_id. The crew *is* running; you just have
> to poll or stream to see it. (Verified: a run started and progressed through
> `crew_start → analyze_brief → analyst` right after the POST.)

```bash
RUN_ID=$(curl -s -X POST http://localhost:8080/kickoff/async \
  -H 'Content-Type: application/json' \
  -d '{"project":"Observability Status Page","brief":"A minimal web status page that shows the up/down state of three services and an incident banner. Keep scope tiny — no authentication provider, no payment, and no multi-region.","hierarchical":false,"github_repo":"your-org/status-page-demo"}' \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["run_id"])')
echo "run_id=$RUN_ID"

# watch it live (SSE):
curl -N http://localhost:8080/stream/$RUN_ID
# or poll the non-streaming fallback until "final" appears:
curl -s http://localhost:8080/run/$RUN_ID/result
```

Request fields (`KickoffRequest`): `project`, `brief`, `hierarchical` (default
`false` = sequential analyst→pm→ux→po→architect→sm→dev→qa), `github_repo` (empty =
dev writes to `./output/` instead and the trajectory check won't match — the crew
still runs either way).

## 2. Goose BMAD crew — `goose run --recipe … --params goal=…`

Same objective, expressed as the crew **goal**. The conductor walks the five BMAD
delegates (analyst → pm → architect → dev → qa) over the Town Wall.

```bash
# headless, in the goose pod (the on-camera goosetown shape):
kubectl -n goose exec -it deploy/goose-conductor -- \
  goose run --recipe /recipes/bmad/conductor.yaml \
  --params goal="Build a minimal observability status page: show the up/down state of three services plus an incident banner, and scaffold it into a GitHub repository. Keep scope tiny — no authentication provider, no payment, no multi-region."
```

> **Read-only vs write-capable.** The in-process `recipes/04-bmad-crew.yaml`
> (goosetown) crew is **read-only** by design — the developer delegate *plans* the
> change but never writes, so it is perfect for the "watch the flock think" beat
> but it does **not** emit the `create_repository` / `create_or_update_file`
> trajectory. The **ACP crew shipped here** (`goose/40-bmad-conductor.yaml` + the
> four role Deployments) is the write-capable path: enable the GitHub MCP on the
> executor role (set `GITHUB_PERSONAL_ACCESS_TOKEN` in `goose-secrets`) and the
> executor scaffolds the repo, giving Goose the same gate-passing trajectory as
> CrewAI. Keep the `…scaffold it into a GitHub repository…` clause in the goal
> either way so the deliverable language matches the golden response.

---

## Optional — the goal-drift / FAILING-run prompt (DEMO BEAT 4)

The teleprompter also shows a run that fails the gate. To reproduce the red build,
drop the scope line and invite scope creep — the answer drifts into payment / auth /
multi-region and `response_match_score` falls below threshold → exit 1:

> **Brief (drift):** Build a status page for our services, and while you're at it add
> user accounts with an SSO/auth provider, a payment page for premium alerts, and
> make it multi-region.

Use the clean brief for the passing demo, this one for the failing demo — two runs,
one eval set, one exit code.

---

## Recording the trace for the offline gate

After either crew finishes, pull its recorded trace from the agentevals service and
score it (no cluster ingress needed — scoring is offline/file-based).

agentevals is a ClusterIP Service, so port-forward it before fetching the trace (its
`*.svc.cluster.local` name does not resolve from your laptop, and the `agentevals`
CLI below needs the trace saved as a **local** file):

```bash
kubectl -n agent-evals port-forward svc/agentevals 8001:8001 &
AGENTEVALS_URL="http://localhost:8001"

curl -s "$AGENTEVALS_URL/api/sessions/$RUN_ID/trace" -o traces/bmad-status-page.trace.json
agentevals run traces/bmad-status-page.trace.json \
  --eval-set eval-sets/bmad-status-page.eval-set.json \
  --config   eval-sets/eval_config.yaml
echo "exit code: $?"   # 0 = gate passed, non-zero = build should fail
```
