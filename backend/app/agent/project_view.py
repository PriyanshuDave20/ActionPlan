"""Derive a user-facing project view from persisted workflow state.

This module intentionally contains no LLM calls. It is the single
translation layer between persisted execution state and project UI language.
"""

from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any

from app.agent.state import AgentState
from app.models.project_view import (
    BlockerOverview,
    DocumentOverview,
    InsightOverview,
    MilestoneOverview,
    NextActionOverview,
    ProjectOverview,
    ProjectTaskCounts,
    ValidationOverview,
)
from app.models.workflow import WorkflowState


def _task_name(task: Any) -> str:
    return getattr(task, "title", None) or getattr(task, "description", "Untitled task")


def _ordered_tasks(tasks: list) -> list:
    """Return a stable topological ordering for display and execution."""
    by_id = {task.id: task for task in tasks}
    remaining = {
        task.id: [dep for dep in task.dependencies if dep in by_id]
        for task in tasks
    }
    dependents: dict[str, list[str]] = defaultdict(list)
    for task_id, dependencies in remaining.items():
        for dependency in dependencies:
            dependents[dependency].append(task_id)

    ordered: list[str] = []
    ready = [task.id for task in tasks if not remaining[task.id]]
    while ready:
        next_ready: list[str] = []
        for task_id in ready:
            if task_id in ordered:
                continue
            ordered.append(task_id)
            for dependent in dependents.get(task_id, []):
                remaining[dependent] = [
                    dep for dep in remaining[dependent] if dep != task_id
                ]
                if not remaining[dependent] and dependent not in ordered:
                    next_ready.append(dependent)
        ready = [task_id for task_id in next_ready if task_id not in ordered]

    # Unknown/cyclic IDs are retained instead of hiding malformed plans.
    ordered.extend(task.id for task in tasks if task.id not in set(ordered))
    return [by_id[task_id] for task_id in ordered]


def _readiness(tasks: list, completed_task_ids: set[str]) -> tuple[set[str], set[str], dict[str, list[str]]]:
    by_id = {task.id: task for task in tasks}
    ready: set[str] = set()
    blocked: set[str] = set()
    waiting_on: dict[str, list[str]] = {}
    for task in tasks:
        if task.status in {"completed", "cancelled"}:
            continue
        outstanding = [
            dependency
            for dependency in task.dependencies
            if dependency in by_id
            and dependency not in completed_task_ids
            and by_id[dependency].status != "completed"
        ]
        if outstanding:
            blocked.add(task.id)
            waiting_on[task.id] = outstanding
        else:
            ready.add(task.id)
    return ready, blocked, waiting_on


def _task_counts(tasks: list) -> ProjectTaskCounts:
    return ProjectTaskCounts(
        total=len(tasks),
        completed=sum(task.status == "completed" for task in tasks),
        active=sum(task.status == "in_progress" for task in tasks),
        remaining=sum(task.status not in {"completed", "cancelled"} for task in tasks),
        blocked=sum(task.status == "blocked" for task in tasks),
        cancelled=sum(task.status == "cancelled" for task in tasks),
    )


def _validation(workflow: WorkflowState) -> ValidationOverview:
    validation = workflow.plan_validation
    if validation is None:
        return ValidationOverview(
            valid=not workflow.tasks,
            summary=(
                "No plan has been produced yet."
                if not workflow.tasks
                else "The plan has not been checked yet."
            ),
        )
    return ValidationOverview(
        valid=validation.valid,
        summary=validation.summary,
        errors=[issue.message for issue in validation.errors],
        warnings=[issue.message for issue in validation.warnings],
    )


def _group_dependency_blockers(
    tasks: list, completed_task_ids: set[str]
) -> list[BlockerOverview]:
    by_id = {task.id: task for task in tasks}
    waiting: dict[str, list[Any]] = defaultdict(list)
    for task in tasks:
        if task.status in {"completed", "cancelled"}:
            continue
        for dependency in task.dependencies:
            prerequisite = by_id.get(dependency)
            if prerequisite and prerequisite.status != "completed":
                waiting[dependency].append(task)

    blockers: list[BlockerOverview] = []
    for prerequisite_id, affected in waiting.items():
        prerequisite = by_id.get(prerequisite_id)
        prerequisite_name = _task_name(prerequisite) if prerequisite else "an unavailable prerequisite"
        affected_names = [_task_name(task) for task in affected]
        count = len(affected_names)
        blockers.append(
            BlockerOverview(
                title=f"Waiting on {prerequisite_name}",
                explanation=(
                    f"{count} task{'s' if count != 1 else ''} cannot start until this prerequisite is complete."
                ),
                action_needed=f"Complete {prerequisite_name}.",
                affected_task_titles=affected_names,
                prerequisite_task_title=prerequisite_name,
            )
        )
    return blockers


