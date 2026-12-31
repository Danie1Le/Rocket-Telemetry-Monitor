"""The poll loop finds silent engines (docs/adr/0003): when it opens an alert, and when not.

The unit tests run the real loop on a simulated queue and clock."""

import json
import time
from functools import cache
from types import SimpleNamespace

import pytest
from conftest import Crash
from test_alerts import (
    CONFIG,
    FLIGHT_ID,
    MS,
    SECOND,
    WAIT,
    FakeValkey,
    batch,
    opened,
    stored,
    unexpected,
    without_detail,
)

from processor import __main__ as proc
from processor import alerts

SILENT = CONFIG["rules"]["silence"]["silentSeconds"]
FLIGHT_SECONDS = sum(p["durationSeconds"] for p in CONFIG["phases"])
VISIBILITY = 30


@cache
def at(n, engine=1, flight_id=FLIGHT_ID) -> dict:
    """Second n's normal batch, with one reading a sensor to keep the tests fast."""
    message = batch(n, flight_id=flight_id)
    for sensor_id, readings in message["readings"].items():
        message["readings"][sensor_id] = [readings[n % 2]]
    return json.loads(json.dumps(message).replace("engine-1", f"engine-{engine}"))


class Sim:
    """The queue and the clock of a poll loop. `now` is in seconds of the flight. An
    engine's batch for second n is on the queue at n + 1, unless sent `at` another time."""

    def __init__(self):
        self.now, self.queue, self.events, self.emails = 0, [], [], []

    def send(self, engine, seconds, sent_at=None):
        for n in seconds:
            visible = n + 1 if sent_at is None else sent_at
            self.queue.append(SimpleNamespace(engine=engine, n=n, visible=visible))

    def receive_message(self, MaxNumberOfMessages, WaitTimeSeconds, **kwargs):
        until = self.now + WaitTimeSeconds
        first = min((m.visible for m in self.queue), default=until)
        self.now = max(self.now, min(first, until))
        got = [m for m in self.queue if m.visible <= self.now][:MaxNumberOfMessages]
        for m in got:
            m.visible = self.now + VISIBILITY
        return {
            "Messages": [
                {
                    "MessageId": f"{m.engine}/{m.n}",
                    "ReceiptHandle": id(m),
                    "Body": json.dumps(at(m.n, m.engine)),
                }
                for m in got
            ]
        }

    def delete_message_batch(self, QueueUrl, Entries):
        gone = {e["ReceiptHandle"] for e in Entries}
        self.queue = [m for m in self.queue if id(m) not in gone]
        return {}

    def send_message(self, **kwargs):
        pytest.fail("dead-lettered")

    def run(self, until):
        while self.now < until:
            try:
                proc.poll(self, "q", "dlq")
            except ConnectionError:  # as run() does
                self.now += proc.RETRY_SECONDS

    def restart(self, down_for):
        """Every processor is down, then a new one starts."""
        proc.watched = None
        self.now += down_for

    def alerts(self):
        """(event, engine, second, when it was written)"""
        return [
            (
                e["event"],
                e["sensorId"],
                e.get("closedAt", e["openedAt"]) // 1000 - SECOND,
            )
            for e, _ in self.events
        ]


@pytest.fixture
def sim(monkeypatch, dynamo):
    sim, valkey = Sim(), FakeValkey()
    monkeypatch.setattr(time, "time", lambda: SECOND + sim.now)
    monkeypatch.setattr(alerts, "_valkey", lambda: valkey)
    monkeypatch.setattr(alerts, "_write", lambda e: sim.events.append((e, sim.now)))
    monkeypatch.setattr(alerts, "notify", sim.emails.append)
    sim.valkey, sim.dynamo = valkey, dynamo
    return sim


def test_a_silent_engine_among_flying_ones_raises_one_alert_and_closes_when_back(sim):
    sim.send(1, [*range(60), *range(110, 180)])
    sim.send(2, range(180))
    sim.run(105)
    assert sim.alerts() == [("open", "engine-1", 60)]
    [(event, seen_at)] = sim.events
    assert seen_at == 101  # 41 s after its first missing second began
    assert sim.emails == [event]

    sim.run(300)
    assert sim.alerts() == [("open", "engine-1", 60), ("close", "engine-1", 110)]
    assert len(sim.emails) == 1
    assert alerts.HEARD not in sim.valkey.data


