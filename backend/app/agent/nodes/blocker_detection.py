from collections import defaultdict
from app.agent.state import AgentState
from app.models.workflow import Blocker


def detect_blocker_node(state: AgentState) -> AgentState:
    blockers: list[Blocker] = []
    by_id = {task.id: task for task in state.get("tasks", [])}
    completed = set(state.get("completed_tasks", []))

    waiting: defaultdict[str, list] = defaultdict(list)
    for task in state.get("tasks", []):
        if task.status in {"completed", "cancelled"}:
            continue
        for dependency in task.dependencies:
            prerequisite = by_id.get(dependency)
            if prerequisite and dependency not in completed and prerequisite.status != "completed":
                waiting[dependency].append(task)

    for dependency, affected in waiting.items():
        prerequisite = by_id[dependency]
        prerequisite_name = prerequisite.title or prerequisite.description
        affected_names = [task.title or task.description for task in affected]
        blockers.append(
            Blocker(
                task_id=dependency,
                type="dependency",
                message=(
                    f"{len(affected)} task{'s' if len(affected) != 1 else ''} cannot start until "
                    f"'{prerequisite_name}' is complete."
                ),
                affected_task_ids=[task.id for task in affected],
            )
        )

    validation = state.get("plan_validation")
    if validation and not validation.valid:
        for issue in validation.errors:
            blockers.append(
                Blocker(task_id=issue.task_id or "", type="plan", message=issue.message)
            )

    uncovered = []
    covered = set()
    for task in state.get("tasks", []):
        covered.update(task.requirement_ids or [])

    for requirement in state.get("requirements", []):
        if requirement.id not in covered:
            uncovered.append(requirement.id)
    if uncovered:
        blockers.append(
            Blocker(
                task_id="",
                type="coverage",
                message=(
                    f"Plan does not cover requirement(s): {', '.join(sorted(uncovered))}."
                ),
            )
        )

    blocked = {
        task_id
        for blocker in blockers
        if blocker.type == "dependency"
        for task_id in ([blocker.task_id] + blocker.affected_task_ids)
    }

    return {
        "detected_blockers": blockers,
        "blocked_tasks": sorted(blocked),
        "execution_metadata": {"blocker_detection": "completed"},
    }