def _recommendation(workflow: WorkflowState, tasks: list) -> NextActionOverview | None:
    recommendation = workflow.recommendation
    if recommendation is None:
        return None

    by_id = {task.id: task for task in tasks}
    task = by_id.get(recommendation.affected_task or "")
    dependents = defaultdict(list)
    for candidate in tasks:
        for dependency in candidate.dependencies:
            dependents[dependency].append(candidate)

    enables = [_task_name(dependent) for dependent in dependents.get(task.id, [])] if task else []
    requires: list[str] = []
    if task:
        requires.extend(f"Information needed: {item}" for item in task.required_information)
        requires.extend(f"Approval needed: {item}" for item in task.required_approvals)

    outcome = None
    if task:
        outcome = task.deliverable or (task.completion_criteria[0] if task.completion_criteria else None)

    action_titles = {
        "start_task": "Begin the recommended task",
        "await_dependency": "Resolve the upstream dependency",
        "no_action": "No action is required",
        "review_plan": "Review the plan",
    }
    ready, _, _ = _readiness(tasks, {item.id for item in tasks if item.status == "completed"})
    return NextActionOverview(
        title=action_titles.get(recommendation.action, recommendation.action.replace("_", " ").title()),
        reason=recommendation.reason,
        outcome=outcome,
        enables=enables,
        requires=requires,
        task_title=_task_name(task) if task else None,
        task_id=task.id if task else None,
        recommendation_id=recommendation.recommendation_id or None,
        status=recommendation.status,
        can_start=bool(task and task.id in ready),
        parallel_tasks=[],
    )


def _fallback_recommendation(
    workflow: WorkflowState, tasks: list, ready: set[str], blocked: set[str]
) -> NextActionOverview | None:
    by_id = {task.id: task for task in tasks}
    dependents: dict[str, list[Any]] = defaultdict(list)
    for task in tasks:
        for dependency in task.dependencies:
            dependents[dependency].append(task)

    if ready:
        def score(task_id: str) -> tuple[int, int, int, str]:
            task = by_id[task_id]
            priority = {"high": 0, "medium": 1, "low": 2}.get(task.priority or "medium", 1)
            effort = {"small": 0, "medium": 1, "large": 2, "high": 3}.get(task.effort or "small", 1)
            return (-len(dependents.get(task_id, [])), priority, effort, task_id)

        ranked = sorted(ready, key=score)
        best_id = ranked[0]
        best = by_id[best_id]
        parallel = [
            _task_name(by_id[task_id])
            for task_id in ranked[1:]
            if score(task_id)[:2] == score(best_id)[:2]
        ][:3]
        outcome = best.deliverable or (best.completion_criteria[0] if best.completion_criteria else None)
        return NextActionOverview(
            title="Begin the recommended task",
            reason=f"'{_task_name(best)}' is ready and has no outstanding prerequisites.",
            outcome=outcome,
            enables=[_task_name(item) for item in dependents.get(best_id, [])],
            requires=[
                *(f"Information needed: {item}" for item in best.required_information),
                *(f"Approval needed: {item}" for item in best.required_approvals),
            ],
            task_title=_task_name(best),
            task_id=best.id,
            can_start=True,
            parallel_tasks=parallel,
        )

    if blocked:
        blocked_task = by_id[sorted(blocked)[0]]
        prerequisite = by_id.get(blocked_task.dependencies[0]) if blocked_task.dependencies else None
        prerequisite_name = _task_name(prerequisite) if prerequisite else "its prerequisite"
        return NextActionOverview(
            title="Resolve the upstream dependency",
            reason=f"'{_task_name(blocked_task)}' cannot start until '{prerequisite_name}' is complete.",
            outcome=f"Unblock {_task_name(blocked_task)}.",
            enables=[_task_name(blocked_task)],
            task_title=prerequisite_name if prerequisite else None,
            task_id=prerequisite.id if prerequisite else None,
            can_start=bool(prerequisite and prerequisite.id in ready),
        )

    return None


def _insights(workflow: WorkflowState, tasks: list) -> InsightOverview:
    by_id = {task.id: task for task in tasks}
    optimization = workflow.optimization
    critical_path = []
    if optimization:
        critical_path = [
            _task_name(by_id[task_id])
            for task_id in optimization.critical_path
            if task_id in by_id
        ]

    parallel_tasks: list[list[str]] = []
    if optimization:
        for chain in optimization.parallel_chains:
            named = [_task_name(by_id[task_id]) for task_id in chain if task_id in by_id]
            if named:
                parallel_tasks.append(named)

    metadata = workflow.execution_metadata or {}
    deadline = workflow.work_request.deadline if workflow.work_request else None
    days_until_deadline = None
    deadline_note = None
    if deadline:
        days_until_deadline = (deadline - date.today()).days
        deadline_note = (
            f"The target date is {abs(days_until_deadline)} day{'s' if abs(days_until_deadline) != 1 else ''} "
            + ("away." if days_until_deadline >= 0 else "past.")
            + " Effort estimates are relative, not calendar days."
        )

    spec = workflow.project_specification or {}
    return InsightOverview(
        critical_path=critical_path,
        relative_effort=optimization.critical_path_effort if optimization else 0,
        parallel_tasks=parallel_tasks,
        deadline=deadline,
        days_until_deadline=days_until_deadline,
        deadline_note=deadline_note,
        assumptions=list(workflow.candidate_plan.assumptions or []) if workflow.candidate_plan else [],
        missing_information=list(spec.get("missing_information") or []),
        planning_notes=list(metadata.get("planning_notes") or []),
    )


