import json

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from jsonschema import ValidationError

from processor import readings
from processor.contracts import CONTRACTS_DIR, validator

NOW = 1794233042
MESSAGE = json.loads((CONTRACTS_DIR / "sqs-message.example.json").read_text())


def test_example_matches_schema():
    example = json.loads((CONTRACTS_DIR / "readings-item.example.json").read_text())
    validator("readings-item").validate(example)


def test_message_maps_to_one_item_per_sensor():
    items = readings.to_items(MESSAGE, NOW)

    assert items == [
        {
            "flightSensor": "20261109T140300Z-7f3a#engine-1.chamber_temp",
            "sensorId": "engine-1.chamber_temp",
            "second": 1794233041,
            "offsets": [0, 100],
            "values": [3303.3, 3294.1],
            "unit": "K",
            "phase": "ascent",
            "flightId": "20261109T140300Z-7f3a",
            "ttl": NOW + 86400,
        },
        {
            "flightSensor": "20261109T140300Z-7f3a#engine-1.tank_pressure",
            "sensorId": "engine-1.tank_pressure",
            "second": 1794233041,
            "offsets": [100],
            "values": [340.4],
            "unit": "kPa",
            "phase": "ascent",
            "flightId": "20261109T140300Z-7f3a",
            "ttl": NOW + 86400,
        },
    ]
    for item in items:
        validator("readings-item").validate(item)


def test_message_breaking_the_contract_is_rejected():
    with pytest.raises(ValidationError, match="schemaVersion"):
        readings.to_items({**MESSAGE, "schemaVersion": 2}, NOW)


def test_unknown_sensor_type_is_rejected():
    bad = {
        **MESSAGE,
        "readings": {"engine-1.bogus": [{"ts": 1794233041000, "value": 1}]},
    }
    with pytest.raises(ValidationError, match="unknown sensor type"):
        readings.to_items(bad, NOW)


@pytest.mark.parametrize("ts", [1794233040999, 1794233042000])
def test_offset_outside_the_second_is_rejected(ts):
    bad = {**MESSAGE, "readings": {"engine-1.chamber_temp": [{"ts": ts, "value": 1.0}]}}
    with pytest.raises(ValidationError):
        readings.to_items(bad, NOW)


def test_a_flight_id_too_long_for_the_table_key_is_rejected():
    bad = {**MESSAGE, "flightId": MESSAGE["flightId"] + "a" * 2048}
    with pytest.raises(ValidationError, match="too long"):
        readings.to_items(bad, NOW)


def test_a_second_written_as_a_float_is_rejected():
    # JSON Schema counts 5.0 as an integer, but the reorder buffer's keys do not.
    with pytest.raises(ValidationError, match="second"):
        readings.to_items({**MESSAGE, "second": float(MESSAGE["second"])}, NOW)


def with_value(value) -> dict:
    """The example message with one more chamber_temp reading, of `value`."""
    good = MESSAGE["readings"]["engine-1.chamber_temp"]
    bad = [*good, {"ts": 1794233041200, "value": value}]
    return {
        **MESSAGE,
        "readings": {**MESSAGE["readings"], "engine-1.chamber_temp": bad},
    }


@pytest.mark.parametrize(
    "value",
    # boto3 itself would send 1e126 and 1e-131, and DynamoDB would refuse them.
    [1e200, -1e200, 1e126, 1e-131, 5e-324, 10**38, float("inf"), float("nan")],
)
def test_a_value_dynamodb_cannot_store_is_rejected(value):
    with pytest.raises(ValidationError, match="chamber_temp.*DynamoDB cannot store"):
        readings.to_items(with_value(value), NOW)


@pytest.mark.parametrize(
    "value", [0, -0.0, 9.99e125, -9.99e125, 1e-130, 10**38 - 1, 0.1 + 0.2]
)
def test_a_value_at_the_edge_of_what_dynamodb_stores_is_kept(value):
    item = readings.to_items(with_value(value), NOW)[0]
    assert item["values"][-1] == value
    TypeSerializer().serialize(readings.to_dynamo(item))


@pytest.mark.integration
def test_duplicate_delivery_stores_one_item_per_sensor_second(table):
    readings.store(MESSAGE, NOW)
    readings.store(
        MESSAGE, NOW + 5
    )  # redelivery must not overwrite, even with a new ttl

    stored = table.scan()["Items"]
    assert len(stored) == 2
    assert {i["ttl"] for i in stored} == {NOW + 86400}
    chamber = next(i for i in stored if i["sensorId"] == "engine-1.chamber_temp")
    assert [float(v) for v in chamber["values"]] == [3303.3, 3294.1]


@pytest.mark.integration
def test_two_flights_of_one_engine_are_both_stored_in_full(table):
    other = {
        **MESSAGE,
        "flightId": "20261109T140301Z-9c21",
        "readings": {
            "engine-1.chamber_temp": [{"ts": 1794233041050, "value": 3299.5}],
            "engine-1.tank_pressure": [{"ts": 1794233041150, "value": 341.7}],
        },
    }
    readings.store(MESSAGE, NOW)
    readings.store(other, NOW)

    stored = {
        (i["flightId"], i["sensorId"]): [float(v) for v in i["values"]]
        for i in table.scan()["Items"]
    }
    assert stored == {
        ("20261109T140300Z-7f3a", "engine-1.chamber_temp"): [3303.3, 3294.1],
        ("20261109T140300Z-7f3a", "engine-1.tank_pressure"): [340.4],
        ("20261109T140301Z-9c21", "engine-1.chamber_temp"): [3299.5],
        ("20261109T140301Z-9c21", "engine-1.tank_pressure"): [341.7],
    }


@pytest.mark.integration
def test_other_client_errors_are_not_swallowed(table, monkeypatch):
    # Swallowing these would make the caller delete a message that was never stored.
    monkeypatch.setenv("READINGS_TABLE", "missing")
    readings._table.cache_clear()
    try:
        with pytest.raises(ClientError, match="ResourceNotFoundException"):
            readings.store(MESSAGE, NOW)
    finally:
        readings._table.cache_clear()
