# Checkpoint lifecycle and legacy SQLite reclamation

Agent checkpoints are crash-recovery state, not chat history. Native and
LangGraph runtime savers retain three committed checkpoints per owned
generation namespace (the head and two predecessors). The head and its pending
writes survive a restart; retention advances in the same transaction that
commits a successor. The generic saver still supports historical enumeration
when no runtime retention limit is configured.

The Controller maintenance worker runs outside the request loop. It trims
legacy running and paused generations, removes terminal generations after a
five-minute grace period, and expires unmatched namespaces according to their
original TTL. Pending writes are removed by the foreign-key cascade. Running
and human-paused generations do not lose their recovery head merely because
its original TTL passed. The worker uses short transactions and pauses when
the WAL is pinned by a reader.

## Upgrading an existing large database

Back up the state directory to independent storage before upgrading. Deploy
the corrected Controller and let its background maintenance reclaim obsolete
checkpoint rows. On an existing database with auto-vacuum disabled this makes
the pages reusable, but does not immediately return those pages to the
filesystem.

To physically reclaim legacy space:

1. Stop all Controllers and any other processes accessing the SQLite database.
   Keep the state directory, credentials, attachment files and all other state
   intact. Check that no sidecar WAL is pinned.
2. In a corrected source checkout (or a Python environment with the corrected
   package installed), complete logical reclamation offline if needed:

   ```sh
   PYTHONPATH=src python -c 'from pathlib import Path; import sys; from local_shell_mcp.sqlite_store import SQLiteDatabase; from local_shell_mcp.webui.checkpoints import maintain_checkpoints; print(maintain_checkpoints(SQLiteDatabase(Path(sys.argv[1]))))' /path/to/state
   ```

3. Create a new compact database in the same filesystem with enough free
   space for the **live** database contents, rather than running an in-place
   full vacuum against the original large file:

   ```sh
   python scripts/compact-state-db.py /path/to/state/lsm.sqlite3 /path/to/state/lsm.compact.sqlite3 --offline
   ```

   The script checks the source WAL, creates a private destination without
   overwriting any existing file, verifies the copy with SQLite quick_check,
   and enables incremental auto-vacuum. It never replaces the original.
4. Verify the compact copy and keep the original in independent backup
   storage. With all processes still stopped, ensure the original WAL has
   been checkpointed and no stale WAL/SHM files remain before replacing the
   database. Preserve the service account's ownership and permissions. Start
   the Controller and verify chat history, configuration, workers, and
   resumable generations before removing the old database.

New databases and verified compact copies use incremental auto-vacuum.
Normal maintenance reclaims bounded batches of unused pages. No automatic
full vacuum or file replacement is performed during live service.
