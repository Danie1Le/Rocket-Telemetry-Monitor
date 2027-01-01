"""Run every rule on a batch, with rule state in Valkey, and record the alerts in DynamoDB.

Batches reach the rules through a per-engine reorder buffer in Valkey (`buffer`, `drain`),
so the rules see each engine's seconds in order even though SQS reorders messages
(docs/adr/0001-reorder-buffer-for-rule-evaluation.md).

A batch's state is read in one call and saved in one transaction, however many rules and
sensors there are: every call is a network round trip, and an engine catches up only as
fast as its batches' calls.

Each rule-state key also holds the events its rule raised but that are not yet written
(`pending`). They are saved with the state in one atomic update and cleared only once
written (and an open published), so a failed write is retried by the redelivery even though the rule then skips
the already-seen readings. An alert still open when its flight ends stays open: no
batch arrives to close it.

A silent engine sends no batch to run the rules on, so the poll loop looks for one
(`check_silence`, docs/adr/0003-silent-engines-are-found-by-the-poll-loop.md).
"""

import json
import logging
import os
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from functools import cache, partial

import boto3
import redis
from botocore.exceptions import ClientError
from jsonschema import ValidationError
from redis.exceptions import LockNotOwnedError

from processor import rules
from processor.contracts import load_sensors, validator
from processor.readings import to_dynamo

log = logging.getLogger("processor")

TTL_SECONDS = 7 * 24 * 60 * 60
# Buffers, cursors and rule states, from their last write.
STATE_TTL_SECONDS = 6 * 60 * 60
# Without a cursor the rules skip a batch older than this: they may have run on it before
# the cursor expired. A younger one they cannot have seen. The cursor is written after the
# rules run on a batch or give its second up, at the earliest 7 s before that second (the
# future limit), so it would still be there. The 5 minutes cover those 7 s, two clocks 5 s
# apart, and the age of a drain's `now`: a loop stuck for about 2 minutes is killed.
MAX_AGE_WITHOUT_CURSOR_SECONDS = STATE_TTL_SECONDS - 5 * 60
# Written only when a phase starts, so it must outlive a load test's hours-long phase:
# without it the rules' grace starts again. One small key per flight.
PHASE_TTL_SECONDS = 24 * 60 * 60
# Renewed between batches, so a drainer that dies frees its engine within this.
DRAIN_LOCK_SECONDS = 10
BUFFERED = "buffered"  # set of "<flightId>:<engineId>" whose buffer is not empty
# sorted set of "<flightId>:<engineId>", by the clock time a batch of it last left the
# buffer for the rules; `check_silence` takes out an engine it is done with
HEARD = "heard"
# What `_leave` does, in one step.
LEAVE_BUFFER = """
local buffer, cursor, buffered, heard = unpack(KEYS)
local engine, ttl, to, now = unpack(ARGV, 1, 4)
if to ~= '' then
    -- Never back: a drainer whose lock expired mid-record may finish after the next one.
    local at = redis.call('get', cursor)
    if at and tonumber(at) > tonumber(to) then to = at end
    redis.call('set', cursor, to, 'EX', ttl)
end
if now ~= '' then redis.call('zadd', heard, now, engine) end
for i = 5, #ARGV do redis.call('hdel', buffer, ARGV[i]) end
local left = redis.call('exists', buffer)
if left == 0 then redis.call('srem', buffered, engine) end
return left
"""
VALUE_RULES = {
    "threshold": rules.threshold,
    "rate_of_change": rules.rate_of_change,
    "drift": rules.drift,
    "flatline": rules.flatline,
}


@cache
def _valkey():
    return redis.Redis.from_url(os.environ["VALKEY_URL"])


@cache
def _table():
    return boto3.resource("dynamodb").Table(os.environ["ALERTS_TABLE"])


@cache
def _sns():
    return boto3.client("sns")


def _update(keys: list[str], change):
    """Save change(states) -> ({key: new state}, result) atomically and return result.

    WATCH makes EXEC fail if another processor wrote one of `keys` in between; redis-py
    then reruns `change` on the newer states.
    """

    def apply(pipe):
        states = [json.loads(raw) if raw else {} for raw in pipe.mget(keys)]
        changed, result = change(states)
        pipe.multi()
        for key, state in changed.items():
            ttl = PHASE_TTL_SECONDS if key.startswith("phase:") else STATE_TTL_SECONDS
            pipe.set(key, json.dumps(state), ex=ttl)
        return result

    return _valkey().transaction(apply, *keys, value_from_callable=True)


