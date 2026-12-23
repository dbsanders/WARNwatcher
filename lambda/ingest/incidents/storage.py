"""Optimistic per-state commits on the existing source table, isolated by key prefix."""

from copy import deepcopy
from decimal import Decimal
import random
from threading import RLock
import time

from botocore.exceptions import ClientError

PREFIX = "COLLECTOR#v1#"
BUDGET = PREFIX + "budget"


def _native(obj):
    # DynamoDB delivers all numbers as Decimal. This model only stores integers.
    if isinstance(obj, Decimal):
        if obj != int(obj):
            raise ValueError("Unexpected decimal collector counter")
        return int(obj)
    if isinstance(obj, dict):
        return {k: _native(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_native(v) for v in obj]
    return obj


def _key(state):
    return PREFIX + "health#" + state


class Journal:
    """A mutator may be retried. Do all network I/O outside the transaction."""

    def read(self, state):
        return self._load(_key(state))[1]

    def incident(self, identifier):
        return self._load(PREFIX + "incident#" + identifier)[1]

    def update(self, state, mutate, *, budget=False):
        for attempt in range(8):
            keys = [_key(state)] + ([BUDGET] if budget else [])
            old = {key: self._load(key) for key in keys}
            data = {key: deepcopy(record) for key, (_, record) in old.items()}
            health = data[_key(state)]
            result = mutate(health, data.get(BUDGET))
            changes = {key: (old[key][0], data[key]) for key in keys if old[key][1] != data[key]}
            if not changes:
                return result
            incident = health.get("incident")
            if incident and old[_key(state)][1].get("incident") != incident:
                # Fenced by the version condition on this state's health item.
                # Closed incidents remain addressable after the next outage.
                changes[PREFIX + "incident#" + incident["incident_id"]] = (None, incident)
            if self._commit(changes):
                return result
            time.sleep(random.uniform(0, min(0.1, 0.002 * 2**attempt)))
        raise RuntimeError("Collector journal is busy")


class DynamoJournal(Journal):
    def __init__(self, table):
        self.table = table

    def _load(self, key):
        item = self.table.get_item(Key={"source_id": key}, ConsistentRead=True).get("Item", {})
        return int(item.get("version", 0)), _native(item.get("data", {}))

    def _commit(self, changes):
        writes = []
        for key, (version, data) in changes.items():
            item = {"source_id": key, "version": (version or 0) + 1, "data": data}
            put = {"TableName": self.table.name, "Item": item}
            if version == 0:
                put["ConditionExpression"] = "attribute_not_exists(source_id)"
            elif version is not None:
                put.update(ConditionExpression="#v = :prior", ExpressionAttributeNames={"#v": "version"},
                           ExpressionAttributeValues={":prior": version})
            writes.append({"Put": put})
        try:
            self.table.meta.client.transact_write_items(TransactItems=writes)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            reasons = {row.get("Code") for row in error.response.get("CancellationReasons", [])}
            if code == "TransactionCanceledException" and reasons & {"ConditionalCheckFailed", "TransactionConflict"}:
                return False
            raise
        return True


class MemoryJournal(Journal):
    """Offline simulator with the same read/compare/write conflict behavior."""
    def __init__(self):
        self.data = {}
        self.lock = RLock()

    def _load(self, key):
        with self.lock:
            return deepcopy(self.data.get(key, (0, {})))

    def _commit(self, changes):
        with self.lock:
            if any(v is not None and self.data.get(key, (0,))[0] != v for key, (v, _) in changes.items()):
                return False
            for key, (v, record) in changes.items():
                self.data[key] = ((v or 0) + 1, deepcopy(record))
            return True
