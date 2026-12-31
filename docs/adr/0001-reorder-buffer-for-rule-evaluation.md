# 1. Reorder buffer for rule evaluation

Status: accepted

## Context

Rule state is keyed by reading time, and each rule skips readings at or before the last one it saw (`lastTs`), because a standard SQS queue reorders and duplicates messages. That keeps a redelivery from re-opening or closing an alert, but it also drops any batch that reaches the rules after a later second of the same engine.

The chaos run in [RESULTS.md](../../RESULTS.md) hit exactly that on `kind`. A processor pod was hard-killed after storing a batch's readings but before recording its alerts. SQS redelivered the message after the 30 s visibility timeout. Meanwhile other pods had processed later seconds of the same engine, so the rules skipped the late batch's readings, and an anomaly confined to that batch never raised an alert (20 alerts expected, 18 raised). A delayed batch can also look like missing seconds to the dropout rule.

## Decision

The rules run per flight and engine strictly in batch-second order, through a reorder buffer in Valkey.

- Readings are still stored at once, idempotently.
- The processor puts each message's batch into its engine's buffer (a hash of second to batch), then deletes the SQS message. From then on the batch lives only in Valkey, the same durability as the rule state that is already there: losing Valkey loses both.
- A drain runs the rules on buffered batches in order, from the engine's next expected second. A flight's first expected second is its start, which the `flightId` encodes. The drain stops at a missing second.
- A batch more than 7 s ahead of the processor's clock (`skew.futureSeconds` in sensors.yaml, which ingest allows, plus 5 s for the two clocks to differ) is dead-lettered before it is stored or buffered. Waiting for the seconds before it would otherwise end with the drain skipping past real time, and every real batch after that would be dropped as too old. A batch within the limit is in the past by the time the wait below is over. The limit cannot go above about 8 s: a future batch starts its wait early, and beyond that the wait could also end for another missing second before its redelivery arrives (`reorderWaitSeconds` minus the 30 s visibility timeout, less about 2 s to redeliver).
- A flight whose `flightId` is not a real date has no first second. The drain dead-letters its buffered batches and forgets the engine. Their readings stay stored.
- A missing second is given up once the earliest later batch has been buffered for `reorderWaitSeconds` (sensors.yaml, 40 s: the 30 s visibility timeout plus margin to receive and store the redelivery). The wait counts from when that batch entered the buffer, after its readings were stored. The rules then see it as absent, exactly like a batch that was never sent, and draining continues. A batch that arrives after that is stored but dropped from the rules.
- A drain of every buffered engine runs on every poll-loop iteration whose receive succeeds, after the received messages are buffered and before the next receive, so a tail behind a gap drains even when no new message arrives (a long poll takes at most 20 s). A failed receive is retried after 5 s and skips that iteration's drain, so no second is given up while SQS is unreachable. The first drain after the outage can still give up one whose message has not been received yet.
- One processor drains an engine at a time, under a Valkey lock with a 10 s TTL renewed between batches. The others only buffer. The engine's cursor is its next expected second and never moves back. A batch before the cursor is dropped, so a redelivery is never run twice.
- Buffers, cursors and rule states expire 6 h after their last write, so Valkey's memory levels off on a long run. When an engine has no cursor, the drain cannot tell whether a batch was never checked or its cursor has expired. So it logs that engine's batches older than 5 h 55 min and drops them from the rules; their readings stay stored. A younger batch was never checked, or its cursor would still be there (the reasoning is at `MAX_AGE_WITHOUT_CURSOR_SECONDS` in `alerts.py`). A phase start is written only when a phase starts, so it lives 24 h.
- The `lastTs` skip stays as a safety net. With the buffer it drops nothing in normal operation.

## Consequences

- Batches that arrive in order reach the rules in the same poll that received them.
- After a crash or a lost batch, detection for that engine waits up to `reorderWaitSeconds` (plus up to one 20 s long poll), and up to the 10 s lock TTL if the drainer itself died.
- A batch that never arrives costs that wait once, then is treated as absent.
- Storing a redelivery can take up to about 19 s when DynamoDB is slow or short of capacity. If receiving and storing it takes more than about 10 s, the wait can end first. Its readings are then stored, but the rules skip it.
- A batch whose recording still fails once it has been buffered for `reorderWaitSeconds` goes to the DLQ, and the drain treats it as absent and continues.
- An alert event that breaks the alert contract can never be written, so it is logged and dropped and its batch counts as recorded. Any other failed write or publish keeps the event pending and is retried.
- The future check trusts the processor's clock. If that clock runs more than 5 s behind ingest's, batches that ingest accepted can be dead-lettered.
- The one-drainer-per-engine guarantee holds only while recording one batch takes less than the 10 s lock TTL. A slower drainer can overlap the next one. The idempotent rules absorb that (a critical email may go out twice), and the cursor never moves back.
- Valkey now also holds up to `reorderWaitSeconds` of batches per engine while a second is missing.
- After an outage longer than 6 h the rule state is gone. The batches that waited on the queue longer than that are stored but raise no alerts. An alert that was open stays open, and an alert event that was not yet written is lost.
- A flight takes about 10.1 KB per engine in Valkey for 6 h. `used_memory` grew by 9.8 KB per flight over 20 flights without the silence rule's state, which adds about 0.3 KB. The total includes about 7.35 KB for the 28 keys themselves (26 rule states, the cursor and the phase start, as `MEMORY USAGE` counts them, which a test checks). The rest is mostly Valkey's tables of keys and expiry times. An engine flying nonstop starts a flight every 190 s, so it holds about 115 flights, or 1.2 MB. With the phase starts, which stay a day, about 80 such engines fit in the 96 MB limit. This is an estimate: only the size of a flight without silence is measured, on a real Valkey.
- A Valkey at its memory limit refuses writes and evicts nothing. New messages then stay on the queue, and reach the DLQ after 3 receives. The drain stops too, because its lock is a write, until enough keys expire (6 h after their last write; a buffer that expires takes its batches with it) or Valkey is restarted, which loses the rule state.

## Alternatives considered

- Only graceful kills in the chaos run. This hides a real failure mode instead of fixing it.
- Document the limit. This leaves an anomaly in a redelivered batch undetected.
- SQS FIFO queue. It is ordered per message group, but it was rejected because it hides the idempotency story and caps throughput.
