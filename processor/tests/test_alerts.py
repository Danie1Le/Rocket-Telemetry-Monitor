import json
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import Crash
from jsonschema import ValidationError
from redis.exceptions import LockNotOwnedError

from processor import __main__ as proc
from processor import alerts
from processor.contracts import load_sensors, validator

CONFIG = load_sensors()
SECOND = 1794233041  # first second of a test flight, in ascent
FLIGHT_ID = "20261109T140401Z-7f3a"  # starts at SECOND
MS = SECOND * 1000
CHAMBER = CONFIG["sensorTypes"]["chamber_temp"]["phases"]["ascent"]
# Same shape as the simulator's spike fault.
SPIKE = CHAMBER["nominal"] + CHAMBER["max"] - CHAMBER["min"] + CHAMBER["maxRatePerSec"]


def batch(n, spike=(), missing=(), corrupt=(), flight_id=FLIGHT_ID) -> dict:
    """The SQS message for second n of a flight's ascent: every sensor normal, alternating
    at the edge of noise, except chamber_temp at SPIKE in `spike` seconds and the sensor
    types in `missing` (absent) and `corrupt` (all readings rejected)."""
    second, readings = SECOND + n, {}
    for sensor_type, spec in CONFIG["sensorTypes"].items():
        if sensor_type in missing or sensor_type in corrupt:
            continue
        lim = spec["phases"]["ascent"]
        value = [lim["nominal"] + lim["noise"] * (-1) ** j for j in range(10)]
        if sensor_type == "chamber_temp" and n in spike:
            value = [SPIKE] * 10
        readings[f"engine-1.{sensor_type}"] = [
            {"ts": second * 1000 + j * 100, "value": v} for j, v in enumerate(value)
        ]
    message = {
        "schemaVersion": 1,
        "flightId": flight_id,
        "phase": "ascent",
        "engineId": "engine-1",
        "second": second,
        "receivedAt": second * 1000 + 1035,
        "readings": readings,
        "rejectedCounts": {f"engine-1.{t}": 10 for t in corrupt},
    }
    validator("sqs-message").validate(message)
    return message


class FakeValkey:
    """One process, so a transaction never conflicts. Like Valkey, a hash or set with no
    member is gone. The integration tests cover conflicts and the script itself."""

    def __init__(self):
        self.data, self.locks, self.seconds_left = {}, {}, {}

    def pass_time(self, seconds):
        """Drop the keys that expire in the next `seconds`."""
        for key in self.seconds_left:
            self.seconds_left[key] -= seconds
            if self.seconds_left[key] <= 0:
                self.data.pop(key, None)

    def transaction(self, apply, *keys, **kwargs):
        return apply(self)

    def mget(self, keys):
        return [self.data.get(key) for key in keys]

    def get(self, key):
        return self.data.get(key)

    def multi(self):
        pass

    def set(self, key, value, ex):
        self.data[key] = value
        self.expire(key, ex)

    def exists(self, key):
        return key in self.data

    def expire(self, key, seconds):
        self.seconds_left[key] = seconds

    def pipeline(self):
        return self

    def execute(self):
        pass

    def hsetnx(self, key, field, value):
        self.data.setdefault(key, {}).setdefault(str(field).encode(), value)

    def hgetall(self, key):
        return dict(self.data.get(key, {}))

    def hdel(self, key, *fields):
        for field in fields:
            self.data.get(key, {}).pop(str(field).encode(), None)
        if not self.data.get(key):
            self.data.pop(key, None)

    def sadd(self, key, member):
        self.data.setdefault(key, set()).add(member.encode())

    def smembers(self, key):
        return set(self.data.get(key, ()))

    def srem(self, key, member):
        self.data.get(key, set()).discard(member.encode())
        if not self.data.get(key):
            self.data.pop(key, None)

    def zscore(self, key, member):
        return self.data.get(key, {}).get(member.encode())

    def zrangebyscore(self, key, low, high):
        assert low == "-inf"
        return [m for m, score in self.data.get(key, {}).items() if score <= high]

    def zrem(self, key, member):
        self.data[key].pop(member.encode(), None)
        if not self.data[key]:
            del self.data[key]

    def eval(self, script, numkeys, *keys_and_args):
        assert (script, numkeys) == (alerts.LEAVE_BUFFER, 4)
        buffer, cursor, buffered, heard, engine, ttl, to, now, *done = keys_and_args
        if to != "":
            self.set(cursor, max(int(self.get(cursor) or to), to), ttl)
        if now != "":
            self.data.setdefault(heard, {})[engine.encode()] = now
        self.hdel(buffer, *done)
        if not self.exists(buffer):
            self.srem(buffered, engine)
        return int(self.exists(buffer))

    def lock(self, name, timeout, blocking):
        """A lock expires when a test deletes it from `locks`."""
        locks = self.locks

        class Lock:
            def acquire(self):
                return locks.setdefault(name, self) is self

            def reacquire(self):
                if locks.get(name) is not self:
                    raise LockNotOwnedError

            def release(self):
                self.reacquire()
                del locks[name]

        return Lock()


@pytest.fixture
def fake(monkeypatch):
    """Valkey in memory; alert writes are collected instead of sent to DynamoDB."""
    valkey, written = FakeValkey(), []
    monkeypatch.setattr(alerts, "_valkey", lambda: valkey)
    monkeypatch.setattr(alerts, "_write", lambda e: written.append(e) or True)
    return valkey, written


def test_value_rules_run_on_present_sensors_dropout_on_all_and_silence_once(fake):
    valkey, _ = fake
    alerts.record(batch(0, missing=["fuel_flow"], corrupt=["vibration"]))

    present = ["chamber_temp", "tank_pressure", "valve_position"]
    engine_keys = {f"phase:{FLIGHT_ID}", f"rule:{FLIGHT_ID}:engine-1:silence"}
    assert set(valkey.data) == engine_keys | {
        f"rule:{FLIGHT_ID}:engine-1.{t}:{rule}"
        for t in CONFIG["sensorTypes"]
        for rule in ["dropout", *(alerts.VALUE_RULES if t in present else [])]
    }


def test_phase_start_is_the_earliest_second_seen(fake):
    valkey, _ = fake
    for n in (3, 0, 5):
        alerts.record(batch(n))
    assert json.loads(valkey.data[f"phase:{FLIGHT_ID}"]) == {"ascent": SECOND}


def test_alerts_within_grace_of_the_phase_start_do_not_open(fake):
    _, written = fake
    # threshold grace is 5 s from the first second seen in ascent
    for n in range(4, 9):
        alerts.record(batch(n, spike=[8]))
    assert written == []
    alerts.record(batch(9, spike=[9]))
    assert [(e["event"], e["rule"], e["openedAt"]) for e in written] == [
        ("open", "threshold", MS + 9000)
    ]


