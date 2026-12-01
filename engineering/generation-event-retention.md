# Generation event retention

`generation_events` is an SSE replay log, not conversation history. Keep the
complete stream while a generation is running or awaiting user action, and
for one hour after a durable terminal outcome. There is no active event-count
limit: long turns must be allowed to finish.

The Controller checks retention once per minute and drains eligible old
runs in small batches, with one atomic transaction per run. A run must have a
committed final event; pending or leased external event deliveries protect
their tool-execution evidence until they settle. Legacy runs lacking a final
event are deliberately left alone rather than assuming their history is safe.

Retire redundant deltas, step boundaries and attachment snapshots, preserving
the original final event cursor and its completion envelope. Replace embedded
request/response bodies with message IDs; replay resolves these IDs from
the same conversation's authoritative messages. Memory artifacts are kept
because they have no separate file backing. Message history, model steps,
canonical attachment links, checkpoint state and audit records are unaffected.
A late reconnect obtains committed content and the final SSE event instead of
replaying every historical delta. Deleted messages are not resurrected.

SQLite can immediately reuse the freed pages. Physical reclamation is managed
by the database-wide incremental vacuum lifecycle (where enabled); do not run
a blocking full VACUUM on a live Controller. The one-hour window is a lifetime
bound, not a hard byte cap on active or recent generation logs.
