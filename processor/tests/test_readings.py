import json
import time

import pytest
from boto3.dynamodb.types import TypeSerializer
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


def items(offset=0, sensors=5, value=1.5) -> list[dict]:
    """The items of one message, `offset` seconds after the example, for `sensors`
    chamber_temp sensors of as many engines."""
    second = MESSAGE["second"] + offset
    return readings.to_items(
        {
            **MESSAGE,
            "second": second,
            "readings": {
                f"engine-{n}.chamber_temp": [{"ts": second * 1000, "value": value}]
                for n in range(1, sensors + 1)
            },
        },
        second,
    )


def test_store_groups_the_items_of_all_messages_into_calls_of_25(dynamo):
    assert readings.store([items(n) for n in range(10)]) == [True] * 10
    assert [len(call) for call in dynamo.calls] == [25, 25]
    assert len(dynamo.items) == 50


def test_store_splits_one_message_of_more_than_25_items(dynamo):
    assert readings.store([items(sensors=26)]) == [True]
    assert [len(call) for call in dynamo.calls] == [25, 1]


def test_a_message_without_readings_is_stored_without_a_call(dynamo):
    assert readings.store([[]]) == [True]
    assert readings.store([]) == []
    assert dynamo.calls == []


def test_only_unprocessed_items_are_written_again(dynamo):
    capacity = iter([3, 1, 6])
    dynamo.takes = lambda items: next(capacity)

    assert readings.store([items(0), items(1)]) == [True, True]

    assert [len(call) for call in dynamo.calls] == [10, 7, 6]
    assert len(dynamo.items) == 10


def test_a_call_throttled_as_a_whole_is_tried_again(dynamo):
    capacity = iter([0, 5])
    dynamo.takes = lambda items: next(capacity)

    assert readings.store([items()]) == [True]
    assert len(dynamo.items) == 5


def test_a_message_still_unprocessed_after_the_wait_is_not_stored(dynamo, monkeypatch):
    monkeypatch.setattr(readings, "STORE_SECONDS", 0.5)
    late = MESSAGE["second"] + 1
    # Capacity for every item before the first one of the second message.
    dynamo.takes = lambda items: sum(i["second"] != late for i in items)
    started = time.monotonic()

    assert readings.store([items(0), items(1)]) == [True, False]

    assert time.monotonic() - started < 0.5
    assert len(dynamo.calls) == 3  # at 0, 0.1 and 0.3 s; 0.7 s is past the limit


def test_no_call_starts_after_the_limit(dynamo, monkeypatch):
    monkeypatch.setattr(readings, "STORE_SECONDS", 0)
    assert readings.store([items()]) == [False]
    assert dynamo.calls == []


def test_a_message_dynamodb_refuses_fails_alone(dynamo, caplog):
    dynamo.refuses = lambda item: item["second"] == MESSAGE["second"] + 1

    assert readings.store([items(0), items(1), items(2)]) == [True, False, True]

    assert {second for _, second in dynamo.items} == {
        MESSAGE["second"],
        MESSAGE["second"] + 2,
    }
    assert "ValidationException" in caplog.text


def test_a_refused_message_does_not_fail_one_with_the_same_key(dynamo):
    dynamo.refuses = lambda item: item["values"] == [9]
    assert readings.store([items(value=9), items()]) == [False, True]


def test_of_two_copies_in_one_receive_the_first_is_stored(dynamo):
    assert readings.store([items(), items(), items(value=9)]) == [True] * 3
    assert [len(call) for call in dynamo.calls] == [5]
    assert all(i["values"] == [1.5] for i in dynamo.items.values())


@pytest.mark.integration
def test_a_redelivery_stores_the_same_items_with_a_later_ttl(table):
    for now in (NOW, NOW + 5):
        assert readings.store([readings.to_items(MESSAGE, now)]) == [True]

    stored = table.scan()["Items"]
    assert len(stored) == 2
    assert {i["ttl"] for i in stored} == {NOW + 5 + 86400}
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
    both = [readings.to_items(m, NOW) for m in (MESSAGE, other)]
    assert readings.store(both) == [True, True]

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
def test_a_table_that_cannot_be_written_stores_nothing(table, monkeypatch, caplog):
    # Reported as stored, the caller would delete a message that never was.
    monkeypatch.setenv("READINGS_TABLE", "missing")
    readings._table.cache_clear()
    try:
        assert readings.store([readings.to_items(MESSAGE, NOW)]) == [False]
        assert "ResourceNotFoundException" in caplog.text
    finally:
        readings._table.cache_clear()