def test_a_failed_write_is_retried_by_the_redelivery(fake, monkeypatch):
    _, written = fake
    for n in range(10):
        alerts.record(batch(n))

    def fail(event):
        raise ConnectionError("DynamoDB unreachable")

    monkeypatch.setattr(alerts, "_write", fail)
    with pytest.raises(ConnectionError):
        alerts.record(batch(10, spike=[10]))
    monkeypatch.setattr(alerts, "_write", lambda e: written.append(e) or True)

    published = []
    alerts.record(batch(10, spike=[10]), published.append)

    assert [(e["event"], e["rule"]) for e in published] == [
        ("open", "threshold"),
        ("open", "rate_of_change"),
    ]
    assert published == written
    alerts.record(batch(10, spike=[10]), published.append)
    assert len(written) == len(published) == 2  # written once, then cleared


def test_an_event_that_breaks_the_contract_is_dropped_and_the_others_written(
    fake, monkeypatch, caplog
):
    _, written = fake
    for n in range(10):
        alerts.record(batch(n))

    def write(event):
        if event["rule"] == "threshold":
            raise ValidationError("alertKey is malformed")
        written.append(event)

    monkeypatch.setattr(alerts, "_write", write)
    published = []
    alerts.record(batch(10, spike=[10]), published.append)
    alerts.record(batch(11), published.append)

    assert [(e["event"], e["rule"]) for e in published] == [("open", "rate_of_change")]
    assert {e["rule"] for e in written} == {"rate_of_change"}
    assert "alertKey is malformed" in caplog.text


def critical_open(sensor_id="engine-1.chamber_temp") -> dict:
    return {
        "event": "open",
        "flightId": FLIGHT_ID,
        "sensorId": sensor_id,
        "rule": "threshold",
        "severity": "critical",
        "phase": "ascent",
        "openedAt": MS + 10_000,
        "peakValue": SPIKE,
        "detail": "value above max",
    }


@pytest.fixture
def sns(fake, monkeypatch):
    """Sent emails as (Subject, Message); `fail` makes the next publish raise."""
    sent, topic = [], SimpleNamespace(fail=False)

    def publish(**kwargs):
        if topic.fail:
            raise ConnectionError("SNS unreachable")
        assert kwargs["TopicArn"] == "arn:alerts"
        sent.append((kwargs["Subject"], kwargs["Message"]))

    monkeypatch.setenv("ALERTS_TOPIC_ARN", "arn:alerts")
    monkeypatch.setattr(alerts, "_sns", lambda: SimpleNamespace(publish=publish))
    return sent, topic


def test_critical_open_emails_flight_sensor_rule_value_and_time(sns):
    sent, _ = sns
    alerts.notify(critical_open())
    [(subject, body)] = sent
    assert subject == "Critical alert: engine-1.chamber_temp threshold"
    assert body.splitlines() == [
        f"Flight: {FLIGHT_ID}",
        "Sensor: engine-1.chamber_temp",
        "Rule: threshold",
        f"Value: {SPIKE}",
        "Opened at: 2026-11-09T14:04:11+00:00",
        "Detail: value above max",
    ]


def test_an_engines_email_names_the_engine_and_no_value(sns):
    sent, _ = sns
    silent = {"sensorId": "engine-1", "rule": "silence", "peakValue": None}
    alerts.notify(
        {**critical_open(), **silent, "detail": "no batch for 40 s in ascent"}
    )
    [(subject, body)] = sent
    assert subject == "Critical alert: engine-1 silence"
    assert body.splitlines() == [
        f"Flight: {FLIGHT_ID}",
        "Engine: engine-1",
        "Rule: silence",
        "Opened at: 2026-11-09T14:04:11+00:00",
        "Detail: no batch for 40 s in ascent",
    ]


def test_warning_never_emails(sns):
    sent, _ = sns
    alerts.notify({**critical_open("engine-1.fuel_flow"), "severity": "warning"})
    assert sent == []


def test_second_critical_in_cooldown_is_suppressed_but_another_sensor_emails(sns):
    sent, _ = sns
    alerts.notify(critical_open())
    alerts.notify({**critical_open(), "rule": "rate_of_change"})
    assert len(sent) == 1
    alerts.notify(critical_open("engine-1.tank_pressure"))
    assert len(sent) == 2


def test_failed_publish_raises_and_the_retry_sends(sns):
    sent, topic = sns
    topic.fail = True
    with pytest.raises(ConnectionError):
        alerts.notify(critical_open())
    topic.fail = False
    alerts.notify(critical_open())  # no cooldown was set, so the retry sends
    assert len(sent) == 1


class FakeSqs:
    """`calls` holds the calls in order, `deleted` the receipt handles deleted."""

    def __init__(self):
        self.calls, self.deleted = [], []

    def send_message(self, **kwargs):
        self.calls.append("send")

    def delete_message_batch(self, QueueUrl, Entries):
        self.calls.append("delete")
        assert len({e["Id"] for e in Entries}) == len(
            Entries
        )  # or SQS refuses them all
        self.deleted += [e["ReceiptHandle"] for e in Entries]
        return {}


def sqs_message(body, receipt="r") -> dict:
    # One MessageId for all, as copies of one message have.
    return {"MessageId": "1", "ReceiptHandle": receipt, "Body": json.dumps(body)}


def test_handle_stores_buffers_then_deletes(monkeypatch):
    sqs = FakeSqs()
    monkeypatch.setattr(
        proc.readings, "store", lambda ms: sqs.calls.append("store") or [True]
    )
    monkeypatch.setattr(alerts, "buffer", lambda ms, now: sqs.calls.append("buffer"))

    proc.handle(sqs, "q", "dlq", [sqs_message(batch(0))])
    assert sqs.calls == ["store", "buffer", "delete"]


def test_handle_leaves_only_the_valid_message_when_buffering_fails(monkeypatch, caplog):
    def fail(messages, now):
        raise ConnectionError("Valkey unreachable")

    monkeypatch.setattr(proc.readings, "store", lambda ms: [True])
    monkeypatch.setattr(alerts, "buffer", fail)
    sqs = FakeSqs()

    messages = [sqs_message(batch(0), "valid"), sqs_message("bad", "bad")]
    proc.handle(sqs, "q", "dlq", messages)
    assert sqs.calls == ["send", "delete"]
    assert sqs.deleted == ["bad"]  # the DLQ has it
    assert "left for redelivery" in caplog.text


