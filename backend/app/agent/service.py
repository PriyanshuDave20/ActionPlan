from uuid import uuid4
import threading
import time
import json
import boto3
import logging

from app.agent.graph import build_graph
from app.agent.project_view import build_project_overview
from app.agent.state import AgentState
from app.memory.interface import MemoryInterface
from app.models.work_request import WorkRequestInput, compile_work_request
from app.models.workflow import (
    WorkflowState,
    WorkflowSummary,
    WorkflowExecutionState,
    utc_now,
)
from app.config import get_settings

logger = logging.getLogger(__name__)

# Maximum claim cycles per workflow before execution is marked terminally
# FAILED. Keep in sync with the queue's maxReceiveCount (3): each retry
# redelivery consumes one receive, so a workflow that fails on every
# attempt is declared exhausted on the last delivery instead of ending up
# in the dead-letter queue as a silent surprise.
MAX_EXECUTION_ATTEMPTS = 3

# Delay before a local-development (daemon-thread) retry of a re-queued
# workflow. Mirrors the visibility delay an SQS redelivery would incur.
LOCAL_RETRY_DELAY_SECONDS = 1.0


class WorkflowNotFoundError(RuntimeError):
    """The requested workflow does not exist in persistent memory."""


class EnqueueError(RuntimeError):
    """The workflow could not be queued for background execution."""


class WorkflowExecutionExhausted(RuntimeError):
    """Execution failed on every allowed attempt; the workflow is terminally FAILED."""


class WorkflowBusyError(RuntimeError):
    """The workflow is queued or running and cannot be modified right now."""


def _project_title(payload: WorkRequestInput) -> str:
    return (payload.title or payload.goal).strip() or "Untitled project"


def _generate_workflow_id(title: str) -> str:
    slug = "".join(character for character in title.lower() if character.isalnum() or character.isspace())
    slug = "-".join(slug.split())[:40]
    return f"wf_{slug or 'goal'}_{uuid4().hex[:8]}"


def _worker_id() -> str:
    """Generate a unique worker ID for this process."""
    return f"worker-{uuid4().hex[:8]}"


def _send_workflow_job(queue_url: str, region: str, message: dict) -> str:
    """Send one workflow job message to SQS. Returns the SQS MessageId.

    Module-level so tests can stub SQS without touching AWS.
    """
    sqs = boto3.client("sqs", region_name=region)
    response = sqs.send_message(QueueUrl=queue_url, MessageBody=json.dumps(message))
    return response.get("MessageId", "")


