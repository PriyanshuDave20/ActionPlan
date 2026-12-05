from app.agent.state import AgentState
from app.memory.interface import MemoryInterface
from app.models.workflow import WorkflowState, utc_now


def _memory_context(workflow: WorkflowState) -> list[str]:
    lines = [
        f"Workflow started with goal: {workflow.original_goal}",
        f"Workflow recommendation: {workflow.recommendation.reason if workflow.recommendation else 'pending'}",
    ]
    for task in workflow.tasks:
        status = "complete" if task.status == "completed" else "pending"
        lines.append(f"Task {task.id}: {task.description} ({status})")
    return lines


def update_memory_node(state: AgentState, memory: MemoryInterface) -> AgentState:
    workflow = _state_to_workflow(state, memory)
    memory.save_workflow(workflow)
    # The execution_metadata channel merges node updates via the reducer in
    # app.agent.state, so the planning metadata recorded by earlier nodes
    # (project type, topological order, notes) is already accumulated in
    # state; this node only adds its own "memory": "saved" marker on top.
    merged_metadata = dict(state.get("execution_metadata") or {})
    merged_metadata["memory"] = "saved"
    return {
        "memory_context": _memory_context(workflow),
        "execution_metadata": merged_metadata,
    }


def _state_to_workflow(state: AgentState, memory: MemoryInterface) -> WorkflowState:
    workflow_id = state.get("workflow_id", "")
    # Carry execution bookkeeping (execution_state, lock, claimed_at,
    # attempts, version) forward from the durable record. Without this the
    # mid-run save would regress the record to QUEUED/version 1 and drop
    # the execution lock, letting a redelivered queue message
    # double-execute the graph and making the status endpoint flap.
    durable = memory.get_workflow(workflow_id) if workflow_id else None
    stored = WorkflowState(
        workflow_id=workflow_id,
        project_title=state.get("project_title"),
        original_goal=state.get("original_goal", ""),
        updated_at=utc_now(),
    )
    for key in (
        "objective_analysis",
        "goal_analysis",
        "project_specification",
        "planner_steps",
        "procedure_analysis",
        "procedures",
        "requirements",
        "candidate_plan",
        "plan_validation",
        "plan_revision_count",
        "optimization",
        "tasks",
        "completed_tasks",
        "blocked_tasks",
        "current_task",
        "current_state",
        "retrieved_documents",
        "targeted_evidence",
        "targeted_by_requirement",
        "detected_blockers",
        "recommendation",
        "memory_context",
        "execution_metadata",
        "work_request",
    ):
        if key in state:
            setattr(stored, key, state[key])
    if durable is not None:
        stored.execution_state = durable.execution_state
        stored.execution_error = durable.execution_error
        stored.execution_lock = durable.execution_lock
        stored.claimed_at = durable.claimed_at
        stored.execution_attempts = durable.execution_attempts
        stored.version = durable.version
        stored.created_at = durable.created_at
    return stored
