from typing import Protocol

from app.models.workflow import WorkflowState, WorkflowSummary


class MemoryInterface(Protocol):
    def save_workflow(self, workflow: WorkflowState) -> None:
        ...

    def get_workflow(self, workflow_id: str) -> WorkflowState | None:
        ...

    def list_workflows(self) -> list[WorkflowState]:
        ...

    def set_long_term_memory(self, key: str, value: str) -> None:
        ...

    def get_long_term_memory(self, key: str) -> str | None:
        ...

    def summarize(self) -> WorkflowSummary | None:
        ...

    def claim_workflow_for_execution(self, workflow_id: str, worker_id: str) -> WorkflowState | None:
        """Atomically claim a workflow for execution.

        Claims QUEUED workflows, and RUNNING workflows whose claim is stale
        (worker crash takeover). Returns the claimed workflow, or None when
        the workflow doesn't exist or is held by a fresh claim.
        """
        ...

    def set_idempotency_key(self, key: str, workflow_id: str) -> bool:
        """Atomically record an idempotency key. Returns False if it already exists."""
        ...

    def get_idempotency_workflow_id(self, key: str) -> str | None:
        """Return the workflow id recorded for an idempotency key, if any."""
        ...