class AgentService:
    def __init__(self, llm, retriever, memory: MemoryInterface) -> None:
        self.llm = llm
        self.retriever = retriever
        self.memory = memory
        self.graph = build_graph(llm, retriever, memory)
        self._worker_id = f"worker-{uuid4().hex[:8]}"

    # -- creation --------------------------------------------------

    def create_workflow(self, goal_or_input: str | WorkRequestInput) -> WorkflowState:
        """Create a new workflow in QUEUED state and return it immediately.

        The actual execution will be triggered asynchronously via the queue worker.
        """
        if isinstance(goal_or_input, str):
            payload = WorkRequestInput(goal=goal_or_input)
        else:
            payload = goal_or_input

        title = _project_title(payload)
        workflow_id = _generate_workflow_id(title)

        # Create workflow in QUEUED state, persisting the full request so
        # the record is self-contained (the worker can also rebuild the
        # payload without the queue message).
        workflow = WorkflowState(
            workflow_id=workflow_id,
            project_title=title,
            original_goal=payload.goal,
            work_request=compile_work_request(payload),
            execution_state=WorkflowExecutionState.QUEUED,
        )

        # Save the workflow to memory
        self.memory.save_workflow(workflow)

        # Trigger async execution (will be handled by queue worker)
        self._trigger_async_execution(workflow_id=workflow.workflow_id, payload=payload)

        return workflow

    def create_workflow_sync(self, goal_or_input: str | WorkRequestInput) -> WorkflowState:
        """Create and execute a workflow synchronously (for testing)."""
        if isinstance(goal_or_input, str):
            payload = WorkRequestInput(goal=goal_or_input)
        else:
            payload = goal_or_input

        title = _project_title(payload)
        workflow_id = _generate_workflow_id(title)

        workflow = WorkflowState(
            workflow_id=workflow_id,
            project_title=title,
            original_goal=payload.goal,
            work_request=compile_work_request(payload),
            execution_state=WorkflowExecutionState.QUEUED,
        )

        self.memory.save_workflow(workflow)

        # Execute synchronously
        return self._execute_workflow_sync(workflow_id, payload)

    def _trigger_async_execution(self, workflow_id: str, payload: WorkRequestInput) -> None:
        """Enqueue the workflow for background execution.

        In production (when WORKFLOW_QUEUE_URL is set), the complete validated
        request payload is sent to SQS. For local development without a queue,
        execution runs in a daemon thread as an explicitly configured fallback.

        The workflow is persisted (as QUEUED) before this call. If enqueueing
        fails, the workflow is transitioned to FAILED so no orphaned QUEUED
        record is left waiting for a worker that will never come, and the
        error is re-raised for the caller to surface.
        """
        settings = get_settings()
        queue_url = settings.workflow_queue_url

        if queue_url:
            message = {
                "workflow_id": workflow_id,
                "payload": payload.model_dump(mode="json"),
            }
            try:
                message_id = _send_workflow_job(queue_url, settings.aws_region, message)
            except Exception as exc:
                logger.error("Failed to enqueue workflow %s: %s", workflow_id, exc)
                self._persist_failure(workflow_id, payload.goal, f"Failed to enqueue workflow: {exc}")
                raise EnqueueError(f"Failed to enqueue workflow: {exc}") from exc
            logger.info("Queued workflow %s (MessageId=%s)", workflow_id, message_id)
            return

        # Local development fallback: daemon thread (never used in Lambda,
        # where WORKFLOW_QUEUE_URL is always configured). On failure the
        # record is re-queued by _handle_execution_failure (attempts remain)
        # and retried in a fresh daemon thread after a short delay, mirroring
        # SQS redelivery. When attempts are exhausted the record is persisted
        # FAILED (not QUEUED), so the QUEUED check below terminates the loop.
        # A "could not claim" failure leaves the record RUNNING (claim held
        # elsewhere), which also correctly skips the retry.
        def execute_in_background() -> None:
            try:
                self._execute_workflow_sync(workflow_id, payload)
            except Exception:
                logger.exception("Background execution failed for %s", workflow_id)
                workflow = self.memory.get_workflow(workflow_id)
                if workflow is not None and workflow.execution_state == (
                    WorkflowExecutionState.QUEUED
                ):
                    # Re-queued by _handle_execution_failure (attempts remain):
                    # retry in a fresh thread, mirroring SQS redelivery.
                    time.sleep(LOCAL_RETRY_DELAY_SECONDS)
                    threading.Thread(target=execute_in_background, daemon=True).start()

        thread = threading.Thread(target=execute_in_background, daemon=True)
        thread.start()

    def _enqueue_resumption(self, workflow: WorkflowState, message: dict) -> WorkflowState | None:
        """Re-queue a terminal workflow for another async pass (continue/rebuild).

        Persists the record as QUEUED before enqueueing (same ordering as
        creation) and returns the queued copy. Returns None when no queue is
        configured so the caller can execute inline. On enqueue failure the
        prior record is restored and EnqueueError is raised — unlike creation,
        a failed resume must not destroy the completed workflow.
        """
        settings = get_settings()
        queue_url = settings.workflow_queue_url
        if not queue_url:
            return None

        queued = workflow.model_copy(deep=True)
        queued.execution_state = WorkflowExecutionState.QUEUED
        queued.execution_error = None
        queued.execution_lock = None
        queued.claimed_at = None
        queued.version = workflow.version + 1
        queued.updated_at = utc_now()
        self.memory.save_workflow(queued)

        try:
            message_id = _send_workflow_job(queue_url, settings.aws_region, message)
        except Exception as exc:
            logger.error("Failed to enqueue resumption for %s: %s", workflow.workflow_id, exc)
            self.memory.save_workflow(workflow)
            raise EnqueueError(f"Failed to enqueue workflow: {exc}") from exc
        logger.info("Queued resumption for %s (MessageId=%s)", workflow.workflow_id, message_id)
        return queued

    def _persist_failure(self, workflow_id: str, goal: str, error: str) -> None:
        """Persist a terminal FAILED state with a safe error description."""
        workflow = self.memory.get_workflow(workflow_id)
        if workflow is None:
            workflow = WorkflowState(
                workflow_id=workflow_id,
                original_goal=goal,
                execution_state=WorkflowExecutionState.QUEUED,
            )
        workflow.execution_state = WorkflowExecutionState.FAILED
        workflow.execution_error = error
        self.memory.save_workflow(workflow)

    # -- execution -------------------------------------------------

    def _payload_from_record(self, workflow: WorkflowState) -> WorkRequestInput:
        """Rebuild the validated request from the persisted record."""
        request = workflow.work_request
        return WorkRequestInput(
            title=workflow.project_title,
            goal=workflow.original_goal,
            people_involved=request.people if request else [],
            deadline=request.deadline if request else None,
            priority=request.priority if request else "medium",
            current_status=request.current_status if request else None,
            constraints=request.constraints if request else [],
            resources=request.resources if request else [],
            success_criteria=request.success_criteria if request else [],
        )

    def _run_initial_graph(self, payload: WorkRequestInput, claimed: WorkflowState) -> AgentState:
        initial_state = {
            "workflow_id": claimed.workflow_id,
            "project_title": _project_title(payload),
            "original_goal": payload.goal,
            "work_request_input": payload,
            "incoming_completed_task_ids": [],
            "completed_tasks": [],
            "plan_revision_count": 0,
            "execution_metadata": dict(claimed.execution_metadata or {}),
        }
        return self.graph.invoke(initial_state)

    def _run_continue_graph(self, claimed: WorkflowState, completed_task_ids: list[str]) -> AgentState:
        state = self._to_agent_state(claimed)
        state["incoming_completed_task_ids"] = list(completed_task_ids)
        return self.graph.invoke(state)

    def _run_rebuild_graph(self, claimed: WorkflowState) -> AgentState:
        # Rebuild = full re-analysis. Start from a minimal state (identity,
        # request, completed tasks) so regenerated nodes — notably document
        # understanding, which reuses any pre-existing project_specification
        # — actually run against the current document/evidence context
        # instead of reusing stale analysis from the previous pass.
        state: AgentState = {
            "workflow_id": claimed.workflow_id,
            "project_title": claimed.project_title,
            "original_goal": claimed.original_goal,
            "work_request_input": self._payload_from_record(claimed),
            "incoming_completed_task_ids": [],
            "completed_tasks": claimed.completed_tasks,
            "execution_metadata": dict(claimed.execution_metadata or {}),
        }
        return self.graph.invoke(state)

    def _persist_outcome(self, claimed: WorkflowState, result: AgentState) -> WorkflowState:
        """Persist the terminal outcome of a successful graph run."""
        workflow = self._to_workflow_state(result)
        workflow.execution_state = (
            WorkflowExecutionState.NEEDS_REVIEW
            if (result.get("execution_metadata") or {}).get("plan_failed")
            else WorkflowExecutionState.COMPLETED
        )
        # The graph accumulates execution_metadata across nodes (merge
        # reducer in AgentState), seeded from the claimed record. Overlay the
        # claimed copy anyway so entries written concurrently during the run
        # (e.g. ingested documents) are never lost.
        workflow.execution_metadata = {
            **(claimed.execution_metadata or {}),
            **(workflow.execution_metadata or {}),
        }
        workflow.version = claimed.version + 1
        workflow.execution_error = None
        workflow.execution_lock = None
        workflow.claimed_at = None
        # COMPLETED is durable only once this save succeeds.
        self.memory.save_workflow(workflow)
        return workflow

    def _handle_execution_failure(self, claimed: WorkflowState, exc: Exception) -> None:
        """Persist failure state and decide retry vs terminal exhaustion.

        While attempts remain, the record is re-queued (error preserved, lock
        released) so the SQS redelivery can re-claim and re-run it. Once
        MAX_EXECUTION_ATTEMPTS is reached the record becomes terminally FAILED
        and WorkflowExecutionExhausted is raised so the worker acknowledges
        the message instead of letting it retry pointlessly.
        """
        attempts = claimed.execution_attempts or 0
        retry = claimed.model_copy(deep=True)
        retry.execution_lock = None
        retry.claimed_at = None
        retry.version = claimed.version + 1
        retry.updated_at = utc_now()
        retry.execution_error = str(exc)
        if attempts >= MAX_EXECUTION_ATTEMPTS:
            logger.error(
                "Workflow %s failed on all %d attempts: %s",
                claimed.workflow_id, attempts, exc,
            )
            retry.execution_state = WorkflowExecutionState.FAILED
            self.memory.save_workflow(retry)
            raise WorkflowExecutionExhausted(
                f"Workflow {claimed.workflow_id} failed after {attempts} attempts: {exc}"
            ) from exc
        logger.warning(
            "Workflow %s failed (attempt %d/%d); requeued for retry: %s",
            claimed.workflow_id, attempts, MAX_EXECUTION_ATTEMPTS, exc,
        )
        retry.execution_state = WorkflowExecutionState.QUEUED
        self.memory.save_workflow(retry)

    def _execute_workflow_sync(self, workflow_id: str, payload: WorkRequestInput) -> WorkflowState:
        """Claim and execute a workflow synchronously (local/testing path)."""
        claimed = self.memory.claim_workflow_for_execution(workflow_id, self._worker_id)
        if not claimed:
            raise RuntimeError(f"Could not claim workflow {workflow_id} for execution")
        return self._run_claimed(claimed, payload=payload)

    def _run_claimed(
        self,
        claimed: WorkflowState,
        payload: WorkRequestInput | None = None,
        completed_task_ids: list[str] | None = None,
        mode: str = "execute",
    ) -> WorkflowState:
        """Run the graph for an already-claimed workflow and persist the outcome."""
        try:
            if mode == "rebuild":
                result = self._run_rebuild_graph(claimed)
            elif completed_task_ids is not None:
                result = self._run_continue_graph(claimed, completed_task_ids)
            else:
                result = self._run_initial_graph(payload, claimed)
        except Exception as exc:
            logger.exception("Workflow %s execution failed", claimed.workflow_id)
            self._handle_execution_failure(claimed, exc)
            raise
        return self._persist_outcome(claimed, result)

    def execute_queued_workflow(
        self,
        workflow_id: str,
        payload: WorkRequestInput | None = None,
        completed_task_ids: list[str] | None = None,
        mode: str = "execute",
    ) -> WorkflowState | None:
        """Execute a queued workflow (called by the SQS worker).

        Uses the complete request payload delivered with the queue message
        when available; falls back to the persisted ``work_request`` so no
        user-provided field (people, deadline, priority, constraints,
        resources, success criteria) is silently discarded.

        ``mode`` selects the graph pass: ``execute`` (initial or continue via
        ``completed_task_ids``) or ``rebuild`` (full reassessment).

        Returns the completed workflow, or ``None`` when the workflow could
        not be claimed (duplicate delivery / fresh claim held elsewhere) — an
        idempotent skip. Raises :class:`WorkflowNotFoundError` for a missing
        record so the worker can treat it as a permanent failure instead of
        leaving a message to retry forever, and
        :class:`WorkflowExecutionExhausted` when all attempts were consumed.
        """
        workflow = self.memory.get_workflow(workflow_id)
        if workflow is None:
            raise WorkflowNotFoundError(f"Workflow {workflow_id} not found in persistent memory.")

        if payload is None:
            payload = self._payload_from_record(workflow)

        claimed = self.memory.claim_workflow_for_execution(workflow_id, self._worker_id)
        if not claimed:
            # Duplicate SQS delivery or another worker holds a fresh claim.
            logger.info("Workflow %s not claimable; skipping.", workflow_id)
            return None
        return self._run_claimed(claimed, payload=payload, completed_task_ids=completed_task_ids, mode=mode)

    # -- resumption (continue / rebuild) ---------------------------

    def continue_workflow(
        self,
        workflow_id: str | WorkflowState,
        completed_task_ids: list[str] | None = None,
    ) -> WorkflowState | None:
        """Resume a terminal workflow with newly completed task ids.

        With a queue configured the work is enqueued and the QUEUED record is
        returned immediately; without one (local dev) the graph runs inline.
        Raises :class:`WorkflowBusyError` when the workflow is queued/running,
        and :class:`EnqueueError` when queueing fails (the record keeps its
        prior terminal state in that case).
        """
        if isinstance(workflow_id, str):
            workflow = self.memory.get_workflow(workflow_id)
            if workflow is None:
                return None
        else:
            workflow = workflow_id

        if workflow.execution_state in (WorkflowExecutionState.QUEUED, WorkflowExecutionState.RUNNING):
            raise WorkflowBusyError(
                f"Workflow {workflow.workflow_id} is {workflow.execution_state.value}; "
                "wait for the current execution to finish."
            )

        task_ids = list(completed_task_ids or [])
        queued = self._enqueue_resumption(
            workflow,
            {"workflow_id": workflow.workflow_id, "completed_task_ids": task_ids},
        )
        if queued is not None:
            return queued
        return self._resume_inline(workflow, task_ids, mode="execute")

    def rebuild_workflow(self, workflow: WorkflowState) -> WorkflowState:
        """Re-run analysis for an existing workflow, preserving its identity and attachments.

        Async when a queue is configured; inline otherwise. Same error
        contract as :meth:`continue_workflow`.
        """
        if workflow.execution_state in (WorkflowExecutionState.QUEUED, WorkflowExecutionState.RUNNING):
            raise WorkflowBusyError(
                f"Workflow {workflow.workflow_id} is {workflow.execution_state.value}; "
                "wait for the current execution to finish."
            )

        queued = self._enqueue_resumption(
            workflow,
            {"workflow_id": workflow.workflow_id, "mode": "rebuild"},
        )
        if queued is not None:
            return queued
        return self._resume_inline(workflow, [], mode="rebuild")

    def _resume_inline(self, workflow: WorkflowState, completed_task_ids: list[str], mode: str) -> WorkflowState:
        """Synchronous continue/rebuild: requeue, claim, run, persist."""
        queued = workflow.model_copy(deep=True)
        queued.execution_state = WorkflowExecutionState.QUEUED
        queued.execution_error = None
        queued.execution_lock = None
        queued.claimed_at = None
        queued.version = workflow.version + 1
        queued.updated_at = utc_now()
        self.memory.save_workflow(queued)

        claimed = self.memory.claim_workflow_for_execution(queued.workflow_id, self._worker_id)
        if not claimed:
            raise WorkflowBusyError(
                f"Workflow {queued.workflow_id} could not be claimed for execution."
            )
        return self._run_claimed(claimed, completed_task_ids=completed_task_ids, mode=mode)

    def get_workflow(self, workflow_id: str) -> WorkflowState | None:
        return self.memory.get_workflow(workflow_id)

    def list_workflows(self) -> list[WorkflowSummary]:
        return [
            _to_summary(workflow)
            for workflow in self.memory.list_workflows()
        ]

    @staticmethod
    def _to_agent_state(workflow: WorkflowState) -> AgentState:
        state: AgentState = {
            "workflow_id": workflow.workflow_id,
            "project_title": workflow.project_title,
            "original_goal": workflow.original_goal,
            "work_request": workflow.work_request,
            "work_request_input": None,
            "project_specification": workflow.project_specification,
            "objective_analysis": workflow.objective_analysis,
            "goal_analysis": workflow.goal_analysis,
            "planner_steps": workflow.planner_steps,
            "procedure_analysis": workflow.procedure_analysis,
            "procedures": workflow.procedures,
            "requirements": workflow.requirements,
            "candidate_plan": workflow.candidate_plan,
            "plan_validation": workflow.plan_validation,
            "plan_revision_count": workflow.plan_revision_count,
            "optimization": workflow.optimization,
            "tasks": workflow.tasks,
            "completed_tasks": workflow.completed_tasks,
            "blocked_tasks": workflow.blocked_tasks,
            "current_task": workflow.current_task,
            "current_state": workflow.current_state,
            "function_definitions": workflow.function_definitions,
            "retrieved_documents": workflow.retrieved_documents,
            "targeted_evidence": workflow.targeted_evidence,
            "targeted_by_requirement": workflow.targeted_by_requirement,
            "detected_blockers": workflow.detected_blockers,
            "recommendation": workflow.recommendation,
            "memory_context": workflow.memory_context,
            "execution_metadata": workflow.execution_metadata,
        }
        return state

    @staticmethod
    def _to_workflow_state(state: AgentState) -> WorkflowState:
        mapping = {
            "project_title": "project_title",
            "work_request": "work_request",
            "project_specification": "project_specification",
            "objective_analysis": "objective_analysis",
            "goal_analysis": "goal_analysis",
            "planner_steps": "planner_steps",
            "procedure_analysis": "procedure_analysis",
            "procedures": "procedures",
            "requirements": "requirements",
            "candidate_plan": "candidate_plan",
            "plan_validation": "plan_validation",
            "plan_revision_count": "plan_revision_count",
            "optimization": "optimization",
            "tasks": "tasks",
            "completed_tasks": "completed_tasks",
            "blocked_tasks": "blocked_tasks",
            "current_task": "current_task",
            "current_state": "current_state",
            "function_definitions": "function_definitions",
            "retrieved_documents": "retrieved_documents",
            "targeted_evidence": "targeted_evidence",
            "targeted_by_requirement": "targeted_by_requirement",
            "detected_blockers": "detected_blockers",
            "recommendation": "recommendation",
            "memory_context": "memory_context",
            "execution_metadata": "execution_metadata",
        }
        workflow = WorkflowState(
            workflow_id=state.get("workflow_id", ""),
            project_title=state.get("project_title"),
            original_goal=state.get("original_goal", ""),
        )
        for state_key, workflow_key in mapping.items():
            value = state.get(state_key)
            if value is not None:
                setattr(workflow, workflow_key, value)
        return workflow


def _to_summary(workflow: WorkflowState) -> WorkflowSummary:
    work_request = workflow.work_request
    overview = build_project_overview(workflow)
    return WorkflowSummary(
        workflow_id=workflow.workflow_id,
        title=workflow.project_title or workflow.original_goal,
        goal=workflow.original_goal,
        updated_at=workflow.updated_at,
        deadline=work_request.deadline if work_request else None,
        priority=(work_request.priority or "medium") if work_request else "medium",
        execution_state=workflow.execution_state.value,
        project_status=overview.status,
        progress_percent=overview.progress_percent,
        total_tasks=len(workflow.tasks),
        completed_tasks=len([
            task for task in workflow.tasks if task.status == "completed"
        ]),
        blocker_count=len(workflow.detected_blockers),
        recommendation_action=(
            workflow.recommendation.action if workflow.recommendation else None
        ),
    )
