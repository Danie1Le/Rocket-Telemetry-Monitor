# 3. Silent engines are found by the poll loop

Status: accepted

## Context

Rules run when a batch arrives. An engine that stops sending gives them nothing to run on, so its silence raised no alert. A sensor that goes missing raises a dropout only while the rest of its engine still sends.

From the processor's side, an engine whose batches are late looks like one that sends none. Batches are late when the queue is behind, after an outage, while another processor holds them, and for the 30 s visibility timeout after a processor dies with them.

## Decision

One more rule, `silence`, raises one critical alert per engine that sends no batch for `silentSeconds` (sensors.yaml, 40 s) in mid-flight. `sensorId` holds the engine's id, because no single sensor is at fault. 40 s is the wait the reorder buffer gives a missing second, for the same reason: a dead processor's batches come back within it.

- The rule's state is the second and phase of the engine's last batch. The alert depends only on that and the config: it opens at the first missing second, with the last batch's phase. The engine's next batch closes it, at that batch's second.
- It opens only if all 40 s lie before the flight's planned end (its start plus the phases' durations). A flight that ends, or whose last batches are lost, raises nothing.
- The rule runs on every batch with the others, in the same read and save. If the engine is back before anything noticed, that batch opens the alert and closes it at once.
- The poll loop asks for the engines that send nothing. A sorted set, `heard`, holds each engine by the clock time its last batch was recorded. One call per poll finds those past 40 s. Each is then checked under its drain lock, and its alert goes through the same steps as any other: save the state with the event, write, email, clear. A crash or a second processor therefore opens it once. The engine then leaves the set until its next batch.

The loop opens an alert only if all of this holds:

- Nothing of the engine is in the reorder buffer.
- 40 s have passed since its last batch was recorded, by the clock.
- The newest second that came through the queue is more than 40 s past the engine's last one. That is the newest valid message of this receive, or the clock if a long poll found the queue empty.
- The receive was not full. Ten messages mean that more are waiting.
- This loop has run for 40 s with no failed receive, no message left for redelivery and no pause over 30 s. So after an outage there is time to receive what waited.

## Consequences

- An alert opens 40 to 41 s after the first missing second begins while other engines send, and up to about 61 s when none does, because an empty long poll takes 20 s. It takes longer if the engine's last batch was itself late, or waited behind a gap.
- A batch costs no extra call. A poll costs one, and about ten more for each engine past the limit.
- After a silence, the reorder buffer holds the first new batch for up to 40 s, because it waits for the missing seconds. So the close appears that much later. `closedAt` is still the batch's second.
- When ingest or the whole vehicle stops, every engine in mid-flight raises its own alert and email.
- An engine that never sent a batch, a silence that reaches into the flight's last 40 s, and one that starts while Valkey's state is lost raise nothing. Neither does any engine while every receive is full or processors keep failing or restarting.
- The set keeps an engine until it is checked. It holds about one small entry per engine in flight.

An alert can still open for an engine that did send, in these cases. The next batch the rules get closes it.

- The engine was away for just under 40 s and its first batch back is a few seconds late. In 2,800 simulated flights with up to 3 processors, half of them with processors dying, this was the only case (42 alerts, each after exactly 39 s, all in the half where batches arrived up to 4 s late).
- Two processors in a row die with the same batch, and nothing the engine sent later has arrived. It comes back after 60 s.
- A processor dies with a batch that had already waited more than about 10 s in the queue, or another processor takes more than about 20 s to store it. Again, only if nothing later has arrived.
- Another processor could not store a batch and left it for redelivery. This loop does not know that, and the batch may take longer than 40 s to come back.
- After an outage, the backlog takes longer than 40 s, and the queue delivers other engines' batches 40 s of flight ahead of this one's.

## Alternatives considered

- One alert per sensor of the silent engine. Five alerts and emails for one problem.
- The clock alone. A queue 40 s behind would raise an alert for every engine.
- A heartbeat or a flight-end message from the vehicle. It says for certain when an engine has finished, but it changes the contract and is lost in the same way as a batch.
- A separate job on a timer. One more thing to deploy, and it cannot see whether the queue is behind.
- Reading the queue's depth before opening an alert. The count is approximate, and in-flight messages of other engines are always in it.
