from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.evidence import Evidence
from app.models.optimization import OptimizationResult, TargetedEvidence
from app.models.project_view import ProjectOverview
from app.models.plan import CandidatePlan, PlanValidationResult
from app.models.procedure import Procedure
from app.models.requirement import Requirement
from app.models.task import Task
from app.models.work_request import WorkRequest


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Blocker(BaseModel):
    task_id: str = ""
    type: str = "dependency"
    message: str = ""
    affected_task_ids: list[str] = Field(default_factory=list)


class Recommendation(BaseModel):
    recommendation_id: str = ""
    workflow_id: str = ""
    action: str
    reason: str
    priority: str = "medium"
    affected_task: str | None = None
    requirement_id: str | None = None
    role: str | None = None
    blocked_by: str | None = None
    evidence: list[str] = Field(default_factory=list)
    critical_path: list[str] = Field(default_factory=list)
    deadline_pressure: str = "none"
    affected_task_ids: list[str] = Field(default_factory=list)
    supporting_evidence: list[Evidence] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    status: Literal["open", "accepted", "rejected", "revision_requested", "stale"] = "open"
    created_at: datetime = Field(default_factory=utc_now)
    decided_at: datetime | None = None
    decision_reason: str | None = None


class ContinueRequest(BaseModel):
    completed_task_ids: list[str] = Field(default_factory=list)


class IngestResponse(BaseModel):
    filename: str
    chunks: int


class WorkflowSummary(BaseModel):
    workflow_id: str
    title: str
    goal: str
    updated_at: datetime
    deadline: date | None = None
    priority: Literal["low", "medium", "high"] = "medium"
    execution_state: Literal["queued", "running", "needs_review", "completed", "failed"] = "queued"
    project_status: Literal[
        "planning",
        "ready_to_begin",
        "in_progress",
        "awaiting_input",
        "blocked",
        "completed",
        "attention",
    ] = "planning"
    progress_percent: int = 0
    total_tasks: int = 0
    completed_tasks: int = 0
    blocker_count: int = 0
    recommendation_action: str | None = None


class WorkflowExecutionState(str, Enum):
    """Execution state of the workflow."""
    QUEUED = "queued"
    RUNNING = "running"
    NEEDS_REVIEW = "needs_review"
    COMPLETED = "completed"
    FAILED = "failed"


class WorkflowState(BaseModel):
    workflow_id: str
    project_title: str | None = None
    original_goal: str
    work_request: WorkRequest | None = None
    project_specification: dict[str, Any] | None = None
    objective_analysis: dict[str, Any] | None = None
    goal_analysis: dict[str, Any] | None = None
    planner_steps: list[str] = Field(default_factory=list)
    procedure_analysis: dict[str, Any] | None = None
    procedures: list[Procedure] = Field(default_factory=list)
    requirements: list[Requirement] = Field(default_factory=list)
    candidate_plan: CandidatePlan | None = None
    plan_validation: PlanValidationResult | None = None
    plan_revision_count: int = 0
    optimization: OptimizationResult | None = None
    tasks: list[Task] = Field(default_factory=list)
    completed_tasks: list[str] = Field(default_factory=list)
    blocked_tasks: list[str] = Field(default_factory=list)
    current_task: str | None = None
    current_state: dict[str, Any] = Field(default_factory=dict)
    function_definitions: dict[str, Any] = Field(default_factory=dict)
    retrieved_documents: list[Evidence] = Field(default_factory=list)
    targeted_evidence: list[TargetedEvidence] = Field(default_factory=list)
    targeted_by_requirement: dict[str, list[str]] = Field(default_factory=dict)
    detected_blockers: list[Blocker] = Field(default_factory=list)
    recommendation: Recommendation | None = None
    memory_context: list[str] = Field(default_factory=list)
    execution_metadata: dict[str, Any] = Field(default_factory=dict)
    version: int = 1
    created_at: datetime = Field(default_factory=utc_now)
    last_assessed_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utc_now)
    execution_state: WorkflowExecutionState = WorkflowExecutionState.QUEUED
    execution_error: str | None = None
    # Claim bookkeeping for the async worker. execution_lock holds the
    # claiming worker's id, claimed_at the claim time (used to take over
    # stale RUNNING records after a worker crash), execution_attempts the
    # number of claim cycles (bounded by MAX_EXECUTION_ATTEMPTS).
    execution_lock: str | None = None
    claimed_at: datetime | None = None
    execution_attempts: int = 0
    overview: ProjectOverview | None = None