@pytest.mark.parametrize("last", [50, 57, 63])
def test_the_only_engine_going_silent_is_found_by_an_empty_long_poll(sim, last):
    sim.send(1, range(last + 1))
    sim.run(170)
    assert sim.alerts() == [("open", "engine-1", last + 1)]
    [(_, seen_at)] = sim.events
    assert 41 <= seen_at - last <= 61


def test_every_engine_going_silent_raises_an_alert_each(sim):
    for engine in (1, 2, 3):
        sim.send(engine, range(60 + engine))
    sim.run(170)
    assert sorted(sim.alerts()) == [("open", f"engine-{e}", 60 + e) for e in (1, 2, 3)]


def test_an_engine_is_checked_with_one_call_a_poll(sim, monkeypatch):
    """Not one for each engine that flies normally."""
    checked = []
    monkeypatch.setattr(alerts, "_check_engine", lambda *args: checked.append(args[0]))
    for engine in (1, 2):
        sim.send(engine, range(FLIGHT_SECONDS))
    sim.run(FLIGHT_SECONDS)
    assert checked == []


# Case 1: the flight ended.


@pytest.mark.parametrize("lost", [0, 1, 2, SILENT - 1])
def test_a_flight_that_ends_raises_nothing_even_if_its_last_batches_are_lost(sim, lost):
    sim.send(1, range(FLIGHT_SECONDS - lost))
    sim.send(2, range(FLIGHT_SECONDS))
    sim.run(FLIGHT_SECONDS + 200)
    assert sim.events == []
    assert alerts.HEARD not in sim.valkey.data  # neither engine is looked at again


# Case 2: the queue is behind.


def test_a_steady_backlog_of_partial_receives_is_not_silence(sim):
    # The queue delivers every batch 10 minutes late, engine 2's a while before engine 1's.
    for n in range(100):
        sim.send(1, [n], sent_at=600 + n + 35)
        sim.send(2, [n], sent_at=600 + n)
    sim.run(660)
    assert sim.events == []


