#!/usr/bin/env python3
"""
apply_dashboard.py — apply the Agent-Evaluation dashboard to a Dynatrace tenant
from inside the cluster (the one eval step that is tenant-config, not telemetry).

Unlike the eval LOG events — which ride the OTLP collector and never touch a
Dynatrace API directly — a dashboard is tenant *configuration*. It is created
through the Dynatrace **Documents API**, which needs the tenant URL and a token
with the `document:documents:write` scope. This script POSTs the dashboard's raw
content (the inner `{version,tiles,layouts,variables,settings}` object, which is
what the Dashboards app expects) as a multipart document.

    export DT_ENVIRONMENT_URL="https://<env>.apps.dynatrace.com"   # Platform (apps) URL
    export DT_API_TOKEN="dt0s16.XXXX..."                           # document:documents:write
    python3 apply_dashboard.py agent-evals-observability.dashboard.json
    python3 apply_dashboard.py agent-evals-observability.dashboard.json --dry-run

VALIDATE against your tenant: the Documents API form fields and base path
(`/platform/document/v1/documents`) can differ by tenant generation. If your org
drives config with Monaco / dtctl instead, run that in this Job's place — the
dashboard JSON in dashboards/ is the same source of truth either way.
"""
import argparse
import json
import os
import sys
import urllib.request
import uuid

DOCS_PATH = "/platform/document/v1/documents"


def multipart(fields):
    """Build a minimal multipart/form-data body from {name: (filename|None, value)}."""
    boundary = "----evalbridge" + uuid.uuid4().hex
    parts = []
    for name, (filename, value) in fields.items():
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
        if filename:
            head += f'; filename="{filename}"\r\nContent-Type: application/json'
        head += "\r\n\r\n"
        parts.append(head.encode() + (value if isinstance(value, bytes) else value.encode()) + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), boundary


def main():
    ap = argparse.ArgumentParser(description="Apply the Agent-Evaluation dashboard via the DT Documents API")
    ap.add_argument("dashboard_json", help="path to the *.dashboard.json envelope ({name,type,content})")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent, do not call the API")
    args = ap.parse_args()

    with open(args.dashboard_json) as f:
        envelope = json.load(f)
    name = envelope.get("name", "Agent Evaluation Observability")
    # The Dashboards app stores the inner content object, not the dtctl envelope.
    content = envelope.get("content", envelope)
    content_bytes = json.dumps(content).encode()

    fields = {
        "name": (None, name),
        "type": (None, "dashboard"),
        "content": ("dashboard.json", content_bytes),
    }

    if args.dry_run:
        print(f"[dry-run] would POST dashboard '{name}' ({len(content_bytes)} bytes) "
              f"to <DT_ENVIRONMENT_URL>{DOCS_PATH}")
        return 0

    base = os.environ.get("DT_ENVIRONMENT_URL")
    token = os.environ.get("DT_API_TOKEN")
    if not base or not token:
        print("set DT_ENVIRONMENT_URL and DT_API_TOKEN (document:documents:write scope)", file=sys.stderr)
        return 2

    body, boundary = multipart(fields)
    req = urllib.request.Request(
        base.rstrip("/") + DOCS_PATH, data=body, method="POST",
        headers={
            "Authorization": f"Api-Token {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = resp.read().decode()
            print(f"applied dashboard '{name}' -> HTTP {resp.status}")
            if out:
                print(out[:400])
        return 0
    except urllib.error.HTTPError as e:
        print(f"Documents API returned HTTP {e.code}: {e.read().decode()[:400]}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
