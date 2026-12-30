import json
import logging
import os
import time
from decimal import Decimal
from functools import cache
from itertools import batched, chain

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from jsonschema import ValidationError

from processor.contracts import load_sensors, validator

log = logging.getLogger("processor")

TTL_SECONDS = 24 * 60 * 60
MAX_ITEMS_PER_CALL = 25  # DynamoDB's limit for BatchWriteItem
# `store` starts no call after this long. The last call can add about 11 s (_CLIENT), so
# a receive is stored or given up well inside the queue's 30 s visibility timeout.
STORE_SECONDS = 8
FIRST_RETRY_SECONDS = 0.1  # doubles each time
# boto3's own limits are 60 s a try and 10 tries. This is 2 tries of at most 5 s each,
# up to 1 s apart.
_CLIENT = Config(
    connect_timeout=2,
    read_timeout=3,
    retries={"mode": "standard", "total_max_attempts": 2},
)
# DynamoDB's answers when it had no capacity for any item of a call. With capacity for
# some, it returns the rest as UnprocessedItems.
_THROTTLED = {
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "ThrottlingException",
}
# How far this clock may run behind ingest's before a batch ingest accepted is refused as
# a future one. skew.futureSeconds plus this must stay under reorderWaitSeconds minus the
# queue's 30 s visibility timeout, less about 2 s to redeliver. A future batch starts its
# wait in the reorder buffer early, and past that the wait could end for another missing
# second before its redelivery arrives (ADR 0001).
CLOCK_MARGIN_SECONDS = 5


@cache
def _table():
    return boto3.resource("dynamodb", config=_CLIENT).Table(
        os.environ["READINGS_TABLE"]
    )


def to_dynamo(value):
    # DynamoDB rejects floats, so numbers go in as Decimal.
    return json.loads(json.dumps(value), parse_float=Decimal)


def _storable(value) -> bool:
    # DynamoDB numbers: 0, or 1E-130 to 9.99...E+125 either side of it, in at most 38
    # digits, which only an int can exceed. False for NaN and infinity.
    limit = 1e126 if isinstance(value, float) else 10**38
    return value == 0 or 1e-130 <= abs(value) < limit


def to_items(message: dict, now: int) -> list[dict]:
    """One `readings` item per sensor in an SQS message. `now` is epoch seconds.

    Every bad message (schema, future second, unknown sensor type, value DynamoDB cannot
    store, offset outside the second) raises jsonschema.ValidationError, so the caller
    needs one `except` to dead-letter it.
    """
    validator("sqs-message").validate(message)
    config = load_sensors()
    sensor_types, second = config["sensorTypes"], message["second"]
    if not isinstance(second, int):  # to JSON Schema 5.0 is an integer too
        raise ValidationError(f"second {second} is not written as an integer")
    # Such a batch in the reorder buffer would take the drain past real seconds (ADR 0001).
    if second > now + config["skew"]["futureSeconds"] + CLOCK_MARGIN_SECONDS:
        raise ValidationError(f"second {second} is in the future, now is {now}")
    for sensor_id, readings in message["readings"].items():
        if sensor_id.split(".", 1)[1] not in sensor_types:
            raise ValidationError(f"unknown sensor type in {sensor_id!r}")
        for r in readings:
            if not _storable(r["value"]):
                raise ValidationError(
                    f"{sensor_id} value {r['value']} is one DynamoDB cannot store"
                )
    items = [
        {
            "flightSensor": f"{message['flightId']}#{sensor_id}",
            "sensorId": sensor_id,
            "second": second,
            "offsets": [r["ts"] - second * 1000 for r in readings],
            "values": [r["value"] for r in readings],
            "unit": sensor_types[sensor_id.split(".", 1)[1]]["unit"],
            "phase": message["phase"],
            "flightId": message["flightId"],
            "ttl": now + TTL_SECONDS,
        }
        for sensor_id, readings in message["readings"].items()
    ]
    # Ingest already keeps ts inside the second; the item schema re-checks offsets 0-999.
    for item in items:
        validator("readings-item").validate(item)
    return items


def store(messages: list[list[dict]]) -> list[bool]:
    """Write the items of several messages (`to_items`) together, and say for each message
    whether all of its items are stored. The caller leaves the others on the queue.

    A redelivery writes the same items again. Of two copies in one call, the first is
    written: DynamoDB refuses a call that has a key twice.
    """
    deadline = time.monotonic() + STORE_SECONDS
    first = {}
    for item in chain.from_iterable(messages):
        first.setdefault(_key(item), item)
    try:
        missing = _write(list(first.values()), deadline)
    except Exception:
        # One item DynamoDB cannot take fails its whole call, so each message goes alone.
        log.exception("writing readings together failed, now one message at a time")
        return [_store_alone(items, deadline) for items in messages]
    return [missing.isdisjoint(map(_key, items)) for items in messages]


def _store_alone(items: list[dict], deadline: float) -> bool:
    try:
        return not _write(items, deadline)
    except Exception:
        log.exception("writing one message's readings failed")
        return False


def _key(item: dict) -> tuple:
    return item["flightSensor"], item["second"]


def _write(items: list[dict], deadline: float) -> set[tuple]:
    """Put items, again while DynamoDB has no capacity for them, until `deadline`. Returns
    the keys of those not stored. Not boto3's batch_writer, which retries forever."""
    table, wait = _table(), FIRST_RETRY_SECONDS
    items = [to_dynamo(item) for item in items]
    while True:
        left = []
        for chunk in batched(items, MAX_ITEMS_PER_CALL):
            left += chunk if time.monotonic() >= deadline else _put(table, chunk)
        if not left or time.monotonic() + wait >= deadline:
            return {_key(item) for item in left}
        time.sleep(wait)
        items, wait = left, wait * 2


def _put(table, items: tuple[dict, ...]) -> list[dict]:
    """One BatchWriteItem call. Returns the items DynamoDB had no capacity for."""
    puts = [{"PutRequest": {"Item": item}} for item in items]
    try:
        response = table.meta.client.batch_write_item(RequestItems={table.name: puts})
    except ClientError as e:
        if e.response["Error"]["Code"] not in _THROTTLED:
            raise
        return list(items)
    left = response.get("UnprocessedItems", {}).get(table.name, [])
    return [put["PutRequest"]["Item"] for put in left]