def _documents(workflow: WorkflowState) -> list[DocumentOverview]:
    metadata = workflow.execution_metadata or {}
    records = metadata.get("document_records")
    if isinstance(records, list):
        documents: list[DocumentOverview] = []
        for record in records:
            if not isinstance(record, dict) or not record.get("name"):
                continue
            status = record.get("status", "indexed")
            if status not in {"uploaded", "processing", "indexed", "failed"}:
                status = "indexed"
            documents.append(
                DocumentOverview(
                    name=str(record["name"]),
                    status=status,
                    chunks=record.get("chunks") if isinstance(record.get("chunks"), int) else None,
                )
            )
        return documents

    names = metadata.get("documents")
    if isinstance(names, list):
        return [DocumentOverview(name=str(name), status="indexed") for name in names if name]
    return []


def build_project_overview(workflow: WorkflowState) -> ProjectOverview:
    tasks = _ordered_tasks(workflow.tasks or [])
    completed_task_ids = {task.id for task in tasks if task.status == "completed"}
    ready, blocked, _waiting_on = _readiness(tasks, completed_task_ids)
    counts = _task_counts(tasks)
    actionable = [task for task in tasks if task.status != "cancelled"]
    progress = round(100 * counts.completed / len(actionable)) if actionable else 0
    validation = _validation(workflow)

    status = "planning"
    status_reason = "The project is being prepared."
    if workflow.execution_state.value == "failed" or workflow.execution_error:
        status = "attention"
        status_reason = workflow.execution_error or "The last planning attempt failed."
    elif workflow.execution_state.value in {"queued", "running"}:
        status = "planning"
        status_reason = "The plan is being prepared."
    elif workflow.execution_state.value == "needs_review":
        status = "awaiting_input"
        status_reason = "The plan needs your review before work continues."
    elif not tasks:
        status = "planning"
        status_reason = "No plan has been produced yet."
    elif not validation.valid:
        status = "attention"
        status_reason = "The plan has unresolved issues that need correction."
    elif counts.remaining == 0:
        status = "completed"
        status_reason = "All active tasks are complete."
    elif counts.active:
        status = "in_progress"
        status_reason = "Work is underway."
    elif blocked:
        status = "blocked"
        status_reason = "Some tasks are waiting on unfinished prerequisites."
    elif ready:
        status = "ready_to_begin"
        status_reason = "One or more tasks are ready to start."

    next_action = _recommendation(workflow, tasks)
    if next_action and next_action.status in {"rejected", "stale"}:
        next_action = None
    if next_action is None and validation.valid:
        next_action = _fallback_recommendation(workflow, tasks, ready, blocked)
    if not validation.valid:
        next_action = None

    next_milestone = None
    for task in tasks:
        if task.status not in {"completed", "cancelled"} and task.deliverable:
            next_milestone = MilestoneOverview(
                title=task.deliverable,
                task_title=_task_name(task),
                task_id=task.id,
            )
            break

    blockers = _group_dependency_blockers(tasks, completed_task_ids)
    if not validation.valid:
        for error in validation.errors:
            blockers.append(
                BlockerOverview(
                    title="Plan issue",
                    explanation=error,
                    action_needed="Review or revise the plan before starting affected work.",
                )
            )

    return ProjectOverview(
        status=status,
        status_label=status.replace("_", " ").title(),
        status_reason=status_reason,
        progress_percent=progress,
        task_counts=counts,
        next_action=next_action,
        next_milestone=next_milestone,
        blockers=blockers,
        documents=_documents(workflow),
        validation=validation,
        insights=_insights(workflow, tasks),
    )


def project_agent_state(workflow: WorkflowState) -> AgentState:
    """Expose only the fields needed by deterministic project-state nodes."""
    return {
        "workflow_id": workflow.workflow_id,
        "project_title": workflow.project_title,
        "original_goal": workflow.original_goal,
        "tasks": workflow.tasks,
        "completed_tasks": [task.id for task in workflow.tasks if task.status == "completed"],
        "plan_validation": workflow.plan_validation,
        "optimization": workflow.optimization,
        "recommendation": workflow.recommendation,
    }
