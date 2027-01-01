import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from processor import __main__ as proc
from processor import alerts, readings
from processor.contracts import CONTRACTS_DIR, load_sensors

MESSAGE = json.loads((CONTRACTS_DIR / "sqs-message.example.json").read_text())


def at_second(second: int) -> dict:
    """The example message moved to another second."""
    shift = (second - MESSAGE["second"]) * 1000
    return {
        **MESSAGE,
        "second": second,
        "readings": {
            sensor_id: [{**r, "ts": r["ts"] + shift} for r in rs]
            for sensor_id, rs in MESSAGE["readings"].items()
        },
    }


def send(queues, message) -> None:
    body = message if isinstance(message, str) else json.dumps(message)
    queues.sqs.send_message(QueueUrl=queues.url, MessageBody=body)


def depth(queues, url: str) -> int:
    attrs = queues.sqs.get_queue_attributes(
        QueueUrl=url,
        AttributeNames=[
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
        ],
    )["Attributes"]
    return sum(int(v) for v in attrs.values())


def run_loop(queues, until, polls=10) -> None:
    """Drive the real loop until `until()` holds, at most `polls` receives."""
    for _ in range(polls):
        proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)
        if until():
            return
    pytest.fail(f"condition not met after {polls} polls")


def dead_letters(queues) -> list[str]:
    response = queues.sqs.receive_message(
        QueueUrl=queues.dlq, MaxNumberOfMessages=10, WaitTimeSeconds=1
    )
    return [m["Body"] for m in response.get("Messages", [])]


def stored(table) -> dict:
    return {(i["sensorId"], int(i["second"])): i for i in table.scan()["Items"]}


def without_ttl(items: dict) -> dict:
    return {key: {k: v for k, v in i.items() if k != "ttl"} for key, i in items.items()}


@pytest.fixture
def store_calls(monkeypatch):
    """Seconds of every message `store` was called with; `store` still runs."""
    calls, real = [], readings.store

    def spy(messages):
        calls.extend(items[0]["second"] for items in messages)
        return real(messages)

    monkeypatch.setattr(readings, "store", spy)
    return calls


@pytest.mark.integration
def test_failed_dlq_send_leaves_the_message_for_the_next_poll(queues, monkeypatch):
    real_send, failed = queues.sqs.send_message, []

    def fail_once(**kwargs):
        if not failed:
            failed.append(True)
            raise ConnectionError("DLQ unreachable")
        return real_send(**kwargs)

    monkeypatch.setattr(queues.sqs, "send_message", fail_once)
    real_send(QueueUrl=queues.url, MessageBody="not json")

    proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)

    assert depth(queues, queues.url) == 1
    assert depth(queues, queues.dlq) == 0

    run_loop(queues, until=lambda: depth(queues, queues.dlq) == 1)

    assert depth(queues, queues.url) == 0
    assert dead_letters(queues) == ["not json"]


@pytest.mark.integration
def test_a_full_valkey_keeps_what_it_holds_and_the_refused_message_stays_queued(
    queues, table, caplog
):
    valkey = alerts._valkey()
    limits = valkey.config_get("maxmemory*")
    assert limits["maxmemory"] == str(96 * 2**20)
    assert limits["maxmemory-policy"] == "noeviction"
    assert valkey.config_get("save") == {"save": ""}
    # The example's second is behind a gap, so its batch stays in the buffer.
    buffer = f"buffer:{MESSAGE['flightId']}:{MESSAGE['engineId']}"
    first, refused = MESSAGE["second"], MESSAGE["second"] + 1
    send(queues, MESSAGE)
    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)

    valkey.config_set("maxmemory", 1)
    try:
        send(queues, at_second(refused))
        proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)
        assert depth(queues, queues.url) == 1
        assert depth(queues, queues.dlq) == 0
        assert valkey.hkeys(buffer) == [str(first).encode()]
        assert "left for redelivery" in caplog.text
        assert "used memory > 'maxmemory'" in caplog.text
        assert f"draining {buffer.removeprefix('buffer:')} failed" in caplog.text
    finally:
        valkey.config_set("maxmemory", limits["maxmemory"])

    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)
    assert depth(queues, queues.dlq) == 0
    assert {int(s) for s in valkey.hkeys(buffer)} == {first, refused}


