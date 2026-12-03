from app.agent.state import AgentState


def state_analysis_node(state: AgentState) -> AgentState:
    tasks = state.get("tasks", [])
    completed = [task for task in tasks if task.status == "completed"]
    cancelled = [task for task in tasks if task.status == "cancelled"]
    active_total = len(tasks) - len(cancelled)
    pending = [
        task for task in tasks if task.status not in {"completed", "cancelled"}
    ]
    progress = round((len(completed) / active_total) * 100) if active_total else 0

    if not tasks:
        status = "No plan has been produced yet."
    elif pending:
        status = f"Your project plan is underway — {len(completed)} of {active_total} active steps are complete."
    else:
        status = "All active work is complete."

    return {
        "current_state": {
            "status": status,
            "progress": progress,
            "completed_task_ids": [task.id for task in completed],
            "pending_task_ids": [task.id for task in pending],
        },
        "execution_metadata": {"state_analysis": "completed"},
    }
