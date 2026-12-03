from app.agent.state import AgentState


def execute_plan_node(state: AgentState) -> AgentState:
    tasks = state.get("tasks", [])
    completed_ids = set(state.get("completed_tasks", []))

    for task in tasks:
        if task.id in completed_ids:
            task.status = "completed"

    by_id = {task.id: task for task in tasks}
    completed_ids = {task.id for task in tasks if task.status == "completed"}
    current_task = None
    for task in tasks:
        if task.status in {"completed", "cancelled"}:
            continue
        dependencies_complete = all(
            by_id[dependency].status == "completed"
            for dependency in task.dependencies
            if dependency in by_id
        )
        if dependencies_complete:
            task.readiness = "ready"
            if task.status == "pending":
                task.status = "ready"
            current_task = current_task or task.id
        else:
            task.readiness = "waiting"
            if task.status == "ready":
                task.status = "pending"

    return {
        "tasks": tasks,
        "current_task": current_task,
        "execution_metadata": {"execution": "completed"},
    }