@pytest.mark.integration
def test_crash_before_delete_is_redelivered_and_stored_once(
    queues, table, store_calls, monkeypatch
):
    real_delete, crashed = queues.sqs.delete_message_batch, []

    def crash_once(**kwargs):
        if not crashed:
            crashed.append(True)
            raise ConnectionError("crashed after store, before delete")
        return real_delete(**kwargs)

    monkeypatch.setattr(queues.sqs, "delete_message_batch", crash_once)
    send(queues, MESSAGE)

    run_loop(queues, until=lambda: bool(store_calls))
    first = stored(table)
    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)

    assert store_calls == [MESSAGE["second"]] * 2
    # The redelivery wrote the same items; only the ttl counts from the later write.
    assert without_ttl(stored(table)) == without_ttl(first)


@pytest.mark.integration
def test_poison_message_reaches_dlq_after_3_receives_and_queue_keeps_flowing(
    queues, table, store_calls, request
):
    poison, good = at_second(MESSAGE["second"] + 10), MESSAGE

    def refuse_poison(params, **kwargs):
        # DynamoDB refuses a whole call for one item it cannot take.
        if str(poison["second"]).encode() in params["body"]:
            error = {"Code": "ValidationException", "Message": "bad item"}
            return SimpleNamespace(status_code=400), {"Error": error}

    events = readings._table().meta.client.meta.events
    events.register("before-call.dynamodb.BatchWriteItem", refuse_poison)
    request.addfinalizer(
        lambda: events.unregister("before-call.dynamodb.BatchWriteItem", refuse_poison)
    )
    send(queues, poison)
    send(queues, good)

    run_loop(queues, until=lambda: depth(queues, queues.dlq) == 1, polls=15)

    assert store_calls.count(poison["second"]) == 3
    assert {second for _, second in stored(table)} == {good["second"]}
    assert depth(queues, queues.url) == 0
    assert [json.loads(b) for b in dead_letters(queues)] == [poison]


@pytest.mark.integration
def test_out_of_order_messages_are_all_stored(queues, table):
    base = MESSAGE["second"]
    for offset in (3, 1, 2):
        send(queues, at_second(base + offset))

    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)

    items = stored(table)
    assert set(items) == {
        (sensor_id, base + offset)
        for sensor_id in MESSAGE["readings"]
        for offset in (1, 2, 3)
    }
    assert all(
        i["offsets"] == items[(i["sensorId"], base + 1)]["offsets"]
        for i in items.values()
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    "body",
    [json.dumps({**MESSAGE, "schemaVersion": 2}), "not json"],
    ids=["unknown-schemaVersion", "invalid-json"],
)
def test_bad_message_is_dead_lettered_at_once_and_nothing_stored(queues, table, body):
    send(queues, body)

    proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)

    assert dead_letters(queues) == [body]
    assert depth(queues, queues.url) == 0
    assert stored(table) == {}


@pytest.mark.integration
def test_a_bad_message_is_dead_lettered_alone_and_two_copies_of_another_go_through(
    queues, table
):
    for message in (MESSAGE, "not json", MESSAGE):
        send(queues, message)

    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)

    assert dead_letters(queues) == ["not json"]
    assert {second for _, second in stored(table)} == {MESSAGE["second"]}
    assert len(stored(table)) == len(MESSAGE["readings"])


@pytest.mark.integration
def test_a_failed_entry_of_a_grouped_delete_is_logged_and_redelivered(
    queues, table, store_calls, monkeypatch, caplog
):
    real_delete, failed = queues.sqs.delete_message_batch, []

    def fail_first_entry_once(QueueUrl, Entries):
        if failed:
            return real_delete(QueueUrl=QueueUrl, Entries=Entries)
        failed.append(Entries[0])
        if Entries[1:]:
            real_delete(QueueUrl=QueueUrl, Entries=Entries[1:])
        error = {"Id": Entries[0]["Id"], "SenderFault": False, "Code": "InternalError"}
        return {"Failed": [error]}

    monkeypatch.setattr(queues.sqs, "delete_message_batch", fail_first_entry_once)
    for offset in (0, 1):
        send(queues, at_second(MESSAGE["second"] + offset))

    run_loop(queues, until=lambda: bool(failed))
    assert "not deleted, left for redelivery: InternalError" in caplog.text
    assert depth(queues, queues.url) >= 1

    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)
    assert len(store_calls) == 3  # one of the two again
    assert depth(queues, queues.dlq) == 0