def detect(message: dict) -> dict[str, list[dict]]:
    """Run the rules for each sensor expected in the message's batch.

    Value rules run on present sensors, dropout on all, silence once for the engine.
    Returns the pending events of each rule-state key that has any: new ones plus any an
    earlier call did not write.
    """
    config = load_sensors()
    flight_id, phase, second = message["flightId"], message["phase"], message["second"]
    phase_key, runs, now = f"phase:{flight_id}", [], int(time.time())
    for sensor_type in config["sensorTypes"]:
        sensor_id = f"{message['engineId']}.{sensor_type}"
        readings = message["readings"].get(sensor_id, [])
        corrupt = message.get("rejectedCounts", {}).get(sensor_id, 0)
        to_run = {**VALUE_RULES} if readings else {}
        to_run["dropout"] = rules.dropout
        for name, rule in to_run.items():
            key = f"rule:{flight_id}:{sensor_id}:{name}"
            runs.append((key, rule, sensor_id, readings, corrupt))
    engine_id = message["engineId"]
    runs.append((_silence_key(flight_id, engine_id), rules.silence, engine_id, [], 0))

    def run_all(states):
        starts, *states = states
        # The earliest second seen in a phase is its start, whatever the arrival order.
        start = min(starts.get(phase, second), second)
        changed, pending = {}, {}
        # Every engine of the flight WATCHes this key, so a write to it reruns the others'
        # rules. A start only moves earlier, so those writes, and the reruns, come to an end.
        if starts.get(phase) != start:
            changed[phase_key] = {**starts, phase: start}
        for run, state in zip(runs, states, strict=True):
            key, rule, sensor_id, readings, corrupt = run
            ctx = rules.Context(
                flight_id, sensor_id, phase, second - start, second, corrupt, now
            )
            changed[key] = _step(rule, config, readings, ctx, state)
            if events := changed[key]["pending"]:
                pending[key] = events
        return changed, pending

    return _update([phase_key, *(key for key, *_ in runs)], run_all)


def _silence_key(flight_id: str, engine_id: str) -> str:
    return f"rule:{flight_id}:{engine_id}:silence"


def _step(rule, config, readings, ctx, state):
    waiting = state.pop("pending", [])
    state, events = rule(config, state, readings, ctx)
    # A peak update needs the opening phase's nominal to tell which is more extreme.
    events = [
        {**e, "nominal": state["nominal"]} if e["event"] == "peak" else e
        for e in events
    ]
    state["pending"] = waiting + events
    return state


def record(message: dict, publish=lambda event: None) -> None:
    """Detect anomalies in a stored message, write its alerts and publish each open event.

    Email is at-least-once: an open event stays pending until it is written and
    published, so a failure in between publishes it again on the redelivery, even when
    its alert item already exists. A redelivery after success publishes nothing.
    An event that breaks the alert contract never will be written, so it is dropped:
    left pending, it would fail every later batch of its engine.
    """
    for key, events in detect(message).items():
        _deliver(key, events, publish)


def _deliver(key: str, events: list[dict], publish) -> None:
    """Write a rule-state key's pending events, publish the opens, then clear them."""
    for event in events:
        try:
            _write(event)
        except ValidationError as e:
            log.error("alert event dropped: %s: %s", e.message, event)
            continue
        if event["event"] == "open":
            publish(event)
    _update([key], partial(_written, key, events))


def buffer(messages: list[dict], now: int) -> None:
    """Hold stored messages' batches until `drain` reaches their seconds: all or none.

    The caller then deletes the SQS messages, so the batches live only in Valkey, as the
    rule state does. A redelivery, or a second copy in `messages`, keeps the first batch
    and its buffered time (`now`, epoch seconds).
    """
    # One transaction, so LEAVE_BUFFER never forgets an engine with a batch buffered.
    pipe = _valkey().pipeline()
    for message in messages:
        engine = f"{message['flightId']}:{message['engineId']}"
        held = json.dumps({"at": now, "message": message})
        pipe.hsetnx(f"buffer:{engine}", message["second"], held)
        pipe.expire(f"buffer:{engine}", STATE_TTL_SECONDS)
        pipe.sadd(BUFFERED, engine)
    pipe.execute()