def test_silence_is_judged_by_what_the_queue_has_delivered_not_by_the_clock(sim):
    sim.send(1, range(60), sent_at=100)
    # Engine 2's seconds come through at half speed: 3 s of clock for every 2 of flight.
    for n in range(120):
        sim.send(2, [n], sent_at=100 + n * 3 // 2)
    sim.run(270)
    [(event, seen_at)] = sim.events
    assert event["openedAt"] == MS + 60_000
    assert seen_at == 100 + 100 * 3 // 2  # when second 100 came through


def test_no_check_after_a_full_receive(sim, monkeypatch):
    sim.send(1, range(50))
    sim.run(50)
    for engine in range(2, 12):
        sim.send(engine, range(50, 100))
    checks = []
    monkeypatch.setattr(alerts, "check_silence", lambda *args: checks.append(args))
    sim.run(99)
    assert checks == []
    sim.queue = [m for m in sim.queue if m.engine != 11]  # nine from now on
    sim.run(100)
    assert len(checks) == 1


# Case 3: every processor was down, and the backlog comes in any order.


@pytest.mark.parametrize("down_for", [31, 45, 300])
@pytest.mark.parametrize("frozen", [False, True])
def test_catching_up_after_every_processor_was_down(sim, down_for, frozen):
    for engine in (1, 2):
        sim.send(engine, range(50))
    sim.run(50)
    if frozen:  # the same process goes on, as after its host was suspended
        sim.now += down_for
    else:
        sim.restart(down_for)
    back = sim.now
    # Engine 2's batches all come first, a few at a time. Engine 1's take another 35 s, and
    # of those the later ones come first.
    for n in range(50, 100):
        sim.send(2, [n], sent_at=back + (n - 50) // 4)
        sim.send(1, [n], sent_at=back + 35 + (99 - n) // 10)
    sim.run(back + 400)
    # Both stop at second 99, which is silence.
    assert {e["openedAt"] for e, _ in sim.events} == {MS + 100_000}
    assert min(when for _, when in sim.events) >= back + 40


def test_a_silence_from_before_the_outage_is_still_found_after_it(sim):
    sim.send(1, range(50))
    sim.send(2, range(60))
    sim.run(60)
    sim.restart(300)
    sim.run(sim.now + 100)
    assert sorted(sim.alerts()) == [("open", "engine-1", 50), ("open", "engine-2", 60)]


@pytest.mark.parametrize("part", ["queue", "readings", "valkey"])
def test_an_outage_around_the_processor_is_not_silence(sim, monkeypatch, part):
    """While it lasts and for up to a visibility timeout after it, batches are held back."""
    down = range(60, 105)

    def when_up(real):
        def call(*args, **kwargs):
            if sim.now in down:
                raise ConnectionError(f"{part} unreachable")
            return real(*args, **kwargs)

        return call

    if part == "queue":
        monkeypatch.setattr(sim, "receive_message", when_up(sim.receive_message))
    elif part == "readings":
        real = proc.readings.store
        monkeypatch.setattr(
            proc.readings,
            "store",
            lambda ms: [False] * len(ms) if sim.now in down else real(ms),
        )
    else:
        monkeypatch.setattr(alerts, "buffer", when_up(alerts.buffer))
        monkeypatch.setattr(alerts, "drain_all", when_up(alerts.drain_all))
    for engine in (1, 2):
        sim.send(engine, range(FLIGHT_SECONDS))
    sim.run(FLIGHT_SECONDS + 100)
    assert sim.events == []
    assert sim.queue == []


def test_a_batch_left_for_redelivery_twice_is_waited_for(sim, monkeypatch):
    sim.send(1, range(61))
    sim.send(2, range(FLIGHT_SECONDS))
    refused, real = [], proc.readings.store

    def refuse_twice(messages):
        complete = real(messages)
        for i, items in enumerate(messages):
            key = items[0]["flightSensor"].split("#")[1], items[0]["second"] - SECOND
            if key == ("engine-1.chamber_temp", 60) and len(refused) < 2:
                refused.append(sim.now)
                complete[i] = False
        return complete

    monkeypatch.setattr(proc.readings, "store", refuse_twice)
    sim.run(170)
    assert refused == [61, 91]  # so it was recorded at 121, 61 s after the one before
    assert sim.alerts() == [("open", "engine-1", 61)]


def test_the_wait_starts_again_after_a_failed_delete(sim, monkeypatch):
    def unreachable(**kwargs):
        raise ConnectionError("SQS unreachable")

    sim.send(1, range(2))
    sim.run(1)
    assert proc.watched == (SECOND + 1, SECOND + 1)
    monkeypatch.setattr(sim, "delete_message_batch", unreachable)
    sim.run(2)
    assert proc.watched is None


def test_a_long_drain_does_not_shorten_the_wait(sim, monkeypatch):
    real = alerts.detect

    def slow(message):
        sim.now += 1
        return real(message)

    monkeypatch.setattr(alerts, "detect", slow)
    alerts.buffer([at(n) for n in range(25)], SECOND + 60)
    sim.now = 60
    alerts.drain_all(SECOND + 60, unexpected, unexpected)
    assert list(sim.valkey.data[alerts.HEARD].values()) == [SECOND + 60 + 25]


# Case 4: another processor has the engine's batches.


@pytest.mark.parametrize("storing_for", [1, 19, 38])
def test_batches_another_processor_has_just_received_are_waited_for(sim, storing_for):
    sim.send(1, range(60))
    sim.send(2, range(FLIGHT_SECONDS))
    sim.run(61)
    # It received second 60 on time, and buffers it only now.
    sim.run(61 + storing_for)
    alerts.buffer([at(60)], SECOND + sim.now)
    sim.send(1, range(61, sim.now), sent_at=sim.now + 1)
    sim.send(1, range(sim.now, FLIGHT_SECONDS))
    sim.run(300)
    assert sim.events == []


def test_an_engine_with_batches_behind_a_gap_is_not_silent(sim):
    sim.send(1, range(60))
    sim.send(2, range(FLIGHT_SECONDS))
    sim.run(61)
    # Second 60 is lost. The other processor buffers all that come after it.
    alerts.buffer([at(n) for n in range(61, 64)], SECOND + 100)
    sim.run(100 + WAIT - 1)
    assert sim.events == []  # though the last recorded batch is 80 s old
    sim.run(300)
    # The rules got them at 140, and nothing has come since.
    assert sim.alerts() == [("open", "engine-1", 64)]
    assert sim.events[0][1] >= 100 + WAIT + SILENT


def test_an_engine_another_processor_is_draining_is_left_to_it(sim):
    sim.send(1, range(60))
    sim.run(60)
    other = sim.valkey.lock(f"drain:{FLIGHT_ID}:engine-1", 10, False)
    other.acquire()
    sim.run(130)
    assert sim.events == []
    other.release()
    sim.run(150)
    assert sim.alerts() == [("open", "engine-1", 60)]


def test_a_batch_recorded_since_the_engine_was_listed_counts(sim, monkeypatch):
    # A minute behind: the batch recorded meanwhile is itself more than 40 s old.
    sim.send(1, range(40), sent_at=60)
    sim.run(80)
    real = sim.valkey.zrangebyscore

    def meanwhile(*args):
        found = real(*args)
        if found:
            monkeypatch.setattr(sim.valkey, "zrangebyscore", real)
            alerts.buffer([at(40)], SECOND + sim.now)
            alerts.drain_all(SECOND + sim.now, sim.emails.append, unexpected)
        return found

    monkeypatch.setattr(sim.valkey, "zrangebyscore", meanwhile)
    sim.run(100)
    assert sim.valkey.zrangebyscore == real  # it was listed
    assert sim.events == []


# Case 5: a processor died with the engine's batches.


@pytest.mark.parametrize("others", [0, 1])
def test_batches_of_a_processor_that_died_are_waited_for(sim, others):
    sim.send(1, range(60))
    for engine in range(2, 2 + others):
        sim.send(engine, range(FLIGHT_SECONDS))
    sim.run(60)
    # It received the last two batches engine 1 sends, and died: they come back 30 s later.
    sim.send(1, [60, 61], sent_at=62 + VISIBILITY)
    sim.run(62 + VISIBILITY + 5)
    assert sim.events == []
    sim.run(170)
    assert sim.alerts() == [("open", "engine-1", 62)]


# Case 6: there is no state to judge by.


def test_an_engine_whose_state_expired_is_forgotten(sim):
    sim.send(1, range(60))
    sim.run(60)
    sim.valkey.pass_time(alerts.STATE_TTL_SECONDS)
    sim.restart(alerts.STATE_TTL_SECONDS)
    sim.run(sim.now + 100)
    assert sim.events == []
    assert set(sim.valkey.data) == {f"phase:{FLIGHT_ID}"}


def test_an_engine_whose_batches_were_too_old_for_the_rules_raises_nothing(sim):
    sim.now = alerts.STATE_TTL_SECONDS + 100
    sim.send(1, range(60), sent_at=sim.now)
    sim.run(sim.now + 200)
    assert sim.events == []
    assert alerts.HEARD not in sim.valkey.data


# Whatever goes wrong, the alert is raised once, and the next batch closes it.


def test_an_alert_raised_too_early_is_closed_by_the_late_batch(sim):
    # Second 60 came back only after two processors died with it.
    sim.send(1, range(60))
    sim.send(1, [60], sent_at=62 + 2 * VISIBILITY)
    sim.run(130)
    assert sim.alerts() == [("open", "engine-1", 60), ("close", "engine-1", 60)]


def test_a_gap_nobody_noticed_opens_and_closes_at_once(sim, monkeypatch):
    monkeypatch.setattr(alerts, "check_silence", lambda *args: None)
    sim.send(1, [*range(60), *range(110, 130)])
    sim.run(200)
    assert sim.alerts() == [("open", "engine-1", 60), ("close", "engine-1", 110)]
    assert len(sim.emails) == 1


@pytest.mark.parametrize("fails", ["_write", "notify"])
def test_a_failed_write_or_email_is_retried_by_the_next_poll(sim, monkeypatch, fails):
    failures, real = [], getattr(alerts, fails)

    def fail_once(event):
        if event["event"] == "open" and not failures:
            failures.append(event)
            raise ConnectionError("unreachable")
        return real(event)

    monkeypatch.setattr(alerts, fails, fail_once)
    sim.send(1, range(60))
    sim.send(3, range(60))
    sim.run(170)
    assert len(failures) == 1
    assert {e["sensorId"] for e in sim.emails} == {"engine-1", "engine-3"}
    assert len(sim.emails) == 2
    assert alerts.HEARD not in sim.valkey.data


def test_a_batch_that_arrives_before_the_retry_writes_the_open_first(sim, monkeypatch):
    sim.send(1, range(60))
    sim.run(80)
    real = alerts._write

    def unreachable(event):
        raise ConnectionError("DynamoDB unreachable")

    monkeypatch.setattr(alerts, "_write", unreachable)
    sim.run(105)
    assert sim.events == []
    monkeypatch.setattr(alerts, "_write", real)
    alerts.record(at(110), sim.emails.append)
    assert sim.alerts() == [("open", "engine-1", 60), ("close", "engine-1", 110)]


def test_a_slow_check_does_not_forget_a_batch_recorded_meanwhile(sim, monkeypatch):
    slow = [True]

    def publish(event):
        sim.emails.append(event)
        if slow:
            slow.pop()
            sim.valkey.locks.clear()  # it expires, and another processor takes over
            alerts.buffer([at(60)], SECOND + sim.now)
            alerts.drain_all(SECOND + sim.now, sim.emails.append, unexpected)

    monkeypatch.setattr(alerts, "notify", publish)
    sim.send(1, range(60))
    sim.run(170)
    # The other processor also wrote the open again: it was still pending.
    assert list(dict.fromkeys(sim.alerts())) == [
        ("open", "engine-1", 60),
        ("close", "engine-1", 60),
        ("open", "engine-1", 61),
    ]


# Integration: real Valkey, DynamoDB Local and SQS.


def expected_alert(flight_id=FLIGHT_ID, **closed) -> dict:
    return {
        "flightId": flight_id,
        "alertKey": f"{MS + 10_000}#engine-1#silence",
        "openedAt": MS + 10_000,
        "sensorId": "engine-1",
        "rule": "silence",
        "severity": "critical",
        "phase": "ascent",
        "peakValue": None,
        "ttl": SECOND + 10 + 7 * 24 * 60 * 60,
        **closed,
    }


def watch_for(queues, clock, seconds) -> None:
    """Empty polls while the clock moves on."""
    for _ in range(0, seconds, 20):
        clock.ahead += 20
        proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=0)


@pytest.mark.integration
def test_silence_opens_emails_and_closes_through_the_real_loop(
    queues, table, alerts_table, emails, clock
):
    clock.ahead -= 45  # second 15 of the flight
    alerts.buffer([at(n) for n in range(10)], SECOND)
    proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=0)
    watch_for(queues, clock, 80)

    assert without_detail(stored(alerts_table)) == [expected_alert()]
    [body] = emails()
    assert "Engine: engine-1\nRule: silence\n" in body
    assert alerts._valkey().keys(alerts.HEARD) == []

    alerts.buffer([at(80)], SECOND)
    proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=0)
    assert without_detail(stored(alerts_table)) == [
        expected_alert(closedAt=MS + 80_000)
    ]
    assert emails() == []
    assert alerts._valkey().zcard(alerts.HEARD) == 1


