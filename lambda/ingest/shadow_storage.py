"""Private per-state collection records. No access to watches, subscribers or production notice keys."""

from botocore.exceptions import ClientError


class ShadowStorage:
    def __init__(self, table, s3, raw_bucket):
        self.table = table
        self.s3 = s3
        self.bucket = raw_bucket

    @staticmethod
    def _key(state):
        return {"source_id": "COLLECTION#v1#" + state}

    def read(self, state):
        item = self.table.get_item(Key=self._key(state), ConsistentRead=True).get("Item", {})
        record = item.get("committed", {})
        if "monitoring_since" in item:
            record.setdefault("health", {})["monitoring_since"] = item["monitoring_since"]
        return record

    def observe(self, state, now):
        # An hourly monitor must detect even a schedule which never fired once.
        self.table.update_item(
            Key=self._key(state),
            UpdateExpression="SET monitoring_since = if_not_exists(monitoring_since, :started)",
            ExpressionAttributeValues={":started": now.isoformat()},
        )

    def claim(self, state, owner, now, until):
        try:
            result = self.table.update_item(
                Key=self._key(state),
                ConditionExpression="attribute_not_exists(lease_until) OR lease_until <= :now",
                UpdateExpression="SET lease_owner = :owner, lease_until = :until",
                ExpressionAttributeValues={":owner": owner, ":now": now, ":until": until},
                ReturnValues="ALL_OLD",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        return result.get("Attributes", {}).get("committed", {})

    def commit(self, state, owner, record, *, keep_lease=False):
        # Fence an expired worker even if its successor has already committed.
        self.table.update_item(
            Key=self._key(state),
            ConditionExpression="lease_owner = :owner",
            UpdateExpression="SET committed = :record" + ("" if keep_lease else " REMOVE lease_owner, lease_until"),
            ExpressionAttributeValues={":owner": owner, ":record": record},
        )

    def release(self, state, owner):
        try:
            self.table.update_item(
                Key=self._key(state), ConditionExpression="lease_owner = :owner",
                UpdateExpression="REMOVE lease_owner, lease_until",
                ExpressionAttributeValues={":owner": owner},
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def put(self, key, data):
        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, IfNoneMatch="*")
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "PreconditionFailed":
                raise

    def get(self, key):
        body = self.s3.get_object(Bucket=self.bucket, Key=key)["Body"]
        try:
            return body.read()
        finally:
            body.close()