def drain(engine: str, now: int, publish, dead_letter) -> None:
    """Record an engine's buffered batches in second order, from its flight's start.

    Stops at a missing second until the earliest later batch has been buffered for
    reorderWaitSeconds, then skips it: the rules see it as absent, like a batch never
    sent. A batch whose recording still fails after that wait is dead-lettered and
    skipped the same way. A batch before the next expected second is dropped. With no
    start to count from (a flightId that is not a real date), every batch is
    dead-lettered. With no cursor, a batch too old to tell whether the rules saw it is
    logged and dropped. Only one processor drains an engine at a time; the others return
    at once.
    """
    valkey = _valkey()
    with _drain_lock(engine) as lock:
        if not lock:
            return  # its holder, or the next poll, records what is buffered
        wait = load_sensors()["reorderWaitSeconds"]
        key = f"buffer:{engine}"
        cursor = valkey.get(f"cursor:{engine}")
        try:
            second = int(cursor or rules.flight_start(engine))
        except ValueError as e:
            log.warning("%s: every batch dead-lettered: %s", engine, e)
            for s, held in valkey.hgetall(key).items():
                lock.reacquire()  # as below: raises if another drainer took over
                dead_letter(json.loads(held)["message"])
                valkey.hdel(key, int(s))  # only once the DLQ has it
            _leave(engine)
            return
        if not cursor:
            second = max(second, now - MAX_AGE_WITHOUT_CURSOR_SECONDS)
        first, batches = second, {}
        while True:
            if second not in batches:
                # What was read is used up, or this second is missing: see what has arrived.
                held = valkey.hgetall(key)
                batches = {int(s): json.loads(b) for s, b in held.items()}
                if not cursor and (old := [s for s in batches if s < first]):
                    # Now, not at the end: if this drain fails once it has set the
                    # cursor, the next one takes them for batches the rules saw.
                    log.warning(
                        "%s: rules skip %d old batches, seconds %d-%d",
                        engine,
                        len(old),
                        min(old),
                        max(old),
                    )
                    _leave(engine, done=old)
            later, done, heard = [s for s in batches if s > second], [], ""
            if second in batches:
                held = batches[second]
                try:
                    record(held["message"], publish)
                except Exception:
                    if now - held["at"] < wait:
                        raise  # the next drain retries it
                    log.exception("%s: second %d dead-lettered", engine, second)
                    dead_letter(held["message"])
                # Not the drain's `now`, which a long drain leaves behind.
                done, heard = [second], int(time.time())
                second += 1
            elif later and now - min(batches[s]["at"] for s in later) >= wait:
                log.warning(
                    "%s: rules skip seconds %d-%d", engine, second, min(later) - 1
                )
                second = min(later)
            else:
                _leave(engine, done=[s for s in batches if s < second])
                return
            # After the record: a crash in between records the batch again, idempotently.
            if not _leave(engine, second, done, heard):
                return
            # Before every batch but the first, for which the lock is new: raises if it
            # expired and another drainer took over.
            lock.reacquire()


@contextmanager
def _drain_lock(engine: str):
    """Hold the engine's drain lock, or yield None if another processor has it."""
    lock = _valkey().lock(f"drain:{engine}", timeout=DRAIN_LOCK_SECONDS, blocking=False)
    if not lock.acquire():
        yield None
        return
    try:
        yield lock
    finally:
        with suppress(LockNotOwnedError):  # lost mid-record; keep the real error
            lock.release()


def drain_all(now: int, publish, dead_letter) -> None:
    """Drain every engine with buffered batches, so one behind a gap drains even when
    no new message arrives. A failing engine is logged and leaves the others draining."""
    for engine in _valkey().smembers(BUFFERED):
        try:
            drain(engine.decode(), now, publish, dead_letter)
        except Exception:
            log.exception("draining %s failed", engine.decode())


def check_silence(now: int, reached: int, publish) -> None:
    """Open the silence alert of every engine that has gone silent in mid-flight.

    That takes two things. By the clock `now`, no batch of the engine was recorded for
    silentSeconds. And `reached`, the newest second known to have come through the queue,
    is more than silentSeconds past the engine's last one: a queue that is behind is not
    silence. The caller decides when it knows enough to ask. A failing engine is logged,
    stays in HEARD for the next check, and leaves the others checked.
    """
    silent = load_sensors()["rules"]["silence"]["silentSeconds"]
    for engine in _valkey().zrangebyscore(HEARD, "-inf", now - silent):
        try:
            _check_engine(engine.decode(), now, reached, publish)
        except Exception:
            log.exception("checking %s for silence failed", engine.decode())


