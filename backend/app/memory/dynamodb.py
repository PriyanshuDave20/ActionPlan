import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from app.config import Settings
from app.models.workflow import WorkflowState, WorkflowExecutionState

_PRIMARY_KEY = "workflow_id"
_EXECUTION_LOCK_KEY = "execution_lock"
_NOT_FOUND_CODES = {"ResourceNotFoundException"}


def _floats_to_decimal(value):
    """Recursively convert floats to Decimal for the DynamoDB serializer.

    boto3 rejects Python floats; extracted project specifications carry
    float confidence values, so they must be Decimal before PutItem.
    """
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {key: _floats_to_decimal(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_floats_to_decimal(item) for item in value]
    return value


def _is_not_found(error: ClientError) -> bool:
    """True only when the error means 'the item/table does not exist'.

    Any other ClientError (provisioned throughput, throttling, auth,
    network-derived 5xx) is transient: callers must see it raised so jobs
    are retried by SQS instead of being silently dropped as 'missing'.
    """
    return error.response.get("Error", {}).get("Code") in _NOT_FOUND_CODES


class DynamoDBMemoryStore:
    """AWS DynamoDB-backed memory store."""

    def __init__(
        self,
        region_name: str,
        table_name: str,
        *,
        endpoint_url: str | None = None,
        claim_stale_seconds: int = 300,
    ) -> None:
        self.table_name = table_name
        self.region_name = region_name
        self.claim_stale_seconds = claim_stale_seconds
        client_kwargs = {"region_name": region_name}
        if endpoint_url:
            client_kwargs["endpoint_url"] = endpoint_url
        self.dynamodb = boto3.resource("dynamodb", **client_kwargs)
        self.table = self.dynamodb.Table(table_name)

    def ensure_table(self) -> None:
        existing = None
        try:
            existing = self.dynamodb.Table(table_name=self.table_name).table_status
        except ClientError as error:
            if _is_not_found(error):
                existing = None
            else:
                raise
        if existing is not None:
            return
        try:
            self.dynamodb.create_table(
                TableName=self.table_name,
                KeySchema=[
                    {"AttributeName": _PRIMARY_KEY, "KeyType": "HASH"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": _PRIMARY_KEY, "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
        except ClientError as error:
            # Table already created by a concurrent start-up is fine.
            if not _is_not_found(error) and error.response.get("Error", {}).get("Code") != "ResourceInUseException":
                raise

    def save_workflow(self, workflow: WorkflowState) -> None:
        payload = workflow.model_dump(mode="json")
        payload["updated_at"] = payload.get("updated_at") or workflow.updated_at.isoformat()
        self.table.put_item(Item=_floats_to_decimal(payload))

    def get_workflow(self, workflow_id: str) -> WorkflowState | None:
        try:
            response = self.table.get_item(Key={_PRIMARY_KEY: workflow_id})
        except ClientError as error:
            if _is_not_found(error):
                return None
            raise
        item = response.get("Item")
        if not item:
            return None
        return WorkflowState.model_validate(item)

    def list_workflows(self) -> list[WorkflowState]:
        workflows: list[WorkflowState] = []
        kwargs = {}
        while True:
            response = self.table.scan(**kwargs)
            for item in response.get("Items", []):
                try:
                    workflows.append(WorkflowState.model_validate(item))
                except Exception:
                    continue
            last = response.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        workflows.sort(key=lambda workflow: workflow.updated_at, reverse=True)
        return workflows

    def set_long_term_memory(self, key: str, value: str) -> None:
        payload = {
            _PRIMARY_KEY: f"memory::{key}",
            "memory_key": key,
            "memory_value": value,
        }
        self.table.put_item(Item=payload)

    def get_long_term_memory(self, key: str) -> str | None:
        try:
            response = self.table.get_item(Key={_PRIMARY_KEY: f"memory::{key}"})
        except ClientError as error:
            if _is_not_found(error):
                return None
            raise
        item = response.get("Item")
        if not item:
            return None
        return item.get("memory_value")

    def summarize(self):
        workflows = self.list_workflows()
        if not workflows:
            return None
        from app.agent.service import _to_summary

        return _to_summary(workflows[0])

    def set_idempotency_key(self, key: str, workflow_id: str) -> bool:
        """Atomically claim an idempotency key; False when it already exists.

        The item's primary key is ``idempotency::<key>``; the referenced
        workflow is stored in ``target_workflow_id`` (the item must not
        carry a ``workflow_id`` attribute, which IS the table's primary
        key — a duplicate dict key would clobber the idempotency partition
        and collide with real workflow records).
        """
        try:
            self.table.put_item(
                Item={
                    _PRIMARY_KEY: f"idempotency::{key}",
                    "idempotency_key": key,
                    "target_workflow_id": workflow_id,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                ConditionExpression="attribute_not_exists(workflow_id)",
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def get_idempotency_workflow_id(self, key: str) -> str | None:
        try:
            response = self.table.get_item(Key={_PRIMARY_KEY: f"idempotency::{key}"})
        except ClientError as error:
            if _is_not_found(error):
                return None
            raise
        item = response.get("Item")
        if not item:
            return None
        return item.get("target_workflow_id")

    def claim_workflow_for_execution(self, workflow_id: str, worker_id: str) -> WorkflowState | None:
        """Atomically claim a workflow for execution.

        Claims QUEUED workflows. Also takes over RUNNING workflows whose
        claim has gone stale (older than ``claim_stale_seconds`` or missing
        ``claimed_at`` entirely — the legacy/worker-crashed case), so a
        worker that died mid-run never bricks a workflow.

        Returns the claimed workflow, None when the record doesn't exist or
        a fresh claim is held. Each successful claim increments
        ``execution_attempts`` and stamps ``claimed_at``/``execution_lock``.
        """
        now = datetime.now(timezone.utc)
        stale_cutoff = (now - timedelta(seconds=self.claim_stale_seconds)).isoformat()
        try:
            response = self.table.update_item(
                Key={_PRIMARY_KEY: workflow_id},
                UpdateExpression=(
                    "SET execution_state = :running, execution_lock = :lock, "
                    "claimed_at = :now, updated_at = :now, "
                    "execution_attempts = if_not_exists(execution_attempts, :zero) + :one"
                ),
                ConditionExpression=(
                    "execution_state = :queued OR ("
                    "execution_state = :running AND ("
                    "attribute_not_exists(claimed_at) OR claimed_at < :cutoff))"
                ),
                ExpressionAttributeValues={
                    ":running": WorkflowExecutionState.RUNNING.value,
                    ":queued": WorkflowExecutionState.QUEUED.value,
                    ":lock": worker_id,
                    ":now": now.isoformat(),
                    ":cutoff": stale_cutoff,
                    ":zero": 0,
                    ":one": 1,
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code == "ConditionalCheckFailedException":
                return None
            if _is_not_found(error):
                return None
            raise

        attributes = response.get("Attributes", {})
        try:
            return WorkflowState.model_validate(attributes)
        except Exception:
            # ALL_NEW should always be a valid workflow record; fall back to
            # a plain read rather than failing the claim we just made.
            return self.get_workflow(workflow_id)


def create_memory_store(settings: Settings):
    backend = (settings.memory_backend or "").lower().strip()
    if backend == "dynamodb":
        return DynamoDBMemoryStore(
            region_name=settings.aws_region,
            table_name=settings.dynamodb_table_name,
            claim_stale_seconds=settings.execution_claim_stale_seconds,
        )
    if backend == "local":
        from app.memory.local import LocalMemoryStore

        return LocalMemoryStore(
            settings.data_dir,
            claim_stale_seconds=settings.execution_claim_stale_seconds,
        )
    raise ValueError(f"Unsupported MEMORY_BACKEND: {backend}. Use dynamodb or local.")


def _json_dumps(value) -> str:
    return json.dumps(value)