@pytest.mark.integration
def test_contract_example_message_is_stored_as_the_example_item(queues, table):
    item = json.loads((CONTRACTS_DIR / "readings-item.example.json").read_text())
    send(queues, MESSAGE)

    run_loop(queues, until=lambda: depth(queues, queues.url) == 0)

    actual = json.loads(
        json.dumps(stored(table)[(item["sensorId"], item["second"])], default=float)
    )
    del actual["ttl"], item["ttl"]  # ttl depends on the processor's clock
    assert actual == item


@pytest.mark.integration
def test_a_receive_of_ten_messages_is_taken_in_with_four_calls(
    queues, table, network_calls, monkeypatch
):
    monkeypatch.setattr(alerts, "drain_all", lambda *args: None)  # only the intake
    every_sensor = [f"engine-1.{t}" for t in load_sensors()["sensorTypes"]]
    for second in range(MESSAGE["second"], MESSAGE["second"] + 10):
        ts = [{"ts": second * 1000, "value": 1.5}]
        send(
            queues,
            {**MESSAGE, "second": second, "readings": dict.fromkeys(every_sensor, ts)},
        )
    network_calls.clear()

    proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)

    assert network_calls == {
        "sqs.ReceiveMessage": 1,
        "dynamodb.BatchWriteItem": 2,  # 10 messages x 5 sensors, 25 items a call
        "valkey": 1,
        "sqs.DeleteMessageBatch": 1,
    }
    assert len(stored(table)) == 50
    assert depth(queues, queues.url) == 0


@pytest.fixture
def health():
    server = ThreadingHTTPServer(("127.0.0.1", 0), proc.Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def status(url: str) -> int:
    try:
        return urllib.request.urlopen(url, timeout=2).status
    except urllib.error.HTTPError as e:
        return e.code


def test_health_fails_when_the_loop_stops_polling(health, monkeypatch):
    monkeypatch.setattr(proc, "last_poll", proc.time.monotonic())
    assert status(f"{health}/healthz") == 200
    assert status(f"{health}/other") == 404

    monkeypatch.setattr(
        proc, "last_poll", proc.time.monotonic() - proc.STALE_AFTER_SECONDS
    )
    assert status(f"{health}/healthz") == 503


class BrokenSqs:
    """Every receive fails; `then` runs on the last of `failures` of them."""

    def __init__(self, failures, then):
        self.receives, self.failures, self.then = 0, failures, then

    def receive_message(self, **kwargs):
        self.receives += 1
        if self.receives == self.failures:
            self.then()
        raise ConnectionError("SQS unreachable")


def test_a_failed_receive_is_logged_and_retried_after_a_wait(monkeypatch, caplog):
    monkeypatch.setattr(proc, "RETRY_SECONDS", 0.05)
    stop = threading.Event()
    sqs = BrokenSqs(3, then=stop.set)
    started = proc.time.monotonic()

    proc.run(sqs, "q", "dlq", stop)

    assert sqs.receives == 3
    assert proc.time.monotonic() - started >= 0.09  # two waits; stop cut the third
    assert [r.exc_info[0] for r in caplog.records] == [ConnectionError] * 3


def test_shutdown_does_not_sit_out_the_retry_wait(monkeypatch):
    monkeypatch.setattr(proc, "RETRY_SECONDS", 30)
    stop = threading.Event()
    sqs = BrokenSqs(1, then=threading.Timer(0.1, stop.set).start)
    started = proc.time.monotonic()

    proc.run(sqs, "q", "dlq", stop)

    assert sqs.receives == 1
    assert proc.time.monotonic() - started < 5


def test_health_fails_while_every_receive_fails(health, monkeypatch):
    monkeypatch.setattr(proc, "RETRY_SECONDS", 0)
    stale = proc.time.monotonic() - proc.STALE_AFTER_SECONDS
    monkeypatch.setattr(proc, "last_poll", stale)
    stop = threading.Event()

    proc.run(BrokenSqs(2, then=stop.set), "q", "dlq", stop)

    assert status(f"{health}/healthz") == 503
