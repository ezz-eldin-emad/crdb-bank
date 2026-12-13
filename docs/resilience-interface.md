# Resilience Interface (Section 3 → Section 4)

The contract Section 4 builds on. Everything about retry, idempotency and
failover lives here; Section 4 operations only call these two functions.

## Connection (`app/db.py`)

- DSN comes from `CRDB_DSN`, else defaults to all three nodes:
  `postgresql://root@localhost:26257,localhost:26258,localhost:26259/bank?sslmode=disable`
- `connect()` opens a fresh connection (`dict_row`, no autocommit,
  `connect_timeout=5`). libpq tries the hosts in order, so a dead first
  host fails over to the next live one.

## `run_tx(fn, max_attempts=10)`

Runs `fn(conn)` inside one transaction and returns its result.

- Retries the **whole** transaction on `SerializationFailure` (40001),
  `DeadlockDetected` (40P01) and `OperationalError` (lost connection),
  each attempt on a fresh connection.
- Backoff: 50ms doubling to a 2s cap, plus small jitter; gives up after
  10 attempts and re-raises the last error.
- Any other error propagates immediately (permanent/business errors are
  never retried or swallowed).
- One `[retry]` line per retry goes to stderr; module-level `retry_stats`
  (`attempts` / `retries` / `successes`) counts what happened.

Typical Section 4 usage for a transfer:

```python
key = supplied_key or new_key()          # generated ONCE, before run_tx

def op(conn):
    txn_id, is_new = claim_or_get(conn, key, "TRANSFER", a, b, amount)
    if not is_new:
        return {"transfer_id": txn_id, "idempotent_replay": True}
    # ... move the money in this same transaction ...
    return {"transfer_id": txn_id, "idempotent_replay": False}

result = run_tx(op)
```

Because `key` is captured before `run_tx`, every retry of the transaction
claims with the same key: a retry after a commit-already-happened failure
comes back as a replay instead of moving money twice.

## `claim_or_get(conn, key, txn_type, from_account, to_account, amount)`

Must be called inside the caller's transaction (i.e. inside `run_tx`).

- Inserts the `transactions` row with `ON CONFLICT (idempotency_key)
  DO NOTHING` and returns `(txn_id, True)` for a new operation.
- On replay (same key, same payload) returns `(original_txn_id, False)`;
  the caller must return the stored result **without** moving money.
- Same key with different type/accounts/amount raises
  `IdempotencyConflict` (Section 4 maps it to its own error code).
- `new_key()` (in `app/idempotency.py`) generates a key; the caller decides
  whether to accept one from outside or generate it once per operation, and
  the CLI should echo the key back so a client retry can reuse it.
- Applies to every money-moving type (`DEPOSIT`, `WITHDRAWAL`, `TRANSFER`),
  matching the schema's `NOT NULL UNIQUE` key.
