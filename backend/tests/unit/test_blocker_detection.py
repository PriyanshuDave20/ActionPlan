from app.agent.nodes.blocker_detection import detect_blocker_node
from app.models.task import Task


def _task(task_id: str, dependencies: list[str]) -> Task:
    return Task(id=task_id, description=task_id, dependencies=dependencies)


def test_dependency_blockers_are_grouped_by_prerequisite():
    state = {
        "tasks": [
            _task("task_1", []),
            _task("task_2", ["task_1"]),
            _task("task_3", ["task_1"]),
        ],
        "completed_tasks": [],
    }

    result = detect_blocker_node(state)

    dependency_blockers = [item for item in result["detected_blockers"] if item.type == "dependency"]
    assert len(dependency_blockers) == 1
    assert dependency_blockers[0].affected_task_ids == ["task_2", "task_3"]
    assert result["blocked_tasks"] == ["task_1", "task_2", "task_3"]
