# Notification cutover (phase 1)

Phase 1 stores the inbox and its recipient rows in the same PostgreSQL transaction as the outbox completion stamp. Redis Pub/Sub is only a real-time hint; reconnect and visible-page polling read the inbox. The legacy Redis Stream worker drains outstanding messages and reclaims pending deliveries.

## Before the first rollout from the old stream relay

1. Take the normal database backup. Pause API mutations and any other notification writers. Keep the old worker available only to drain its existing queues. Do not start both relay implementations together.
2. Against that same database and Redis, run `python -m app.modules.notification.cutover --writers-paused` from the candidate image. This check is read-only (it can run before migration `71c0a1100009`). Continue only on exit 0 (`outbox=0`, `pending=0`, `unread=0`). Check again after stopping the old worker, before enabling the new one. The flag is an operator confirmation, not its own write fence.
3. If pending events remain, do not flush the stream, discard rows, or silently force cutover. A pre-upgrade worker could commit an inbox row before ACK, or publish before stamping its outbox row, and recorded no shared event ID to distinguish those outcomes. Reconcile those rows against the inbox and replay only events confirmed missing before proceeding. While retained messages can be retried, the reader cannot promise exactly-once delivery for ambiguous pre-upgrade messages.
4. Apply the additive migrations, run the new backend and verify persistence, real-time arrival and reconnect catch-up. Roll out the new frontend after that; it sends the new revision fields. Only then resume writes.

New outbox payloads carry a common `delivery_id`. Both paths in the new image use that ID as the inbox primary key. When the same event is retried, PostgreSQL inserts it once. Older Redis entries without an ID use a deterministic ID derived from the stream entry, which deduplicates subsequent attempts by the new worker.

## Image rollback

Keep the database schema at the new head; do **not** downgrade or restore over newer inbox data. The old app still reads the original DB enum, and legacy stream readers see the familiar `event_type`. The richer action discriminator is additive. The old app will show new action rows with a generic label. Pause writes and check both queues before switching workers in either direction; the old stream worker does not know how to deduplicate by `delivery_id`. Keep review/submission mutations paused until both components again enforce the phase 1 checks, and roll back the frontend before running an older backend that does not accept the new request fields.
