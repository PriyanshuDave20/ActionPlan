"""Local daemon-thread execution retry tests.

Without WORKFLOW_QUEUE_URL, ``AgentService.create_workflow`` executes the
graph in a daemon thread. When the graph fails mid-run,
``_handle_execution_failure`` re-queues the record (attempts remaining) —
the background execution must mirror SQS redelivery by scheduling a fresh
thread to re-claim and re-run it, instead of leaving the workflow stuck in
QUEUED forever. When attempts are exhausted the record is persisted FAILED
and no retry may happen.
"""

import time

import pytest

import app.agent.service as service_module
from app.agent.service import AgentService
from app.config import Settings
from app.llm.provider import MockLLMProvider
from app.memory.local import LocalMemoryStore
from app.models.workflow import WorkflowExecutionState
from app.rag.embeddings import LocalHashEmbeddings
from app.rag.vector_store import LocalVectorStore, VectorRetriever


class FlakyGraph:
    """Graph stub that fails the first N invocations, then delegates."""

    def __init__(self, real, failures: int) -> None:
        self._real = real
        self.failures_remaining = failures
        self.calls = 0

    def invoke(self, state):
        self.calls += 1
        if self.failures_remaining > 0:
            self.failures_remaining -= 1
            raise RuntimeError("simulated transient graph failure")
        return self._real.invoke(state)


@pytest.fixture
def local_service(monkeypatch, tmp_path):
    """AgentService with no queue configured (local daemon-thread fallback).

    ``persisted_states`` records the execution_state of every successful
    save_workflow call (including those made by the background thread), so
    tests can wait for a terminal state and only then read the record: the
    marker is appended after the write completes, so observing it guarantees
    the JSON file is current and no further writes are pending (avoiding an
    os.replace race with concurrent readers on Windows).
    """
    memory = LocalMemoryStore(tmp_path)
    retriever = VectorRetriever(LocalVectorStore(tmp_path / "vectors.json"), LocalHashEmbeddings())
    service = AgentService(MockLLMProvider(), retriever, memory)

    settings = Settings(
        data_dir=tmp_path,
        embedding_model="hash:local",
        workflow_queue_url=None,
    )
    monkeypatch.setattr(service_module, "get_settings", lambda: settings)
    # Keep the retry loop fast; production uses the module default (1.0s).
    monkeypatch.setattr(service_module, "LOCAL_RETRY_DELAY_SECONDS", 0)

    persisted_states: list[WorkflowExecutionState] = []
    original_save = memory.save_workflow

    def tracking_save(workflow):
        result = original_save(workflow)
        persisted_states.append(workflow.execution_state)
        return result

    memory.save_workflow = tracking_save  # type: ignore[method-assign]
    return service, memory, persisted_states


def _await_state(
    states: list[WorkflowExecutionState],
    target: WorkflowExecutionState,
    timeout: float = 5.0,
) -> bool:
    """Wait until a terminal execution_state has been persisted."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if target in states:
            return True
        time.sleep(0.02)
    return False


def test_background_execution_retries_requeued_workflow(local_service):
    """A transient failure re-queues the record; a fresh thread completes it."""
    service, memory, persisted_states = local_service
    service.graph = FlakyGraph(service.graph, failures=1)  # type: ignore[assignment]

    workflow = service.create_workflow("Retry me locally")
    assert _await_state(persisted_states, WorkflowExecutionState.COMPLETED)

    stored = memory.get_workflow(workflow.workflow_id)
    assert stored is not None
    assert stored.execution_state == WorkflowExecutionState.COMPLETED
    assert stored.execution_error is None
    # Exactly two executions happened: the failed first attempt and the
    # successful retry (no duplicated claims, no infinite retry loop).
    assert service.graph.calls == 2  # type: ignore[attr-defined]


def test_background_execution_stops_after_attempts_exhausted(local_service):
    """A permanently failing workflow ends FAILED with no further retries."""
    service, memory, persisted_states = local_service
    service.graph = FlakyGraph(service.graph, failures=99)  # type: ignore[assignment]

    workflow = service.create_workflow("Doomed locally")
    assert _await_state(persisted_states, WorkflowExecutionState.FAILED)

    stored = memory.get_workflow(workflow.workflow_id)
    assert stored is not None
    assert stored.execution_state == WorkflowExecutionState.FAILED
    assert "simulated transient graph failure" in (stored.execution_error or "")
    assert stored.execution_lock is None
    # One claim per attempt: the retry loop stopped at the attempt budget.
    max_attempts = service_module.MAX_EXECUTION_ATTEMPTS
    assert service.graph.calls == max_attempts  # type: ignore[attr-defined]
    assert stored.execution_attempts == max_attempts
