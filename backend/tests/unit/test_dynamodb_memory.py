"""Unit tests for the DynamoDB memory store against a stubbed table.

Covers the claim contract (QUEUED claimable, stale-RUNNING takeover,
fresh-RUNNING rejection, legacy records without claimed_at unstuck,
attempt counting), transient-vs-missing error narrowing in reads, and
the atomic idempotency key primitives. boto3 is stubbed out so no AWS
credentials or network access are needed.
"""

from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError

from app.memory.dynamodb import DynamoDBMemoryStore
from app.models.workflow import WorkflowState, WorkflowExecutionState


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "StubOperation")


class StubTable:
    """Minimal Table double implementing just the operations the store uses.

    The claim condition is evaluated with the documented semantics of the
    real ConditionExpression: claimable iff state == queued, or state ==
    running with a missing (legacy) or stale claimed_at.
    """

    def __init__(self):
        self.items: dict[str, dict] = {}

    def put_item(self, Item, ConditionExpression=None, **kwargs):
        key = Item["workflow_id"]
        if ConditionExpression == "attribute_not_exists(workflow_id)" and key in self.items:
            raise _client_error("ConditionalCheckFailedException")
        self.items[key] = dict(Item)

    def get_item(self, Key, **kwargs):
        item = self.items.get(Key["workflow_id"])
        return {"Item": dict(item)} if item else {}

    def update_item(self, Key, UpdateExpression=None, ConditionExpression=None,
                    ExpressionAttributeValues=None, ReturnValues=None, **kwargs):
        key = Key["workflow_id"]
        item = self.items.get(key)
        if item is None:
            raise _client_error("ResourceNotFoundException")
        if ConditionExpression and not self._claimable(item, ExpressionAttributeValues):
            raise _client_error("ConditionalCheckFailedException")
        values = ExpressionAttributeValues or {}
        item["execution_state"] = values[":running"]
        item["execution_lock"] = values[":lock"]
        item["claimed_at"] = values[":now"]
        item["updated_at"] = values[":now"]
        item["execution_attempts"] = item.get("execution_attempts", 0) + 1
        return {"Attributes": dict(item)}

    @staticmethod
    def _claimable(item, values) -> bool:
        state = item.get("execution_state")
        if state == values[":queued"]:
            return True
        if state != values[":running"]:
            return False
        claimed_at = item.get("claimed_at")
        if claimed_at is None:
            return True  # legacy record: worker crashed before stamping
        return claimed_at < values[":cutoff"]


class StubDynamoDB:
    def __init__(self, table):
        self._table = table

    def Table(self, name):  # noqa: N802 - boto3 API shape
        return self._table


@pytest.fixture
def store(monkeypatch):
    table = StubTable()
    monkeypatch.setattr(boto3, "resource", lambda *a, **kw: StubDynamoDB(table))
    return DynamoDBMemoryStore(region_name="us-east-2", table_name="stub", claim_stale_seconds=300)


def _workflow(workflow_id: str, state: WorkflowExecutionState, **extra) -> WorkflowState:
    return WorkflowState(workflow_id=workflow_id, original_goal="g", execution_state=state, **extra)


class TestClaim:
    def test_claims_queued_workflow(self, store):
        store.save_workflow(_workflow("wf1", WorkflowExecutionState.QUEUED))
        claimed = store.claim_workflow_for_execution("wf1", "worker-a")
        assert claimed is not None
        assert claimed.execution_state == WorkflowExecutionState.RUNNING
        assert claimed.execution_lock == "worker-a"
        assert claimed.claimed_at is not None
        assert claimed.execution_attempts == 1

    def test_rejects_fresh_running_claim(self, store):
        store.save_workflow(_workflow("wf2", WorkflowExecutionState.QUEUED))
        assert store.claim_workflow_for_execution("wf2", "worker-a") is not None
        # A second worker (or duplicate delivery) must not steal a fresh claim.
        assert store.claim_workflow_for_execution("wf2", "worker-b") is None

    def test_takes_over_stale_running_claim(self, store):
        stale = datetime.now(timezone.utc) - timedelta(seconds=400)
        store.save_workflow(_workflow(
            "wf3", WorkflowExecutionState.RUNNING,
            execution_lock="dead-worker", claimed_at=stale, execution_attempts=1,
        ))
        claimed = store.claim_workflow_for_execution("wf3", "worker-b")
        assert claimed is not None
        assert claimed.execution_lock == "worker-b"
        assert claimed.execution_attempts == 2

    def test_unsticks_legacy_running_without_claimed_at(self, store):
        store.save_workflow(_workflow(
            "wf4", WorkflowExecutionState.RUNNING, execution_lock="old-worker",
        ))
        claimed = store.claim_workflow_for_execution("wf4", "worker-b")
        assert claimed is not None
        assert claimed.execution_lock == "worker-b"

    def test_missing_workflow_returns_none(self, store):
        assert store.claim_workflow_for_execution("ghost", "worker-a") is None


class TestErrorNarrowing:
    def test_missing_item_returns_none(self, store):
        assert store.get_workflow("ghost") is None

    def test_transient_client_error_raises(self, store, monkeypatch):
        def boom(*args, **kwargs):
            raise _client_error("ThrottlingException")

        monkeypatch.setattr(store.table, "get_item", boom)
        # A throttled read must surface as an exception (so SQS retries the
        # message) rather than being misread as 'workflow missing'.
        with pytest.raises(ClientError):
            store.get_workflow("any")


class TestIdempotency:
    def test_set_is_atomic_first_write_wins(self, store):
        assert store.set_idempotency_key("k1", "wf-a") is True
        assert store.set_idempotency_key("k1", "wf-b") is False
        assert store.get_idempotency_workflow_id("k1") == "wf-a"

    def test_unknown_key_returns_none(self, store):
        assert store.get_idempotency_workflow_id("missing") is None
