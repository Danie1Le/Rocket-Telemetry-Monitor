import json
import os
from decimal import Decimal
from functools import cache

import boto3
from botocore.exceptions import ClientError
from jsonschema import ValidationError

from processor.contracts import load_sensors, validator

TTL_SECONDS = 24 * 60 * 60
# How far this clock may run behind ingest's before a batch ingest accepted is refused as
# a future one. skew.futureSeconds plus this must stay under reorderWaitSeconds minus the
# queue's 30 s visibility timeout, less about 2 s to redeliver. A future batch starts its
# wait in the reorder buffer early, and past that the wait could end for another missing
# second before its redelivery arrives (ADR 0001).
CLOCK_MARGIN_SECONDS = 5


@cache
def _table():
    return boto3.resource("dynamodb").Table(os.environ["READINGS_TABLE"])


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


def store(message: dict, now: int) -> None:
    """Write each item once; a redelivered message is a no-op."""
    for item in to_items(message, now):
        try:
            _table().put_item(
                Item=to_dynamo(item),
                ConditionExpression="attribute_not_exists(flightSensor)",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