def test_handle_leaves_only_the_bad_message_when_the_dlq_send_fails(fake, dynamo):
    sqs = FakeSqs()

    def fail(**kwargs):
        raise ConnectionError("DLQ unreachable")

    sqs.send_message = fail
    messages = [sqs_message("bad", "bad"), sqs_message(batch(0), "valid")]
    proc.handle(sqs, "q", "dlq", messages)
    assert sqs.deleted == ["valid"]


def test_handle_buffers_nothing_of_a_message_not_fully_stored(monkeypatch):
    buffered, sqs = [], FakeSqs()
    monkeypatch.setattr(proc.readings, "store", lambda ms: [False, True, True])
    monkeypatch.setattr(alerts, "buffer", lambda ms, now: buffered.extend(ms))

    messages = [sqs_message(batch(n), str(n)) for n in (0, 1, 2)]
    proc.handle(sqs, "q", "dlq", messages)
    assert buffered == [batch(1), batch(2)]
    assert sqs.deleted == ["1", "2"]


def test_two_copies_of_a_batch_keep_the_first(fake):
    valkey, _ = fake
    alerts.buffer([batch(1), batch(1, spike=[1])], 5)
    alerts.buffer([batch(1, spike=[1])], 6)

    assert [json.loads(b) for b in valkey.data[f"buffer:{ENGINE}"].values()] == [
        {"at": 5, "message": batch(1)}
    ]


# Reorder buffer: each engine's batches reach the rules in second order.

WAIT = CONFIG["reorderWaitSeconds"]
ENGINE = f"{FLIGHT_ID}:engine-1"


def unexpected(message):
    pytest.fail(f"second {message['second'] - SECOND} dead-lettered")


def arrive(n, now, published, dead_letter=unexpected, **faults) -> None:
    """Batch n of the flight arrives at `now`: handle buffers it, then poll drains."""
    alerts.buffer([batch(n, **faults)], now)
    alerts.drain_all(now, published.append, dead_letter)


def opened(published) -> list[tuple]:
    return [(e["rule"], e["openedAt"]) for e in published]


def cursor(valkey) -> int:
    return int(valkey.data[f"cursor:{ENGINE}"])


SPIKE_OPENS = [("threshold", MS + 10_000), ("rate_of_change", MS + 10_000)]
SPIKE_11_OPENS = [("threshold", MS + 11_000), ("rate_of_change", MS + 11_000)]


def test_batches_in_order_are_recorded_at_once(fake):
    valkey, _ = fake
    published = []
    for n in range(10):
        arrive(n, 0, published)
    arrive(10, 0, published, spike=[10])

    assert opened(published) == SPIKE_OPENS
    assert cursor(valkey) == SECOND + 11
    assert f"buffer:{ENGINE}" not in valkey.data
    assert alerts.BUFFERED not in valkey.data


def test_a_late_batch_within_the_wait_is_recorded_before_the_later_ones(fake):
    published = []
    for n in range(10):
        arrive(n, 0, published)
    for n in range(11, 16):  # second 10 is late, as after a processor crash
        arrive(n, n, published)
    assert published == []

    arrive(10, 10 + WAIT - 1, published, spike=[10])

    assert opened(published) == SPIKE_OPENS


def test_a_missing_second_is_skipped_once_a_later_batch_has_waited(fake):
    valkey, _ = fake
    published = []
    for n in range(10):
        arrive(n, 0, published)
    arrive(11, 100, published, spike=[11])
    arrive(12, 100 + WAIT - 1, published)
    assert published == []

    arrive(13, 100 + WAIT, published)

    assert opened(published) == SPIKE_11_OPENS
    assert cursor(valkey) == SECOND + 14
    arrive(10, 100 + WAIT, published, spike=[10])  # too late: dropped
    assert len(published) == 2
    assert f"buffer:{ENGINE}" not in valkey.data


def test_a_batch_that_keeps_failing_is_dead_lettered_after_the_wait(fake, monkeypatch):
    valkey, _ = fake
    published, dead, real = [], [], alerts.detect

    def detect(message):
        if message["second"] == SECOND + 10:
            raise ValueError("a rule bug")
        return real(message)

    monkeypatch.setattr(alerts, "detect", detect)
    for n in range(10):
        arrive(n, 0, published)
    arrive(10, 0, published, spike=[10])
    arrive(11, WAIT - 1, published, spike=[11])
    assert published == []  # 10 is retried, and 11 waits behind it

    arrive(12, WAIT, published, dead.append)

    assert dead == [batch(10, spike=[10])]
    assert opened(published) == SPIKE_11_OPENS
    assert cursor(valkey) == SECOND + 13


def test_an_unwritable_alert_does_not_dead_letter_the_batches_after_it(monkeypatch):
    # A flight in 1970: its openedAt has too few digits for the contract's alertKey.
    valkey, flight_id = FakeValkey(), "19700101T000005Z-abcd"
    monkeypatch.setattr(alerts, "_valkey", lambda: valkey)

    def at(second, **faults):
        message = batch(0, flight_id=flight_id, **faults)
        shift = second - SECOND
        for readings in message["readings"].values():
            for r in readings:
                r["ts"] += shift * 1000
        return {**message, "second": second}

    for second in range(5, 9):
        alerts.buffer([at(second, missing=list(CONFIG["sensorTypes"]))], 0)
    alerts.buffer([at(9)], 0)
    for now in (0, WAIT):
        alerts.drain_all(now, unexpected, unexpected)

    assert int(valkey.data[f"cursor:{flight_id}:engine-1"]) == 10
    assert alerts.BUFFERED not in valkey.data


BAD_DATE = "20261399T999999Z-abcd"  # matches the contract's pattern


def test_an_engine_whose_flight_id_is_no_date_is_dead_lettered_and_forgotten(
    fake, caplog
):
    valkey, _ = fake
    batches = [batch(n, flight_id=BAD_DATE) for n in (0, 1)]
    alerts.buffer(batches, 0)
    published, dead = [], []
    alerts.drain_all(0, published.append, dead.append)

    assert dead == batches
    assert published == []
    assert valkey.data == {}  # no buffer, cursor or `buffered` member left to retry
    assert BAD_DATE in caplog.text

    # One whose buffer has already expired is forgotten too.
    valkey.sadd(alerts.BUFFERED, f"{BAD_DATE}:engine-1")
    alerts.drain_all(0, published.append, unexpected)
    assert valkey.data == {}


def test_a_batch_of_a_bad_flight_id_stays_buffered_until_the_dlq_has_it(fake):
    valkey, _ = fake
    batches = [batch(n, flight_id=BAD_DATE) for n in (0, 1)]
    alerts.buffer(batches, 0)
    dead = []

    def second_send_fails(message):
        if dead:
            raise ConnectionError("DLQ unreachable")
        dead.append(message)

    alerts.drain_all(0, unexpected, second_send_fails)
    assert len(valkey.data[f"buffer:{BAD_DATE}:engine-1"]) == 1
    alerts.drain_all(0, unexpected, dead.append)

    assert dead == batches
    assert valkey.data == {}


