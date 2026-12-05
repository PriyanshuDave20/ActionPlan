from fastapi.testclient import TestClient

from app.agent.service import AgentService
from app.api.dependencies import get_agent_service, get_retriever
from app.main import app


def _client(components) -> TestClient:
    llm, retriever, memory, _ = components
    app.dependency_overrides[get_agent_service] = lambda: AgentService(llm, retriever, memory)
    app.dependency_overrides[get_retriever] = lambda: retriever
    client = TestClient(app)
    return client


def test_create_goal_full_contract(components):
    client = _client(components)
    response = client.post(
        "/goals?sync=true",
        json={
            "goal": "Prepare Project Alpha",
            "people_involved": [{"name": "Ada", "role": "lead"}],
            "priority": "high",
            "deadline": "2026-12-01",
            "success_criteria": ["Alpha is live"],
        },
    )
    assert response.status_code == 201
    body = response.json()
    # primary contract keys the frontend depends on
    for key in (
        "workflow_id",
        "work_request",
        "objective_analysis",
        "requirements",
        "candidate_plan",
        "plan_validation",
        "optimization",
        "recommendation",
        "tasks",
        "completed_tasks",
        "detected_blockers",
        "current_state",
    ):
        assert key in body, f"missing key {key}"

    task = body["tasks"][0]
    assert "id" in task
    assert task["status"] == "ready"
    assert task["effort"] in {"small", "medium", "large", "high"}
    assert body["work_request"]["goal"] == "Prepare Project Alpha"
    assert body["work_request"]["priority"] == "high"
    app.dependency_overrides.clear()


def test_continue_endpoint_completes_task(components):
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Ship the feature"}).json()
    workflow_id = created["workflow_id"]
    task_id = created["tasks"][0]["id"]
    response = client.post(f"/goals/{workflow_id}/continue", json={"completed_task_ids": [task_id]})
    assert response.status_code == 200
    body = response.json()
    assert body["workflow_id"] == workflow_id
    assert task_id in body["completed_tasks"]
    app.dependency_overrides.clear()


def test_continue_endpoint_accepts_empty_body(components):
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Plan the retro"}).json()
    workflow_id = created["workflow_id"]
    response = client.post(f"/goals/{workflow_id}/continue", json={})
    assert response.status_code == 200
    app.dependency_overrides.clear()


def test_documents_ingest_endpoint(components):
    client = _client(components)
    response = client.post(
        "/documents/ingest",
        files={"file": ("policy.txt", b"Review every request before merging.", "text/plain")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["filename"] == "policy.txt"
    assert body["chunks"] >= 1
    app.dependency_overrides.clear()


def test_workflows_list_and_detail(components):
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Organize the offsite"}).json()
    workflow_id = created["workflow_id"]
    summaries = client.get("/workflows").json()
    assert any(item["workflow_id"] == workflow_id for item in summaries)
    detail = client.get(f"/workflows/{workflow_id}")
    assert detail.status_code == 200
    assert detail.json()["original_goal"] == "Organize the offsite"
    app.dependency_overrides.clear()


def test_unknown_workflow_404(components):
    client = _client(components)
    response = client.get("/workflows/wf_missing")
    assert response.status_code == 404
    app.dependency_overrides.clear()


def test_update_project_title_persists(components):
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Update the title"}).json()
    workflow_id = created["workflow_id"]
    response = client.patch(
        f"/workflows/{workflow_id}",
        json={"title": "Launch readiness plan", "version": created["version"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["project_title"] == "Launch readiness plan"
    assert body["work_request"]["title"] == "Launch readiness plan"
    assert body["overview"]["status"] in {
        "ready_to_begin", "in_progress", "blocked", "awaiting_input"
    }
    app.dependency_overrides.clear()


def test_task_transition_updates_overview(components):
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Track task completion"}).json()
    workflow_id = created["workflow_id"]
    task = created["tasks"][0]
    response = client.post(
        f"/workflows/{workflow_id}/tasks/{task['id']}/transition",
        json={"status": "in_progress", "version": created["version"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert task["id"] not in body["completed_tasks"]
    assert body["overview"]["status"] == "in_progress"
    assert body["overview"]["progress_percent"] == 0
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Durable write-through and version carry-forward
# ---------------------------------------------------------------------------


def test_project_title_edit_writes_through_to_durable_store(components):
    """User edits land in both the workspace and the durable memory store."""
    from app.memory.local import LocalMemoryStore

    llm, retriever, memory, _ = components
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Title target"}).json()
    workflow_id = created["workflow_id"]

    patched = client.patch(
        f"/workflows/{workflow_id}",
        json={"title": "Renamed by user", "version": created["version"]},
    )
    assert patched.status_code == 200
    assert patched.json()["project_title"] == "Renamed by user"

    # The durable record (what a worker pass or fresh read would see) must
    # reflect the edit, not the stale pre-edit copy.
    durable = memory.get_workflow(workflow_id)
    assert durable is not None
    assert durable.project_title == "Renamed by user"
    assert isinstance(memory, LocalMemoryStore)


def test_version_carry_forward_prevents_regression(components):
    """A durable copy older than the local edit must not drag the version
    backwards when synced into the workspace (spurious-409 guard)."""
    from datetime import timedelta

    from app.models.workflow import WorkflowState, utc_now

    llm, retriever, memory, _ = components
    client = _client(components)
    created = client.post("/goals?sync=true", json={"goal": "Version drift"}).json()
    workflow_id = created["workflow_id"]

    # Simulate the user having edited locally to version N+2, then the
    # durable store being refreshed with an older-but-newer-timestamp copy
    # (e.g. a worker save that predates the edit's wall clock).
    stale_durable = WorkflowState.model_validate(created)
    stale_durable.version = 1
    stale_durable.updated_at = utc_now() + timedelta(seconds=5)
    memory.save_workflow(stale_durable)

    fetched = client.get(f"/workflows/{workflow_id}").json()
    # The workspace copy keeps its higher version instead of regressing to 1.
    assert fetched["version"] >= created["version"]
    client.close()
    app.dependency_overrides.clear()
