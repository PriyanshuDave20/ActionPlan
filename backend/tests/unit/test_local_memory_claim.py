"""Claim-takeover parity tests for the local memory store.

The LocalMemoryStore must mirror the DynamoDB claim contract so local
development behaves like production: QUEUED claimable, stale-RUNNING
takeover, fresh-RUNNING rejection, legacy records (no claimed_at)
unstuck, and attempt counting.
"""

from datetime import timedelta

from app.memory.local import LocalMemoryStore
from app.models.workflow import WorkflowState, WorkflowExecutionState, utc_now


def _store(tmp_path, stale_seconds: int = 300) -> LocalMemoryStore:
    return LocalMemoryStore(tmp_path, claim_stale_seconds=stale_seconds)


def _saved(store, workflow_id: str, state: WorkflowExecutionState, **extra) -> WorkflowState:
    workflow = WorkflowState(workflow_id=workflow_id, original_goal="g", execution_state=state, **extra)
    store.save_workflow(workflow)
    return workflow


def test_claims_queued(tmp_path):
    store = _store(tmp_path)
    _saved(store, "wf1", WorkflowExecutionState.QUEUED)
    claimed = store.claim_workflow_for_execution("wf1", "worker-a")
    assert claimed is not None
    assert claimed.execution_state == WorkflowExecutionState.RUNNING
    assert claimed.execution_lock == "worker-a"
    assert claimed.execution_attempts == 1


def test_rejects_fresh_running(tmp_path):
    store = _store(tmp_path)
    _saved(store, "wf2", WorkflowExecutionState.QUEUED)
    store.claim_workflow_for_execution("wf2", "worker-a")
    assert store.claim_workflow_for_execution("wf2", "worker-b") is None


def test_takes_over_stale_running(tmp_path):
    store = _store(tmp_path)
    stale = utc_now() - timedelta(seconds=400)
    _saved(store, "wf3", WorkflowExecutionState.RUNNING,
           execution_lock="dead-worker", claimed_at=stale, execution_attempts=1)
    claimed = store.claim_workflow_for_execution("wf3", "worker-b")
    assert claimed is not None
    assert claimed.execution_lock == "worker-b"
    assert claimed.execution_attempts == 2


def test_unsticks_legacy_running_without_claimed_at(tmp_path):
    store = _store(tmp_path)
    _saved(store, "wf4", WorkflowExecutionState.RUNNING, execution_lock="old-worker")
    claimed = store.claim_workflow_for_execution("wf4", "worker-b")
    assert claimed is not None
    assert claimed.execution_lock == "worker-b"


def test_missing_workflow_returns_none(tmp_path):
    store = _store(tmp_path)
    assert store.claim_workflow_for_execution("ghost", "worker-a") is None