def test_a_drainer_that_loses_its_lock_dead_letters_no_batch_twice(fake):
    valkey, _ = fake
    batches = [batch(n, flight_id=BAD_DATE) for n in (0, 1, 2)]
    alerts.buffer(batches, 0)
    dead = []

    def slow_send(message):
        dead.append(message)
        if len(dead) == 2:
            valkey.locks.clear()  # it expires, and another processor takes over
            valkey.lock(f"drain:{BAD_DATE}:engine-1", 10, False).acquire()

    alerts.drain_all(0, unexpected, slow_send)
    assert dead == batches[:2]  # the third is left to the new holder


@pytest.fixture
def deliver_at(fake, dynamo, monkeypatch):
    """Handle a message and drain with the processor's clock at second n of the flight.
    `calls`, `stored` and `published` hold the SQS calls, stored items and opened alerts."""
    sqs, clock = FakeSqs(), SimpleNamespace(now=0)
    published = []
    monkeypatch.setattr(proc.time, "time", lambda: clock.now)

    def deliver(n, message):
        clock.now = SECOND + n
        proc.handle(sqs, "q", "dlq", [sqs_message(message)])
        alerts.drain_all(clock.now, published.append, unexpected)

    deliver.calls, deliver.published = sqs.calls, published
    deliver.stored = dynamo.items
    return deliver


def test_a_batch_just_inside_the_future_limit_alerts_and_shortens_no_other_wait(
    fake, deliver_at, caplog
):
    valkey, _ = fake
    for n in range(10):
        deliver_at(n, batch(n))
    deliver_at(10, batch(17, spike=[17]))  # 7 s ahead
    assert len(deliver_at.stored) == 11 * len(CONFIG["sensorTypes"])
    assert deliver_at.calls == ["delete"] * 11  # none sent to the DLQ

    for n in [*range(10, 16), *range(18, 48)]:
        deliver_at(n, batch(n))
    deliver_at(48, batch(16))  # redelivered 32 s late: 30 s visibility timeout plus 2

    assert opened(deliver_at.published) == [
        ("threshold", MS + 17_000),
        ("rate_of_change", MS + 17_000),
    ]
    assert cursor(valkey) == SECOND + 48
    assert "rules skip" not in caplog.text


def test_a_batch_just_outside_the_future_limit_is_dead_lettered(fake, deliver_at):
    valkey, _ = fake
    deliver_at(10, batch(18))  # 8 s ahead
    assert deliver_at.calls == ["send", "delete"]
    assert deliver_at.stored == {} and valkey.data == {}


def test_a_far_future_batch_is_dead_lettered_and_later_batches_still_alert(
    fake, deliver_at, caplog
):
    valkey, _ = fake
    published = deliver_at.published
    future = batch(0, missing=list(CONFIG["sensorTypes"]))
    deliver_at(0, {**future, "second": SECOND + 10**6})
    assert deliver_at.calls == ["send", "delete"]
    assert f"second {SECOND + 10**6} is in the future" in caplog.text

    last = WAIT + 5  # long enough for the future batch to have been waited for
    for n in range(last + 1):
        deliver_at(n, batch(n, spike=[last]))
    assert {openedAt for _, openedAt in opened(published)} == {MS + last * 1000}
    assert cursor(valkey) == SECOND + last + 1


def test_poll_drains_a_tail_behind_a_gap_with_no_new_message(fake, monkeypatch):
    valkey, _ = fake
    published = []
    for n in range(10):
        arrive(n, 0, published)
    arrive(11, 100, published, spike=[11])
    monkeypatch.setattr(alerts, "notify", published.append)
    monkeypatch.setattr(proc.time, "time", lambda: 100 + WAIT)
    sqs = FakeSqs()
    sqs.receive_message = lambda **kwargs: {}

    proc.poll(sqs, "q", "dlq", wait_seconds=0)

    assert opened(published) == SPIKE_11_OPENS
    assert alerts.BUFFERED not in valkey.data


def test_time_spent_storing_does_not_shorten_the_wait_for_a_redelivery(
    fake, monkeypatch, caplog
):
    published, sqs = [], FakeSqs()
    clock = SimpleNamespace(now=SECOND + 11)
    monkeypatch.setattr(alerts, "notify", published.append)
    monkeypatch.setattr(proc.time, "time", lambda: clock.now)
    for n in range(10):
        arrive(n, clock.now, published)

    def poll_at(t, messages, store):
        clock.now = SECOND + 11 + t
        monkeypatch.setattr(proc.readings, "store", store)
        received = {"Messages": [sqs_message(m) for m in messages]}
        sqs.receive_message = lambda **kwargs: received
        proc.poll(sqs, "q", "dlq", wait_seconds=0)

    def store_only_11(items):
        clock.now += 12
        return [False, True]

    def store_10_while_another_processor_drains(items):
        clock.now += 10
        alerts.drain_all(clock.now, published.append, unexpected)
        clock.now += 2
        return [True]

    late = batch(10, spike=[10])
    poll_at(0, [late, batch(11)], store_only_11)
    # Redelivered after the visibility timeout. The other drain is 41 s after the first
    # receive, but only 29 s after second 11 was buffered.
    poll_at(31, [late], store_10_while_another_processor_drains)

    assert opened(published) == SPIKE_OPENS
    assert "rules skip" not in caplog.text


def test_a_redelivered_batch_already_recorded_is_dropped(fake):
    valkey, _ = fake
    published = []
    for n in range(11):
        arrive(n, 0, published, spike=[10])

    arrive(10, 1, published, spike=[10])

    assert opened(published) == SPIKE_OPENS  # not opened twice
    assert f"buffer:{ENGINE}" not in valkey.data


def test_an_engine_another_processor_drains_is_left_to_it(fake):
    valkey, _ = fake
    published = []
    for n in range(10):
        arrive(n, 0, published)
    other = valkey.lock(f"drain:{ENGINE}", timeout=10, blocking=False)
    other.acquire()

    arrive(10, 0, published, spike=[10])
    assert published == []
    other.release()
    alerts.drain_all(0, published.append, unexpected)

    assert opened(published) == SPIKE_OPENS


