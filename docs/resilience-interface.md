# Resilience interface (Section 3 → Section 4)

Section 4 uses two functions from `app/`:

- `run_tx(fn)` (`db.py`) — runs `fn(conn)` in one transaction. On
  serialization failure (40001), deadlock, or lost connection it retries
  the whole transaction on a fresh connection (failing over to the next
  host), up to 10 attempts with 50ms→2s backoff. Other errors propagate.
- `claim_or_get(conn, key, txn_type, from_account, to_account, amount)`
  (`idempotency.py`) — call first inside `run_tx`. Returns `(txn_id, True)`
  for a new operation; `(original_txn_id, False)` on a replay, where the
  caller must **not** move money again. Same key with different data raises
  `IdempotencyConflict`.

Connection: `CRDB_DSN` env var, else all three nodes on database `bank`.
The caller generates the key once per operation (`new_key()`, or its own
value passed in) and reuses it across internal retries — e.g. a CLI flag
that is echoed back for client retries.

```python
key = supplied_key or new_key()

def op(conn):
    txn_id, is_new = claim_or_get(conn, key, "TRANSFER", a, b, amount)
    if not is_new:
        return {"transfer_id": txn_id, "idempotent_replay": True}
    # move money here, in the same transaction
    return {"transfer_id": txn_id, "idempotent_replay": False}

run_tx(op)
```

`retry_stats` in `app.db` counts attempts/retries/successes for tests.
