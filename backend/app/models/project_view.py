from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


class ProjectTaskCounts(BaseModel):
    total: int = 0
    completed: int = 0
    active: int = 0
    remaining: int = 0
    blocked: int = 0
    cancelled: int = 0


class BlockerOverview(BaseModel):
    title: str
    explanation: str
    action_needed: str
    affected_task_titles: list[str] = Field(default_factory=list)
    prerequisite_task_title: str | None = None


class NextActionOverview(BaseModel):
    title: str
    reason: str = ""
    outcome: str | None = None
    enables: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    task_title: str | None = None
    task_id: str | None = None
    recommendation_id: str | None = None
    status: Literal[
        "open", "accepted", "rejected", "revision_requested", "stale"
    ] = "open"
    can_start: bool = False
    parallel_tasks: list[str] = Field(default_factory=list)


class MilestoneOverview(BaseModel):
    title: str
    task_title: str | None = None
    task_id: str | None = None


class DocumentOverview(BaseModel):
    name: str
    status: Literal["uploaded", "processing", "indexed", "failed"] = "indexed"
    chunks: int | None = None


class ValidationOverview(BaseModel):
    valid: bool = True
    summary: str = "The plan has not been checked yet."
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class InsightOverview(BaseModel):
    critical_path: list[str] = Field(default_factory=list)
    relative_effort: int = 0
    parallel_tasks: list[list[str]] = Field(default_factory=list)
    deadline: date | None = None
    days_until_deadline: int | None = None
    deadline_note: str | None = None
    assumptions: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    planning_notes: list[str] = Field(default_factory=list)


class ProjectOverview(BaseModel):
    status: Literal[
        "planning",
        "ready_to_begin",
        "in_progress",
        "awaiting_input",
        "blocked",
        "completed",
        "attention",
    ]
    status_label: str
    status_reason: str
    progress_percent: int = 0
    task_counts: ProjectTaskCounts = Field(default_factory=ProjectTaskCounts)
    next_action: NextActionOverview | None = None
    next_milestone: MilestoneOverview | None = None
    blockers: list[BlockerOverview] = Field(default_factory=list)
    documents: list[DocumentOverview] = Field(default_factory=list)
    validation: ValidationOverview = Field(default_factory=ValidationOverview)
    insights: InsightOverview = Field(default_factory=InsightOverview)
