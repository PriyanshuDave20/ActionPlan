"""Smoke-test a deployed backend API (local or API Gateway / Lambda).

Verifies the asynchronous lifecycle end to end against a running backend:

    GET  /health
    POST /goals                          -> 201, QUEUED, work_request echoed
    GET  /goals/{id}/status              (polled to a terminal state)
    GET  /workflows/{id}                 -> full workflow with tasks
    POST /goals/{id}/continue            -> re-queued / resumed, re-polled
    POST /documents/ingest

The async path (SQS -> worker Lambda) means POST /goals returns QUEUED and
the work completes in the background, so this script polls the lightweight
status endpoint until the workflow reaches completed / failed /
needs_review (or a timeout) before asserting on the full workflow.

Reads the base URL from the BACKEND_API_URL environment variable. No
secrets are used or required here.

Usage:
    $env:BACKEND_API_URL = "https://<api-id>.execute-api.us-east-2.amazonaws.com"
    py -3 scripts/cloud_smoke_test.py
"""

import os
import sys
import time

import httpx

BASE = os.environ.get("BACKEND_API_URL", "").rstrip("/")
if not BASE:
    sys.exit("BACKEND_API_URL environment variable is required.")

TERMINAL_STATES = {"completed", "failed", "needs_review"}
POLL_INTERVAL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 300

client = httpx.Client(base_url=BASE, timeout=45)
checks = []


def check(name: str, condition: bool, detail: str = "") -> None:
    checks.append((name, bool(condition), detail))


def poll_until_terminal(workflow_id: str) -> dict | None:
    """Poll /goals/{id}/status until terminal or timeout. Returns last body."""
    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    last: dict = {}
    while time.monotonic() < deadline:
        r = client.get(f"/goals/{workflow_id}/status")
        if r.status_code != 200:
            last = {"_http_status": r.status_code, "_http_body": r.text[:200]}
            time.sleep(POLL_INTERVAL_SECONDS)
            continue
        last = r.json()
        if last.get("execution_state") in TERMINAL_STATES:
            return last
        time.sleep(POLL_INTERVAL_SECONDS)
    return last


def _print() -> None:
    failed = [c for c in checks if not c[1]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed against {BASE}")
    for name, ok, detail in checks:
        marker = "OK " if ok else "FAIL"
        print(f"  [{marker}] {name} {detail if not ok else ''}")
    if failed:
        raise SystemExit(1)


def _report_and_exit() -> None:
    _print()
    raise SystemExit(1)


r = client.get("/health")
check("health 200", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
if r.status_code == 200:
    check("health body ok", r.json().get("status") == "ok", f"body={r.text[:200]}")

# --- create: must be accepted for async execution -------------------------

r = client.post(
    "/goals",
    json={
        "goal": "Prepare Project Alpha for production",
        "priority": "high",
        "success_criteria": ["Alpha is live"],
    },
)
check("post goals 201", r.status_code == 201, f"status={r.status_code} body={r.text[:300]}")
if r.status_code != 201:
    _report_and_exit()

body = r.json()
workflow_id = body.get("workflow_id")
check("workflow_id present", bool(workflow_id), f"body={str(body)[:200]}")
check(
    "work_request echoed",
    (body.get("work_request") or {}).get("priority") == "high"
    and (body.get("work_request") or {}).get("goal") == "Prepare Project Alpha for production",
    f"work_request={str(body.get('work_request'))[:200]}",
)
check(
    "created queued or already terminal",
    body.get("execution_state") in (None, "queued", "completed", "needs_review", "failed"),
    f"execution_state={body.get('execution_state')}",
)

# --- poll the lightweight status endpoint to a terminal state --------------

final_status = poll_until_terminal(workflow_id)
final_state = final_status.get("execution_state")
check(
    "status reaches terminal state",
    final_state in TERMINAL_STATES,
    f"execution_state={final_state} status={str(final_status)[:300]}",
)
check("status terminal is completed", final_state == "completed", f"execution_state={final_state}")

# --- full workflow: tasks and persisted request ----------------------------

r = client.get(f"/workflows/{workflow_id}")
check("get workflow 200", r.status_code == 200, f"status={r.status_code}")
full = r.json() if r.status_code == 200 else {}
check("tasks returned", isinstance(full.get("tasks"), list) and len(full.get("tasks", [])) > 0)
check(
    "work_request persisted",
    (full.get("work_request") or {}).get("priority") == "high",
    f"work_request={str(full.get('work_request'))[:200]}",
)
check(
    "full workflow matches terminal status",
    full.get("execution_state") == final_state,
    f"workflow_state={full.get('execution_state')} status_state={final_state}",
)

# --- continue: must re-queue (async) or complete inline --------------------

task_id = (full.get("tasks") or [{}])[0].get("id")
if task_id:
    r = client.post(
        f"/goals/{workflow_id}/continue",
        json={"completed_task_ids": [task_id]} if full.get("execution_state") == "completed" else {},
    )
    check("continue 200", r.status_code == 200, f"status={r.status_code} body={r.text[:300]}")
    if r.status_code == 200:
        continued = r.json()
        state_after_continue = continued.get("execution_state")
        check(
            "continue accepted (re-queued or completed)",
            state_after_continue in ("queued", "running", "completed", "needs_review", "failed"),
            f"execution_state={state_after_continue}",
        )
        if state_after_continue in ("queued", "running"):
            continued_final = poll_until_terminal(workflow_id)
            check(
                "continued workflow reaches terminal",
                continued_final.get("execution_state") in TERMINAL_STATES,
                f"execution_state={continued_final.get('execution_state')}",
            )
        else:
            check(
                "continue marks task complete",
                task_id in continued.get("completed_tasks", []),
                f"completed={continued.get('completed_tasks')}",
            )
else:
    check("continue skipped (no tasks)", False, "workflow returned no tasks")

# --- document ingest --------------------------------------------------------

ingest_client = httpx.Client(base_url=BASE, timeout=45)
r = ingest_client.post(
    "/documents/ingest",
    files={"file": ("policy.txt", b"Review every request before merging.", "text/plain")},
)
check("ingest 200", r.status_code == 200, f"status={r.status_code} body={r.text[:300]}")
ingest_client.close()
client.close()

_print()