def test_a_second_that_arrives_during_the_drain_is_not_given_up(fake, monkeypatch):
    valkey, _ = fake
    published, real = [], alerts.detect
    for n in range(10):
        arrive(n, 0, published)

    def meanwhile(message):
        monkeypatch.setattr(alerts, "detect", real)
        alerts.buffer([batch(11, spike=[11])], WAIT)
        return real(message)

    alerts.buffer([batch(10), batch(12)], 0)
    monkeypatch.setattr(alerts, "detect", meanwhile)
    alerts.drain(
        ENGINE, WAIT, published.append, unexpected
    )  # 12 has waited long enough

    assert opened(published) == SPIKE_11_OPENS
    assert cursor(valkey) == SECOND + 13


# Rule state expires, and a batch may arrive after that.

STATE_LIFE = 6 * 3600


def test_state_lives_6_hours_from_its_last_write_and_a_phase_start_a_day(fake):
    valkey, _ = fake
    arrive(0, SECOND, [])
    valkey.pass_time(3600)
    arrive(1, SECOND + 3600, [])
    arrive(3, SECOND + 3600, [])  # waits in the buffer for second 2
    held = set(valkey.data)
    assert {f"buffer:{ENGINE}", f"cursor:{ENGINE}"} < held

    valkey.pass_time(STATE_LIFE - 1)
    assert set(valkey.data) == held
    valkey.pass_time(1)
    left = {f"phase:{FLIGHT_ID}", alerts.HEARD}
    assert set(valkey.data) == left | {alerts.BUFFERED}

    # The engine whose buffer expired is forgotten.
    alerts.drain_all(SECOND + 3600 + STATE_LIFE, unexpected, unexpected)
    assert set(valkey.data) == left
    valkey.pass_time(17 * 3600 - 1)  # a day after second 0, less a second
    assert set(valkey.data) == left


def test_a_batch_redelivered_after_its_state_expired_is_stored_and_not_checked(
    fake, deliver_at, caplog
):
    valkey, _ = fake
    for n in range(12):
        deliver_at(n, batch(n, spike=[10, 11]))
    assert opened(deliver_at.published) == SPIKE_OPENS
    deliver_at.stored.clear()

    valkey.pass_time(STATE_LIFE)
    for later in (0, WAIT):
        deliver_at(11 + STATE_LIFE + later, batch(11, spike=[10, 11]))

    assert opened(deliver_at.published) == SPIKE_OPENS
    assert len(deliver_at.stored) == len(CONFIG["sensorTypes"])
    assert set(valkey.data) == {f"phase:{FLIGHT_ID}", alerts.HEARD}
    assert f"{ENGINE}: rules skip 1 old batches, seconds {SECOND + 11}" in caplog.text


@pytest.mark.parametrize("behind", [0, 5])
def test_no_delay_of_a_redelivery_raises_an_alert_twice(monkeypatch, behind):
    """The worst case: each batch is checked as early as the future limit allows, and
    redelivered to a processor whose clock is `behind`, at any time around the expiry."""
    monkeypatch.setattr(alerts, "_write", lambda event: True)
    for delay in range(STATE_LIFE - 600, STATE_LIFE + 600, 20):
        valkey, published = FakeValkey(), []
        monkeypatch.setattr(alerts, "_valkey", lambda valkey=valkey: valkey)
        for n in range(12):
            arrive(n, SECOND + n - 7, published, spike=[10, 11])

        valkey.pass_time(delay)
        for later in (0, WAIT):
            now = SECOND + 11 - 7 + delay + later - behind
            arrive(11, now, published, spike=[10, 11])

        assert opened(published) == SPIKE_OPENS, delay


def test_a_flight_older_than_its_state_is_checked_only_from_the_seconds_young_enough(
    fake, caplog
):
    valkey, _ = fake
    published = []
    alerts.buffer([batch(n, spike=[25, 45]) for n in range(50)], 0)

    # Second 30 is 5 h 55 min old: the state's life less a margin.
    now = SECOND + 30 + 5 * 3600 + 55 * 60
    alerts.drain_all(now, published.append, unexpected)

    assert opened(published) == [
        ("threshold", MS + 45_000),
        ("rate_of_change", MS + 45_000),
    ]
    starts = json.loads(valkey.data[f"phase:{FLIGHT_ID}"])
    assert starts == {"ascent": SECOND + 30}  # the first second the rules saw
    assert cursor(valkey) == SECOND + 50
    assert alerts.BUFFERED not in valkey.data
    skipped = f"rules skip 30 old batches, seconds {SECOND}-{SECOND + 29}"
    assert skipped in caplog.text


def test_old_batches_are_logged_once_even_if_the_drain_then_fails(
    fake, monkeypatch, caplog
):
    valkey, _ = fake
    real, failing = alerts.detect, [True]

    def detect(message):
        if message["second"] == SECOND + 31 and failing:
            failing.pop()
            raise ConnectionError("DynamoDB unreachable")
        return real(message)

    monkeypatch.setattr(alerts, "detect", detect)
    now = SECOND + 30 + 5 * 3600 + 55 * 60  # second 30 is young enough
    alerts.buffer([batch(n) for n in range(33)], now)
    for _ in range(2):  # the second drain finds the cursor of the first
        alerts.drain_all(now, unexpected, unexpected)

    assert not failing
    assert cursor(valkey) == SECOND + 33
    assert alerts.BUFFERED not in valkey.data
    assert caplog.text.count("rules skip") == 1
    skipped = f"rules skip 30 old batches, seconds {SECOND}-{SECOND + 29}"
    assert skipped in caplog.text


def test_a_copy_that_arrives_during_an_engines_first_drain_is_not_logged_as_skipped(
    fake, monkeypatch, caplog
):
    real = alerts.detect

    def meanwhile(message):
        if message["second"] == SECOND + 1:
            alerts.buffer([batch(0)], SECOND)
        return real(message)

    monkeypatch.setattr(alerts, "detect", meanwhile)
    alerts.buffer([batch(0), batch(1)], SECOND)
    alerts.drain_all(SECOND, unexpected, unexpected)

    assert alerts.BUFFERED not in fake[0].data
    assert caplog.text == ""


def test_an_engine_that_joins_an_old_flight_waits_for_the_gap_and_is_checked(fake):
    valkey, _ = fake
    published, joined = [], 10 * 3600
    for n in range(10):
        arrive(joined + n, SECOND + joined + n, published)
    assert f"cursor:{ENGINE}" not in valkey.data

    n = joined + WAIT
    arrive(n, SECOND + n, published, spike=[n])

    assert cursor(valkey) == SECOND + joined + 10  # it now waits for the next second
    arrive(joined + 10, SECOND + n, published, spike=[joined + 10])
    assert {at for _, at in opened(published)} == {MS + (joined + 10) * 1000}


