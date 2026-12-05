from fastapi import APIRouter, Depends, HTTPException, Header

from app.agent.service import AgentService, EnqueueError, WorkflowBusyError
from app.api.dependencies import get_agent_service
from app.api.dependencies import get_workspace
from app.models.work_request import WorkRequestInput
from app.models.workflow import ContinueRequest, WorkflowState
from app.workspace import WorkspaceStore

router = APIRouter(prefix="/goals", tags=["goals"])


@router.post("", response_model=WorkflowState, status_code=201)
def create_goal(
    payload: WorkRequestInput,
    service: AgentService = Depends(get_agent_service),
    workspace: WorkspaceStore = Depends(get_workspace),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    sync: bool = False,
) -> WorkflowState:
    # Check for an existing workflow with the same idempotency key. The
    # memory store (DynamoDB in production) is shared across Lambda
    # containers, unlike the per-container SQLite workspace.
    if idempotency_key:
        existing_id = service.memory.get_idempotency_workflow_id(idempotency_key)
        if existing_id:
            existing = service.get_workflow(existing_id)
            if existing:
                return existing

    try:
        if sync:
            workflow = service.create_workflow_sync(payload)
        else:
            workflow = service.create_workflow(payload)
    except EnqueueError as error:
        # The workflow is persisted as FAILED by the service; never report a
        # successful queued response when the job could not be enqueued.
        raise HTTPException(status_code=503, detail=str(error)) from error
    result = workspace.ensure(workflow)

    # Store the idempotency key atomically. On a concurrent duplicate
    # request the loser of the race converges on the winner's workflow.
    if idempotency_key:
        if not service.memory.set_idempotency_key(idempotency_key, result.workflow_id):
            existing_id = service.memory.get_idempotency_workflow_id(idempotency_key)
            existing = service.get_workflow(existing_id) if existing_id else None
            if existing:
                return existing

    return result


@router.post("/{workflow_id}/continue", response_model=WorkflowState)
def continue_goal(
    workflow_id: str,
    payload: ContinueRequest | None = None,
    service: AgentService = Depends(get_agent_service),
) -> WorkflowState:
    workflow = service.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found.")
    try:
        return service.continue_workflow(workflow, payload.completed_task_ids if payload else [])
    except WorkflowBusyError as error:
        # Another execution is in flight; the client should keep polling.
        raise HTTPException(status_code=409, detail=str(error)) from error
    except EnqueueError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.get("/{workflow_id}/status", response_model=dict)
def get_workflow_status(
    workflow_id: str,
    service: AgentService = Depends(get_agent_service),
) -> dict:
    """Get the execution status of a workflow."""
    workflow = service.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found.")

    return {
        "workflow_id": workflow.workflow_id,
        "execution_state": workflow.execution_state.value,
        "execution_error": workflow.execution_error,
        "updated_at": workflow.updated_at.isoformat() if workflow.updated_at else None,
    }
