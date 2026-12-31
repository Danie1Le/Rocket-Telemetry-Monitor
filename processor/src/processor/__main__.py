"""Entry point: poll the queue, store the messages' readings, buffer their batches and
delete them, then record the alerts of each engine's batches in second order and those of
engines that have gone silent."""

import json
import logging
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
from jsonschema import ValidationError

from processor import alerts, readings
from processor.contracts import load_sensors

log = logging.getLogger("processor")

# Liveness fails if the loop has not polled for this long; a long poll takes up to 20s.
STALE_AFTER_SECONDS = 60
# Between polls while SQS is unreachable.
RETRY_SECONDS = 5
last_poll = time.monotonic()
MAX_MESSAGES = 10  # SQS's limit for one receive
# Two receives further apart than this mean the loop was stuck or its host suspended. A long
# poll takes up to 20 s.
MAX_POLL_GAP_SECONDS = 30
# The clock at the first and the last of the receives this loop has taken in completely,
# one after the other. None after a failure: batches may be waiting for redelivery.
watched = None


def handle(sqs, queue_url: str, dlq_url: str, messages: list[dict]) -> int | None:
    """Take in one receive: store the messages' readings, buffer their batches, then
    delete them, each step for all of them together. A message that can never be stored
    is dead-lettered now, on its own.

    A message that fails a step skips the later ones and stays on the queue, so SQS
    redelivers it and the redrive policy moves it to the DLQ after 3 receives. If there
    is one, returns None; else the newest second of the valid messages, 0 without any.
    """
    now = int(time.time())
    valid, done = [], []
    for message in messages:
        try:
            try:
                body = json.loads(message["Body"])
                valid.append((message, body, readings.to_items(body, now)))
            except (json.JSONDecodeError, ValidationError) as e:
                log.warning("message %s dead-lettered: %s", message["MessageId"], e)
                sqs.send_message(QueueUrl=dlq_url, MessageBody=message["Body"])
                done.append(message)
        except Exception:
            log.exception("message %s left for redelivery", message["MessageId"])

    stored = []
    complete_flags = readings.store([items for _, _, items in valid])
    for (message, body, _), complete in zip(valid, complete_flags, strict=True):
        if complete:
            stored.append((message, body))
        else:
            log.error(
                "message %s left for redelivery: not all its readings are stored",
                message["MessageId"],
            )
    if stored:
        try:
            # Not `now`: storing can take seconds, and the reorder wait starts here.
            alerts.buffer([body for _, body in stored], int(time.time()))
            done += [message for message, _ in stored]
        except Exception:
            ids = [message["MessageId"] for message, _ in stored]
            log.exception("messages %s left for redelivery", ids)
    if done:
        _delete(sqs, queue_url, done)
    if len(done) < len(messages):
        return None
    return max((body["second"] for _, body, _ in valid), default=0)


def _delete(sqs, queue_url: str, messages: list[dict]) -> None:
    # Ids by position: two copies of one message can share a MessageId.
    entries = [
        {"Id": str(i), "ReceiptHandle": message["ReceiptHandle"]}
        for i, message in enumerate(messages)
    ]
    response = sqs.delete_message_batch(QueueUrl=queue_url, Entries=entries)
    for failure in response.get("Failed", []):  # in a 200 response
        log.error(
            "message %s not deleted, left for redelivery: %s",
            messages[int(failure["Id"])]["MessageId"],
            failure["Code"],
        )


def poll(sqs, queue_url: str, dlq_url: str, wait_seconds: int = 20) -> None:
    """One receive of up to 10 messages, handled together, then a drain of every
    engine with buffered batches before the next receive. A batch that keeps failing
    there is dead-lettered as its stored message. Then a check for silent engines."""
    global last_poll, watched
    before, watched = watched, None  # until all of this has gone well
    response = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=MAX_MESSAGES,
        WaitTimeSeconds=wait_seconds,
    )
    last_poll, now = time.monotonic(), int(time.time())
    messages, reached = response.get("Messages", []), now
    if messages:
        reached = None
        try:
            reached = handle(sqs, queue_url, dlq_url, messages)
        except Exception:  # the delete; every other step's failure is logged inside
            ids = [message["MessageId"] for message in messages]
            log.exception("messages %s left for redelivery", ids)

    def dead_letter(body):
        sqs.send_message(QueueUrl=dlq_url, MessageBody=json.dumps(body))

    try:  # each engine's failure is logged inside; this catches Valkey being down
        alerts.drain_all(int(time.time()), alerts.notify, dead_letter)
        if reached is None:
            return
        since, last = before or (now, now)
        if now - last > MAX_POLL_GAP_SECONDS:
            since = now
        # Batches held back by an outage or a dead processor also look like silence, so the
        # loop must first have gone well for as long. After a full receive, more may wait.
        silent = load_sensors()["rules"]["silence"]["silentSeconds"]
        if now - since >= silent and len(messages) < MAX_MESSAGES:
            alerts.check_silence(now, reached, alerts.notify)
        watched = since, now
    except Exception:
        log.exception("recording alerts failed")


def run(sqs, queue_url: str, dlq_url: str, stop: threading.Event) -> None:
    """Poll until `stop` is set, letting the current batch finish. A failed receive is
    retried after a wait; it leaves `last_poll` alone, so liveness fails if it goes on."""
    while not stop.is_set():
        try:
            poll(sqs, queue_url, dlq_url)
        except Exception:
            log.exception("receiving failed, next try in %s s", RETRY_SECONDS)
            stop.wait(RETRY_SECONDS)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/healthz":
            self.send_error(404)
            return
        alive = time.monotonic() - last_poll < STALE_AFTER_SECONDS
        self.send_response(200 if alive else 503)
        self.end_headers()

    def log_message(self, *args):  # probes would flood the log
        pass


def main() -> None:  # pragma: no cover - wiring, run by the Testcontainers tests
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    # A bad config must stop startup, not dead-letter every message.
    load_sensors()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    server = ThreadingHTTPServer(("", 8080), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sqs = boto3.client("sqs")
    queue_url, dlq_url = os.environ["QUEUE_URL"], os.environ["DLQ_URL"]
    run(sqs, queue_url, dlq_url, stop)


if __name__ == "__main__":
    main()