def test_a_batch_of_any_age_is_checked_while_the_cursor_lives(fake):
    valkey, _ = fake
    published = []
    for n in range(10):
        arrive(n, SECOND + n, published)
    for n in (10, 11):  # a queue that is hours behind
        valkey.pass_time(STATE_LIFE - 60)
        arrive(n, SECOND + (n - 9) * (STATE_LIFE - 60), published, spike=[11])

    assert opened(published) == SPIKE_11_OPENS


# A silent engine: its next batch opens the alert and closes it.


@pytest.fixture
def arrive_at(fake, monkeypatch):
    """`arrive`, with the processor's clock at second `now` of the flight."""
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(proc.time, "time", lambda: SECOND + clock.now)

    def arrive_at(n, now, published):
        clock.now = now
        arrive(n, SECOND + now, published)

    return arrive_at


def test_a_long_gap_opens_and_closes_one_silence_alert(fake, arrive_at):
    _, written = fake
    published = []
    for n in range(10):
        arrive_at(n, n + 1, published)
    back = 10 + CONFIG["rules"]["silence"]["silentSeconds"]
    arrive_at(back, back + 1, published)
    assert written == []  # it waits for the missing seconds first

    arrive_at(back + 1, back + 1 + WAIT, published)

    assert opened(published) == [("silence", MS + 10_000)]
    assert [(e["event"], e["sensorId"], e.get("closedAt")) for e in written] == [
        ("open", "engine-1", None),
        ("close", "engine-1", MS + back * 1000),
    ]
    arrive_at(back, 200, published)  # redelivered
    assert len(written) == 2


def test_seconds_skipped_while_the_queue_is_behind_are_not_silence(fake, arrive_at):
    # After an outage the backlog comes in order, one second of flight a second, but
    # second 100 comes first. It has waited long enough while seconds are still queued.
    valkey, written = fake
    published = []
    arrive_at(100, 150, published)
    for n in range(WAIT + 1):
        arrive_at(n, 150 + n, published)

    assert cursor(valkey) == SECOND + 101  # seconds 41 to 99 were given up
    assert written == published == []


# Integration: real Valkey and DynamoDB Local.


def stored(alerts_table) -> list[dict]:
    """Every alert item, numbers back to int/float, each checked against the contract."""
    items = json.loads(
        json.dumps(
            alerts_table.scan()["Items"],
            default=lambda d: int(d) if d == int(d) else float(d),
        )
    )
    for item in items:
        validator("alert").validate(item)
    return sorted(items, key=lambda i: i["alertKey"])


def spike_flight(flight_id=FLIGHT_ID) -> list[dict]:
    """16 s of ascent with a 2 s chamber_temp spike from second 10."""
    return [batch(n, spike=[10, 11], flight_id=flight_id) for n in range(16)]


def deliver(queues, messages) -> None:
    """Send each message and let the real loop handle it before the next."""
    for message in messages:
        queues.sqs.send_message(QueueUrl=queues.url, MessageBody=json.dumps(message))
        proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)


def expected_spike_alerts(flight_id=FLIGHT_ID) -> list[dict]:
    opened = MS + 10_000
    common = {
        "flightId": flight_id,
        "openedAt": opened,
        "sensorId": "engine-1.chamber_temp",
        "severity": "critical",
        "phase": "ascent",
        "peakValue": SPIKE,
        "ttl": opened // 1000 + 7 * 24 * 60 * 60,
    }
    return [
        {
            **common,
            "alertKey": f"{opened}#engine-1.chamber_temp#rate_of_change",
            "rule": "rate_of_change",
            # The jump back down is itself too fast; the next reading is normal.
            "closedAt": MS + 12_100,
        },
        {
            **common,
            "alertKey": f"{opened}#engine-1.chamber_temp#threshold",
            "rule": "threshold",
            "closedAt": MS + 12_000,
        },
    ]


def without_detail(items: list[dict]) -> list[dict]:
    return [{k: v for k, v in i.items() if k != "detail"} for i in items]


@pytest.mark.integration
def test_spike_opens_and_closes_one_threshold_and_one_rate_alert(
    queues, table, alerts_table
):
    deliver(queues, spike_flight())

    items = stored(alerts_table)
    assert without_detail(items) == expected_spike_alerts()
    assert all(i["detail"] for i in items)


@pytest.mark.integration
def test_spike_on_a_critical_sensor_emails_once_and_redelivery_does_not(
    queues, table, emails
):
    deliver(queues, spike_flight())  # threshold and rate_of_change both open

    [body] = emails()
    assert f"Flight: {FLIGHT_ID}" in body
    assert "Sensor: engine-1.chamber_temp" in body

    deliver(queues, spike_flight())
    assert emails() == []


@pytest.mark.integration
def test_spike_in_a_batch_redelivered_after_a_crash_still_alerts_once(
    queues, table, alerts_table, emails, monkeypatch
):
    messages = [batch(n, spike=[10]) for n in range(16)]
    deliver(queues, messages[:10])
    real, buffered = alerts.buffer, []

    def crash_on_first_10(messages, now):
        seconds = [message["second"] - SECOND for message in messages]
        buffered.extend(seconds)
        if 10 in seconds and buffered.count(10) == 1:
            raise ConnectionError("killed after store, before buffer")
        return real(messages, now)

    monkeypatch.setattr(alerts, "buffer", crash_on_first_10)
    deliver(queues, messages[10:11])
    for message in messages[11:]:
        queues.sqs.send_message(QueueUrl=queues.url, MessageBody=json.dumps(message))
    for _ in range(10):
        proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=1)
        if len(stored(alerts_table)) == 2:
            break

    assert buffered.index(11) < buffered.index(10, 1)  # 10 was redelivered after 11
    assert [(i["rule"], i["openedAt"]) for i in stored(alerts_table)] == [
        ("rate_of_change", MS + 10_000),
        ("threshold", MS + 10_000),
    ]  # and no dropout
    assert len(emails()) == 1


@pytest.mark.integration
def test_redelivered_messages_change_no_alert(queues, table, alerts_table):
    deliver(queues, spike_flight())
    first = stored(alerts_table)

    deliver(queues, spike_flight())

    assert stored(alerts_table) == first
    published = []
    for message in spike_flight():
        alerts.record(message, published.append)
    assert published == []
    assert stored(alerts_table) == first