def _check_engine(engine: str, now: int, reached: int, publish) -> None:
    config, valkey = load_sensors(), _valkey()
    silent = config["rules"]["silence"]["silentSeconds"]
    with _drain_lock(engine) as lock:
        # Under the lock: another processor may have buffered or recorded a batch since.
        if not lock or valkey.exists(f"buffer:{engine}"):
            return
        heard = valkey.zscore(HEARD, engine)
        if heard is None or heard > now - silent:
            return
        flight_id, engine_id = engine.split(":")
        key = _silence_key(flight_id, engine_id)
        ctx = rules.Context(flight_id, engine_id, "", 0, reached, 0, now)

        def run(states):
            if not states[0]:  # expired, so nothing says when the engine last sent
                return {}, {}
            state = _step(rules.silence, config, None, ctx, states[0])
            return {key: state}, state

        state = _update([key], run)
        if events := state.get("pending"):
            _deliver(key, events, publish)
        # Last, so a crash before it only repeats the check. An alert is open, or none can
        # open any more: the engine's next batch puts it back.
        if reached - state.get("lastSecond", 0) > silent:
            # Raises if the lock expired: another processor may have put it back already.
            lock.reacquire()
            valkey.zrem(HEARD, engine)


def _leave(engine: str, cursor="", done=(), heard="") -> bool:
    """Drop the `done` seconds from the engine's buffer and move its cursor on, if one is
    given. `heard` is the clock time now if a batch leaves for the rules. An engine left
    with nothing buffered is forgotten: False."""
    keys = f"buffer:{engine}", f"cursor:{engine}", BUFFERED, HEARD
    args = engine, STATE_TTL_SECONDS, cursor, heard, *done
    return bool(_valkey().eval(LEAVE_BUFFER, len(keys), *keys, *args))


def notify(event: dict) -> None:
    """Email a critical alert's open, at most once per sensor (or engine) per cooldown.

    The cooldown starts only after the publish, so a crash or failure before it never
    loses the email: the redelivery sends it. Two racing processors may both send.
    """
    if event["severity"] != "critical":
        return
    key = f"cooldown:{event['sensorId']}"
    if _valkey().exists(key):
        return
    opened = datetime.fromtimestamp(event["openedAt"] / 1000, UTC).isoformat()
    of_engine = event["rule"] == "silence"
    value = [] if event["peakValue"] is None else [f"Value: {event['peakValue']}"]
    _sns().publish(
        TopicArn=os.environ["ALERTS_TOPIC_ARN"],
        Subject=f"Critical alert: {event['sensorId']} {event['rule']}",
        Message="\n".join(
            [
                f"Flight: {event['flightId']}",
                f"{'Engine' if of_engine else 'Sensor'}: {event['sensorId']}",
                f"Rule: {event['rule']}",
                *value,
                f"Opened at: {opened}",
                f"Detail: {event['detail']}",
            ]
        ),
    )
    _valkey().set(key, 1, ex=load_sensors()["alertCooldownSeconds"])


def _written(key, events, states):
    [state] = states
    state["pending"] = [e for e in state.get("pending", []) if e not in events]
    return {key: state}, None


def _write(event: dict) -> bool:
    """Apply one event to its alert item. False if it was already applied or is stale."""
    fields = {k: v for k, v in event.items() if k not in ("event", "nominal")}
    fields["alertKey"] = f"{event['openedAt']}#{event['sensorId']}#{event['rule']}"
    schema = validator("alert")
    try:
        if event["event"] == "open":
            item = {**fields, "ttl": event["openedAt"] // 1000 + TTL_SECONDS}
            schema.validate(item)
            _table().put_item(
                Item=to_dynamo(item),
                ConditionExpression="attribute_not_exists(alertKey)",
            )
            return True
        schema.evolve(schema={**schema.schema, "required": []}).validate(fields)
        if event["event"] == "peak":
            # Only a peak further from nominal than the stored one, whatever the write order.
            off = abs(event["peakValue"] - event["nominal"])
            update = "SET peakValue = :p"
            condition = "peakValue BETWEEN :lo AND :hi"
            values = {
                ":p": event["peakValue"],
                ":lo": event["nominal"] - off,
                ":hi": event["nominal"] + off,
            }
        else:
            update = "SET closedAt = :c, peakValue = :p"
            condition = "attribute_exists(alertKey) AND attribute_not_exists(closedAt)"
            values = {":c": event["closedAt"], ":p": event["peakValue"]}
        _table().update_item(
            Key={"flightId": fields["flightId"], "alertKey": fields["alertKey"]},
            UpdateExpression=update,
            ConditionExpression=condition,
            ExpressionAttributeValues=to_dynamo(values),
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False
    return True
