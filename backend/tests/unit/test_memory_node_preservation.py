"""Regression tests for mid-run execution-field preservation.

The final memory node rewrites the workflow record from graph state. It
must carry execution bookkeeping (execution_state/lock/claimed_at/
attempts/version) forward from the durable record — dropping it would
regress a RUNNING record to QUEUED/version 1 mid-run and release the
execution lock, opening a double-execution window on SQS redelivery.
"""

from app.agent.nodes.memory import update_memory_node
from app.memory.local import LocalMemoryStore
from app.models.task import Task
from app.models.workflow import WorkflowState, WorkflowExecutionState, utc_now


def _task(task_id: str) -> Task:
    return Task(id=task_id, description="Do it")


def _durable_running_record(memory, workflow_id: str) -> None:
    memory.save_workflow(WorkflowState(
        workflow_id=workflow_id,
        original_goal="Ship the thing",
        execution_state=WorkflowExecutionState.RUNNING,
        execution_lock="worker-1",
        claimed_at=utc_now(),
        execution_attempts=2,
        version=5,
    ))


def test_mid_run_save_preserves_execution_bookkeeping(tmp_path):
    memory = LocalMemoryStore(tmp_path)
    _durable_running_record(memory, "wf-mid")

    state = {
        "workflow_id": "wf-mid",
        "original_goal": "Ship the thing",
        "tasks": [_task("t1")],
        # Note: no execution_state / version / lock in graph state.
    }
    update_memory_node(state, memory)

    stored = memory.get_workflow("wf-mid")
    assert stored is not None
    assert stored.execution_state == WorkflowExecutionState.RUNNING
    assert stored.execution_lock == "worker-1"
    assert stored.claimed_at is not None
    assert stored.execution_attempts == 2
    assert stored.version == 5


def test_mid_run_save_still_writes_analysis_fields(tmp_path):
    memory = LocalMemoryStore(tmp_path)
    _durable_running_record(memory, "wf-mid2")

    state = {
        "workflow_id": "wf-mid2",
        "original_goal": "Ship the thing",
        "objective_analysis": {"summary": "analyzed"},
        "tasks": [_task("t1")],
    }
    update_memory_node(state, memory)

    stored = memory.get_workflow("wf-mid2")
    assert stored is not None
    assert stored.objective_analysis == {"summary": "analyzed"}
    assert len(stored.tasks) == 1
    assert stored.execution_state == WorkflowExecutionState.RUNNING