@pytest.mark.integration
def test_a_message_redriven_after_its_state_expired_raises_no_second_alert(
    queues, table, alerts_table, emails, clock, caplog
):
    deliver(queues, spike_flight())
    first = stored(alerts_table)
    assert len(first) == len(emails()) + 1 == 2
    table.delete_item(
        Key={"flightSensor": f"{FLIGHT_ID}#engine-1.vibration", "second": SECOND + 11}
    )
    valkey = alerts._valkey()
    for key in valkey.keys("*"):
        valkey.expire(key, valkey.ttl(key) - STATE_LIFE)
    clock.ahead += STATE_LIFE
    assert valkey.keys() == [f"phase:{FLIGHT_ID}".encode()]

    deliver(queues, spike_flight()[11:12])  # in mid-spike, so it would open two alerts
    clock.ahead += WAIT
    proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=0)

    assert stored(alerts_table) == first
    assert emails() == []
    assert len(table.scan()["Items"]) == 16 * len(CONFIG["sensorTypes"])  # stored again
    assert f"{ENGINE}: rules skip 1 old batches" in caplog.text
    assert valkey.keys() == [f"phase:{FLIGHT_ID}".encode()]


@pytest.mark.integration
def test_the_keys_an_engines_flight_leaves_take_about_7400_bytes(alerts_table):
    """If this grows, so does the memory a flight takes, and fewer engines fit than ADR
    0001 says. Counts the keys alone, so no client's buffer can change it."""
    rng, messages = random.Random(1), [batch(n) for n in range(12)]
    for message in messages:
        for sensor_id, readings in message["readings"].items():
            spec = CONFIG["sensorTypes"][sensor_id.split(".")[1]]["phases"]["ascent"]
            for r in readings:  # every digit, as the simulator sends
                r["value"] = spec["nominal"] + spec["noise"] * rng.uniform(-1, 1)
    alerts.buffer(messages, SECOND)
    alerts.drain_all(SECOND, unexpected, unexpected)

    valkey = alerts._valkey()
    # One set for all engines, which an engine leaves soon after its flight.
    keys = {*valkey.keys("*")} - {alerts.HEARD.encode()}
    assert len(keys) == 28  # 26 rule states, the cursor and the phase start
    size = sum(valkey.memory_usage(key, samples=0) for key in keys)
    assert size == pytest.approx(7400, rel=0.05)


@pytest.mark.integration
def test_an_open_whose_publish_failed_is_published_again_on_redelivery(
    alerts_table,
):
    messages = spike_flight()
    for message in messages[:10]:
        alerts.record(message)

    published = []

    def fail_rate(event):
        if event["rule"] == "rate_of_change":
            raise ConnectionError("SNS unreachable")
        published.append(event)

    with pytest.raises(ConnectionError):
        alerts.record(messages[10], fail_rate)  # after both alert items are put
    first = stored(alerts_table)
    assert len(first) == 2
    alerts.record(messages[10], published.append)

    assert [(e["event"], e["rule"]) for e in published] == [
        ("open", "threshold"),
        ("open", "rate_of_change"),  # again, though its put now fails its condition
    ]
    assert stored(alerts_table) == first
    alerts.record(messages[10], published.append)
    assert len(published) == 2  # cleared once published


@pytest.mark.integration
def test_out_of_order_seconds_raise_the_same_alerts(alerts_table):
    in_order = "20261109T140300Z-0001"
    for message in spike_flight(in_order):
        alerts.record(message)
    late = "20261109T140300Z-0002"
    messages = spike_flight(late)
    # second 1 before 0, and 12 (back to normal) before 11 (still spiking)
    for n in (1, 0, *range(2, 11), 12, 11, 13, 14, 15):
        alerts.record(messages[n])

    by_flight = {}
    for item in stored(alerts_table):
        by_flight.setdefault(item.pop("flightId"), []).append(item)
    assert by_flight[late] == by_flight[in_order]
    assert len(by_flight[late]) == 2


@pytest.mark.integration
def test_concurrent_updates_of_one_sensor_lose_no_state(alerts_table, monkeypatch):
    for message in spike_flight()[:10]:
        alerts.record(message)
    # Both threads read the same threshold state before either saves it.
    barrier, waited = threading.Barrier(2, timeout=10), set()
    real = alerts.VALUE_RULES["threshold"]

    def racing(config, state, readings, ctx):
        if ctx.sensor_id == "engine-1.chamber_temp" and (
            threading.get_ident() not in waited
        ):
            waited.add(threading.get_ident())
            barrier.wait()
        return real(config, state, readings, ctx)

    monkeypatch.setitem(alerts.VALUE_RULES, "threshold", racing)

    with ThreadPoolExecutor(2) as pool:
        # list() re-raises an exception from either thread
        list(pool.map(lambda n: alerts.record(batch(n, spike=[10, 11])), (10, 11)))

    assert len(waited) == 2
    threshold = [i for i in stored(alerts_table) if i["rule"] == "threshold"]
    assert len(threshold) == 1  # a lost update would let both seconds open one
    state = json.loads(
        alerts._valkey().get(f"rule:{FLIGHT_ID}:engine-1.chamber_temp:threshold")
    )
    assert state["lastTs"] == MS + 11_900


def for_engine_2(message) -> dict:
    return json.loads(json.dumps(message).replace("engine-1", "engine-2"))


@pytest.fixture
def between_read_and_save(monkeypatch):
    """Call with a function: it runs once, after the next Batch's state is read and before
    it is saved. Returns the seconds the Rules then ran on, one per attempt."""
    real = alerts.VALUE_RULES["threshold"]

    def arrange(write) -> list[int]:
        attempts, waiting = [], [write]

        def racing(config, state, readings, ctx):
            if ctx.sensor_id == "engine-1.chamber_temp":
                attempts.append(ctx.second - SECOND)
                if waiting:
                    waiting.pop()()
            return real(config, state, readings, ctx)

        monkeypatch.setitem(alerts.VALUE_RULES, "threshold", racing)
        return attempts

    return arrange


@pytest.mark.integration
def test_the_rules_rerun_if_another_processor_saved_the_sensors_state(
    alerts_table, between_read_and_save
):
    for n in range(10):
        alerts.record(batch(n))
    published = []
    attempts = between_read_and_save(
        lambda: alerts.record(batch(10, spike=[10, 11]), published.append)
    )

    alerts.record(batch(11, spike=[10, 11]), published.append)

    assert attempts == [11, 10, 11]
    assert opened(published) == SPIKE_OPENS  # second 11 saw them open


@pytest.mark.integration
def test_the_rules_rerun_if_another_engine_moved_the_phase_start(
    alerts_table, between_read_and_save
):
    earlier = for_engine_2(batch(0))
    attempts = between_read_and_save(lambda: alerts.record(earlier))
    published = []

    alerts.record(batch(5, spike=[5]), published.append)

    assert attempts == [5, 5]
    assert opened(published) == [("threshold", MS + 5000)]  # 5 s of grace are over
    starts = json.loads(alerts._valkey().get(f"phase:{FLIGHT_ID}"))
    assert starts == {"ascent": SECOND}


