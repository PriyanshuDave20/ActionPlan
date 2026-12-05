from typing import Annotated, Any, TypedDict

from app.models.evidence import Evidence
from app.models.optimization import OptimizationResult, TargetedEvidence
from app.models.plan import CandidatePlan, PlanValidationResult
from app.models.procedure import Procedure
from app.models.requirement import Requirement
from app.models.task import Task
from app.models.work_request import WorkRequest, WorkRequestInput
from app.models.workflow import Blocker, Recommendation


def _merge_metadata(
    current: dict[str, object] | None,
    update: dict[str, object] | None,
) -> dict[str, object]:
    """LangGraph reducer for ``execution_metadata``: union, update wins.

    Without it, LangGraph's default LastValue channel semantics replace the
    whole dict, so every node returning a partial ``execution_metadata``
    clobbers the metadata recorded by earlier nodes (topological order,
    validation status, ...) before ``update_memory_node`` persists it.
    """
    return {**(current or {}), **(update or {})}


class AgentState(TypedDict, total=False):
    workflow_id: str
    project_title: str | None
    original_goal: str
    work_request_input: WorkRequestInput
    work_request: WorkRequest
    project_specification: dict[str, Any]
    objective_analysis: dict[str, Any]
    goal_analysis: dict[str, Any] | None
    planner_steps: list[str]
    procedure_analysis: dict[str, Any]
    procedures: list[Procedure]
    requirements: list[Requirement]
    function_definitions: dict[str, Any]
    candidate_plan: CandidatePlan
    plan_validation: PlanValidationResult
    plan_revision_count: int
    optimization: OptimizationResult
    tasks: list[Task]
    completed_tasks: list[str]
    blocked_tasks: list[str]
    current_task: str | None
    current_state: dict[str, Any]
    retrieved_documents: list[Evidence]
    targeted_evidence: list[TargetedEvidence]
    targeted_by_requirement: dict[str, list[str]]
    detected_blockers: list[Blocker]
    recommendation: Recommendation | None
    memory_context: list[str]
    execution_metadata: Annotated[dict[str, object], _merge_metadata]
    incoming_completed_task_ids: list[str]
