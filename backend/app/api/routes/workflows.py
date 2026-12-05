import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
import httpx

from app.config import get_settings
from app.integrations.jira import JiraIntegration
from app.integrations.models import ExecutionRequest, IntegrationResult
from app.integrations.slack import SlackIntegration

from app.agent.service import (
    AgentService,
    EnqueueError,
    WorkflowBusyError,
)
from app.agent.project_view import build_project_overview
from app.agent.optimization import optimize_plan
from app.agent.validation import validate_plan
from app.api.dependencies import get_agent_service
from app.api.dependencies import get_workspace
from app.models.workflow import WorkflowState, WorkflowSummary
from app.models.project_view import ProjectOverview
from app.models.plan import CandidatePlan, CandidateTask
from app.models.task import TaskNote
from app.models.workspace import (
    PlanRevisionRequest,
    ProjectDetailsRequest,
    RecommendationDecision,
    TaskNoteRequest,
    TaskPatch,
    TaskTransition,
    WorkflowEvent,
    WorkflowEvidence,
    WorkflowUpdateRequest,
)
from app.workspace import Conflict, NotFound, WorkspaceError, WorkspaceStore, transition_task

router = APIRouter(prefix="/workflows", tags=["workflows"])


def _title(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Project title cannot be empty.")
    return cleaned


def _candidate_plan(workflow: WorkflowState, tasks: list) -> CandidatePlan:
    candidate_tasks = []
    for task in tasks:
        candidate_tasks.append(
            CandidateTask(
                task_id=task.id,
                title=task.title,
                description=task.description,
                completion_criteria=task.completion_criteria or [],
                deliverable=task.deliverable,
                deliverable_refs=task.deliverable_refs or [],
                assumptions=task.assumptions or [],
                dependencies=task.dependencies,
                effort=task.effort,
                priority=task.priority if task.priority in {"low", "medium", "high"} else None,
                requirement_id=task.requirement_ids[0] if task.requirement_ids else None,
                procedure_id=task.procedure_sources[0] if task.procedure_sources else None,
                required_approvals=task.required_approvals or [],
            )
        )
    return CandidatePlan(
        rationale=workflow.candidate_plan.rationale if workflow.candidate_plan else "User-maintained project plan.",
        assumptions=workflow.candidate_plan.assumptions if workflow.candidate_plan else [],
        tasks=candidate_tasks,
    )


def _refresh_plan_derivations(workflow: WorkflowState, tasks: list) -> None:
    completed_ids = [task.id for task in tasks if task.status == "completed"]
    deadline = workflow.work_request.deadline if workflow.work_request else None
    workflow.plan_validation = validate_plan(
        candidate_plan=_candidate_plan(workflow, tasks),
        requirements=workflow.requirements,
        revision_count=workflow.plan_revision_count,
    )
    workflow.optimization = optimize_plan(
        candidate_plan=_candidate_plan(workflow, tasks),
        deadline=deadline,
        completed_task_ids=completed_ids,
    )


def _ensure_with_version_carry(workspace: WorkspaceStore, incoming: WorkflowState) -> WorkflowState:
    """Sync a durable copy into the workspace without regressing versions.

    When the local copy has diverged (user edits bumped its version beyond
    the durable one), the synced record must not reuse the lower durable
    version — that would reset the optimistic-version line and cause
    spurious 409s for clients. The carried-forward version keeps monotonically
    increasing across both stores.
    """
    try:
        local = workspace.get(incoming.workflow_id)
    except NotFound:
        local = None
    if local is not None and incoming.version <= local.version:
        incoming.version = local.version + 1
    return workspace.ensure(incoming)


_USER_EDIT_FIELDS = (
    "project_title",
    "work_request",
    "candidate_plan",
    "plan_validation",
    "plan_revision_count",
    "optimization",
    "tasks",
    "completed_tasks",
    "blocked_tasks",
    "current_task",
    "current_state",
    "recommendation",
    "execution_metadata",
    "last_assessed_at",
)


def _sync_user_edit_to_memory(service: AgentService, saved: WorkflowState) -> None:
    """Write user edits through to the durable store (DynamoDB).

    The SQLite workspace stays the optimistic-version/event source of truth
    for user edits, but the durable record must reflect them too — otherwise
    the next worker pass (or any durable-fresh read) would silently erase
    them. Only user-editable fields are overlaid; execution bookkeeping
    (execution_state/lock/claim/attempts) is untouched so a running worker
    is never disturbed.
    """
    durable = service.get_workflow(saved.workflow_id)
    if durable is None:
        return
    for field in _USER_EDIT_FIELDS:
        setattr(durable, field, getattr(saved, field))
    durable.version = saved.version
    durable.updated_at = saved.updated_at
    service.memory.save_workflow(durable)


def _workspace_workflow(workflow_id: str, service: AgentService, workspace: WorkspaceStore) -> WorkflowState:
    """Resolve the workflow for read/update routes without executing the agent.

    The durable store (DynamoDB) is authoritative for asynchronously executed
    workflows: the worker writes COMPLETED there while the local SQLite
    workspace may still hold the pre-execution QUEUED copy. Prefer whichever
    copy is newer and keep the workspace in sync (carrying the version
    forward) so optimistic-version saves (transitions, decisions) continue
    to work. Purely read-only: never builds or invokes the LangGraph.
    """
    local = None
    try:
        local = workspace.get(workflow_id)
    except NotFound:
        local = None

    durable = service.get_workflow(workflow_id)

    if durable is not None and (local is None or durable.updated_at > local.updated_at):
        return _with_overview(_ensure_with_version_carry(workspace, durable))
    if local is not None:
        return _with_overview(local)
    if durable is not None:
        return _with_overview(_ensure_with_version_carry(workspace, durable))
    raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found.")


def _with_overview(workflow: WorkflowState) -> WorkflowState:
    workflow.overview = build_project_overview(workflow)
    return workflow


def _raise(error: WorkspaceError) -> None:
    raise HTTPException(status_code=error.status_code, detail=str(error))


@router.get("", response_model=list[WorkflowSummary])
def list_workflows(
    service: AgentService = Depends(get_agent_service),
) -> list[WorkflowSummary]:
    return service.list_workflows()


@router.get("/{workflow_id}", response_model=WorkflowState)
def get_workflow(
    workflow_id: str,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
) -> WorkflowState:
    return _workspace_workflow(workflow_id, service, workspace)


@router.post("/{workflow_id}/refresh", response_model=WorkflowState)
def refresh_workflow(
    workflow_id: str,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
) -> WorkflowState:
    # Read the freshest state from the durable store (DynamoDB). The local
    # SQLite workspace can hold a stale pre-worker copy (no work_request,
    # no documents, execution_state=QUEUED) that would produce an empty plan
    # and lose the ingested-document references.
    workflow = service.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found.")
    try:
        result = service.rebuild_workflow(workflow)
    except WorkflowBusyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except EnqueueError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    # Sync the fresh source into SQLite (carrying the version forward so
    # clients never see a version regression).
    return _with_overview(_ensure_with_version_carry(workspace, result))


@router.patch("/{workflow_id}/tasks/{task_id}", response_model=WorkflowState)
def patch_task(workflow_id: str, task_id: str, payload: TaskPatch, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    task = next((item for item in workflow.tasks if item.id == task_id), None)
    if task is None: raise HTTPException(status_code=404, detail=f"Task {task_id} not found.")
    changed_fields = payload.model_dump(exclude_none=True, exclude={"version"})
    for field, value in changed_fields.items():
        if field == "notes":
            task.notes = [TaskNote(content=item.strip()) for item in value if item.strip()]
        else:
            setattr(task, field, value)
    _refresh_plan_derivations(workflow, workflow.tasks)
    if "dependencies" in changed_fields and workflow.recommendation:
        workflow.recommendation.status = "stale"
    try: saved = workspace.save(workflow, payload.version, "task_edited", task_id, {"fields": list(payload.model_dump(exclude_none=True, exclude={"version"}))})
    except WorkspaceError as error: _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.post("/{workflow_id}/tasks/{task_id}/transition", response_model=WorkflowState)
def transition(workflow_id: str, task_id: str, payload: TaskTransition, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    try:
        transition_task(workflow, task_id, payload.status)
        if (
            workflow.recommendation
            and workflow.recommendation.affected_task == task_id
            and payload.status in {"completed", "cancelled"}
        ):
            workflow.recommendation.status = "stale"
        saved = workspace.save(workflow, payload.version, "task_status_changed", task_id, {"status": payload.status, "reason": payload.reason or ""})
    except WorkspaceError as error: _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.post("/{workflow_id}/tasks/{task_id}/notes", response_model=WorkflowState)
def add_task_note(
    workflow_id: str,
    task_id: str,
    payload: TaskNoteRequest,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    task = next((item for item in workflow.tasks if item.id == task_id), None)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found.")
    task.notes.append(TaskNote(content=payload.content.strip()))
    try:
        saved = workspace.save(workflow, payload.version if hasattr(payload, "version") else workflow.version, "task_note_added", task_id, {}, actor="user")
    except WorkspaceError as error:
        _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.get("/{workflow_id}/events", response_model=list[WorkflowEvent])
def events(workflow_id: str, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> list[WorkflowEvent]:
    _workspace_workflow(workflow_id, service, workspace)
    return workspace.events(workflow_id)


@router.patch("/{workflow_id}", response_model=WorkflowState)
def update_project_details(
    workflow_id: str,
    payload: ProjectDetailsRequest,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    cleaned_title = _title(payload.title)
    workflow.project_title = cleaned_title
    if workflow.work_request is not None:
        workflow.work_request.title = cleaned_title
    try:
        saved = workspace.save(
            workflow,
            payload.version,
            "project_details_updated",
            details={"fields": ["title"]},
            actor="user",
        )
    except WorkspaceError as error:
        _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.get("/{workflow_id}/evidence", response_model=list[WorkflowEvidence])
def evidence(workflow_id: str, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> list[WorkflowEvidence]:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    return [WorkflowEvidence(content=item.content, source=item.source, page=item.page, document_type=item.document_type, provenance="organizational") for item in workflow.retrieved_documents]


@router.post("/{workflow_id}/plan/revisions", response_model=WorkflowState)
def revise_plan(workflow_id: str, payload: PlanRevisionRequest, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    workflow.tasks = payload.tasks
    _refresh_plan_derivations(workflow, payload.tasks)
    if workflow.recommendation:
        workflow.recommendation.status = "stale"
    try: saved = workspace.revise(workflow, payload.version, payload.tasks, payload.reason)
    except WorkspaceError as error: _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.post("/{workflow_id}/updates", response_model=WorkflowState)
def update(workflow_id: str, payload: WorkflowUpdateRequest, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    workflow.execution_metadata.setdefault("user_updates", []).append({"text": payload.text, "at": "user-provided"})
    workflow.last_assessed_at = workflow.updated_at
    try: saved = workspace.save(workflow, payload.version, "user_information_supplied", details={"text": payload.text}, actor="user")
    except WorkspaceError as error: _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.post("/{workflow_id}/recommendations/{recommendation_id}/decision", response_model=WorkflowState)
def recommendation_decision(workflow_id: str, recommendation_id: str, payload: RecommendationDecision, service: AgentService = Depends(get_agent_service), workspace: WorkspaceStore = Depends(get_workspace)) -> WorkflowState:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    recommendation = workflow.recommendation
    if recommendation is None or recommendation.recommendation_id != recommendation_id: raise HTTPException(status_code=404, detail="Recommendation not found.")
    if recommendation.status == "stale" or workflow.version != payload.version: raise HTTPException(status_code=409, detail="Recommendation is stale. Review the current workflow first.")
    recommendation.status = payload.decision; recommendation.decision_reason = payload.reason; recommendation.decided_at = workflow.updated_at
    try: saved = workspace.save(workflow, payload.version, "recommendation_" + payload.decision, recommendation_id, {"reason": payload.reason or ""})
    except WorkspaceError as error: _raise(error)
    _sync_user_edit_to_memory(service, saved)
    return _with_overview(saved)


@router.post("/{workflow_id}/recommendations/{recommendation_id}/execute", response_model=WorkflowState)
async def execute_recommendation(
    workflow_id: str,
    recommendation_id: str,
    payload: ExecutionRequest,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
) -> WorkflowState:
    """Run an explicitly requested integration after a human accepts the recommendation."""
    # The DynamoDB/SQLite lookups below are blocking IO; keep them off the
    # event loop (only the Slack/Jira calls are natively async).
    workflow = await asyncio.to_thread(_workspace_workflow, workflow_id, service, workspace)
    recommendation = workflow.recommendation
    if recommendation is None or recommendation.recommendation_id != recommendation_id:
        raise HTTPException(status_code=404, detail="Recommendation not found.")
    if recommendation.status != "accepted":
        raise HTTPException(
            status_code=409,
            detail="Only accepted recommendations can be sent to an integration.",
        )

    settings = get_settings()
    results: list[IntegrationResult] = []
    text = payload.message or (
        f"Recommendation for {workflow.original_goal}: {recommendation.action}. "
        f"{recommendation.reason}"
    )

    async with httpx.AsyncClient(timeout=15) as client:
        if payload.notify_slack:
            try:
                results.append(
                    await SlackIntegration(settings.slack_webhook_url, client).post_message(
                        text=text, channel=payload.channel
                    )
                )
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            except RuntimeError as error:
                raise HTTPException(status_code=502, detail=str(error)) from error

        if payload.create_jira_issue:
            if not payload.jira_project:
                raise HTTPException(status_code=400, detail="jira_project is required.")
            try:
                results.append(
                    await JiraIntegration(
                        base_url=settings.jira_base_url,
                        email=settings.jira_email,
                        api_token=settings.jira_api_token,
                        client=client,
                    ).create_issue(
                        project=payload.jira_project,
                        summary=recommendation.action[:240],
                        description=text,
                        issue_type=payload.jira_issue_type,
                    )
                )
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            except RuntimeError as error:
                raise HTTPException(status_code=502, detail=str(error)) from error

    workflow.execution_metadata.setdefault("integrations", []).append(
        {
            "recommendation_id": recommendation_id,
            "at": datetime.now(timezone.utc).isoformat(),
            "results": [result.model_dump(mode="json") for result in results],
        }
    )
    event_type = "integration_executed" if results else "recommendation_acknowledged"
    saved = await asyncio.to_thread(
        workspace.save,
        workflow,
        payload.version,
        event_type,
        recommendation_id,
        {
            "providers": [result.provider for result in results],
            "ok": all(result.ok for result in results),
        },
        actor="user",
    )
    await asyncio.to_thread(_sync_user_edit_to_memory, service, saved)
    return _with_overview(saved)


@router.get("/{workflow_id}/overview", response_model=ProjectOverview)
def project_overview(
    workflow_id: str,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
) -> ProjectOverview:
    workflow = _workspace_workflow(workflow_id, service, workspace)
    return workflow.overview or build_project_overview(workflow)