@pytest.mark.integration
def test_the_check_adds_one_valkey_call_to_a_poll(queues, clock, network_calls):
    alerts.buffer([at(0)], SECOND)

    def calls():
        network_calls.clear()
        proc.poll(queues.sqs, queues.url, queues.dlq, wait_seconds=0)
        return dict(network_calls)

    calls()
    assert calls() == {"sqs.ReceiveMessage": 1, "valkey": 1}  # not long enough yet
    clock.ahead += 20
    calls()
    alerts.buffer([at(1)], SECOND)
    calls()  # the engine is flying
    clock.ahead += 20
    assert calls() == {"sqs.ReceiveMessage": 1, "valkey": 2}


@pytest.mark.integration
def test_a_crash_in_the_check_loses_no_alert_and_opens_none_twice(
    network_calls, alerts_table
):
    crashes, crashed = 0, True
    while crashed:
        flight_id, published = f"{FLIGHT_ID[:-4]}{crashes:04x}", []
        engine = f"{flight_id}:engine-1"
        alerts.buffer([at(n, flight_id=flight_id) for n in range(10)], SECOND)
        alerts.drain(engine, SECOND, unexpected, unexpected)
        later = int(time.time()) + SILENT

        def publish(event, published=published):
            network_calls.count("publish")
            published.append(event)

        network_calls.clear()
        network_calls.crash_after = crashes
        try:
            alerts.check_silence(later, SECOND + 60, publish)
            crashed = False
        except Crash:
            crashes += 1
        network_calls.crash_after = None
        alerts._valkey.cache_clear()  # a restarted process has its own connections
        valkey = alerts._valkey()
        valkey.delete(f"drain:{engine}")  # it expires

        alerts.check_silence(later, SECOND + 60, publish)

        items = [i for i in stored(alerts_table) if i["flightId"] == flight_id]
        assert without_detail(items) == [expected_alert(flight_id)]
        assert {*opened(published)} == {("silence", MS + 10_000)}
        assert len(published) <= 1 + crashed
        assert valkey.keys(alerts.HEARD) == []
    assert crashes > 10