@pytest.mark.integration
def test_engines_of_one_flight_do_not_make_each_others_rules_rerun(
    alerts_table, between_read_and_save
):
    alerts.record(batch(0))
    other = for_engine_2(batch(1))
    attempts = between_read_and_save(lambda: alerts.record(other))

    alerts.record(batch(1))

    assert attempts == [1]


@pytest.mark.integration
def test_a_drainer_whose_lock_expired_never_moves_the_cursor_back(
    alerts_table, monkeypatch
):
    valkey = alerts._valkey()
    published, real = [], alerts.detect
    for n in range(10):
        arrive(n, 0, published)

    def slow(message):
        monkeypatch.setattr(alerts, "detect", real)
        valkey.delete(f"drain:{ENGINE}")  # it expires while second 10 is recorded
        arrive(11, 0, published, spike=[11])  # another processor drains 10 and 11
        alerts.buffer([batch(13)], 0)  # behind a gap
        return real(message)

    alerts.buffer([batch(10)], 0)
    monkeypatch.setattr(alerts, "detect", slow)
    with pytest.raises(LockNotOwnedError):
        alerts.drain(ENGINE, 0, published.append, unexpected)

    assert opened(published) == SPIKE_11_OPENS
    assert int(valkey.get(f"cursor:{ENGINE}")) == SECOND + 12
    assert valkey.hkeys(f"buffer:{ENGINE}") == [str(SECOND + 13).encode()]
    assert valkey.smembers(alerts.BUFFERED) == {ENGINE.encode()}


@pytest.mark.integration
def test_an_in_order_batch_without_alerts_takes_nine_valkey_calls(network_calls):
    arrive(0, 0, [])  # loads the lock's scripts
    for n, missing in [(1, []), (2, ["fuel_flow", "vibration"])]:
        alerts.buffer([batch(n, missing=missing)], 0)
        network_calls.clear()

        alerts.drain_all(0, unexpected, unexpected)

        assert network_calls == {"valkey": 9}
    assert alerts._valkey().keys("buffer*") == []


@pytest.mark.integration
def test_catching_up_takes_five_valkey_calls_a_batch(network_calls):
    arrive(0, 0, [])
    alerts.buffer([batch(n) for n in range(1, 21)], 0)
    network_calls.clear()

    alerts.drain_all(0, unexpected, unexpected)

    # The buffer is read once. The first batch needs no renewal of the lock.
    assert network_calls == {"valkey": 4 + 20 * 5}
    assert int(alerts._valkey().get(f"cursor:{ENGINE}")) == SECOND + 21


@pytest.mark.integration
def test_a_crash_between_any_two_calls_loses_no_alert_and_opens_none_twice(
    network_calls, alerts_table
):
    crashes, crashed = 0, True
    while crashed:
        flight_id = f"{FLIGHT_ID[:-4]}{crashes:04x}"
        messages, published = spike_flight(flight_id), []

        def publish(event, published=published):
            network_calls.count("publish")
            published.append(event)

        alerts.buffer(messages[:10], 0)
        alerts.drain_all(0, unexpected, unexpected)
        alerts.buffer(messages[10:], 0)
        network_calls.clear()
        network_calls.crash_after = crashes
        try:
            alerts.drain_all(0, publish, unexpected)
            crashed = False
        except Crash:
            crashes += 1
        network_calls.crash_after = None
        alerts._valkey.cache_clear()  # a restarted process has its own connections
        valkey = alerts._valkey()
        valkey.delete(f"drain:{flight_id}:engine-1")  # it expires

        alerts.drain_all(0, publish, unexpected)

        items = [i for i in stored(alerts_table) if i["flightId"] == flight_id]
        assert without_detail(items) == expected_spike_alerts(flight_id)
        assert {*opened(published)} == {*SPIKE_OPENS}
        # Emails are at least once: a crash before the event is cleared repeats that one.
        assert len(published) <= 2 + crashed
        assert int(valkey.get(f"cursor:{flight_id}:engine-1")) == SECOND + 16
        assert valkey.keys("buffer*") == []
    assert crashes > 40


@pytest.mark.integration
def test_present_but_corrupt_sensor_raises_no_dropout(alerts_table):
    for n in range(6):
        alerts.record(batch(n, missing=["fuel_flow"], corrupt=["tank_pressure"]))
    alerts.record(batch(6))

    assert [
        (i["sensorId"], i["rule"], i["openedAt"], i.get("closedAt"), i["peakValue"])
        for i in stored(alerts_table)
    ] == [("engine-1.fuel_flow", "dropout", MS, MS + 6000, None)]


@pytest.mark.integration
def test_an_empty_batch_stores_nothing_and_its_absent_sensors_drop_out(
    queues, table, alerts_table
):
    every_type = list(CONFIG["sensorTypes"])
    empty = [batch(n, missing=every_type) for n in range(2, 6)]
    assert all(m["readings"] == m["rejectedCounts"] == {} for m in empty)

    deliver(queues, [batch(0), batch(1), *empty, batch(6)])

    stored_seconds = {int(i["second"]) for i in table.scan()["Items"]}
    assert stored_seconds == {SECOND, SECOND + 1, SECOND + 6}
    assert [
        (i["sensorId"], i["rule"], i["openedAt"], i.get("closedAt"))
        for i in stored(alerts_table)
    ] == [
        (f"engine-1.{t}", "dropout", MS + 2000, MS + 6000) for t in sorted(every_type)
    ]


@pytest.mark.integration
def test_writes_apply_once_and_a_peak_only_if_further_from_nominal(alerts_table):
    key = {
        "flightId": FLIGHT_ID,
        "sensorId": "engine-1.chamber_temp",
        "rule": "threshold",
        "openedAt": MS,
    }
    opened = {
        "event": "open",
        **key,
        "severity": "critical",
        "phase": "ascent",
        "peakValue": 4700,
        "detail": "chamber_temp spiked",
    }

    def peak(value):
        event = {"event": "peak", **key, "peakValue": value}
        return alerts._write({**event, "nominal": CHAMBER["nominal"]})  # 3300

    assert alerts._write(opened)
    assert not alerts._write(opened)
    assert [peak(v) for v in (4800, 4750, 2000, 1700, 1800)] == [
        True,
        False,  # a late, less extreme peak
        False,
        True,  # further from nominal on the other side
        False,
    ]
    closed = {"event": "close", **key, "closedAt": MS + 5000, "peakValue": 1700}
    assert alerts._write(closed)
    assert not alerts._write({**closed, "closedAt": MS + 6000})
    [item] = stored(alerts_table)
    assert (item["peakValue"], item["closedAt"]) == (1700, MS + 5000)
