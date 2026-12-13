"""Connection, failover and retry (Section 3)."""

import os
import random
import sys
import time

import psycopg
from psycopg.rows import dict_row

DEFAULT_DSN = (
    "postgresql://root@localhost:26257,localhost:26258,"
    "localhost:26259/bank?sslmode=disable"
)
MAX_ATTEMPTS = 10

# Errors that are worth retrying with a fresh connection.
RETRYABLE = (
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
    psycopg.OperationalError,
)

retry_stats = {"attempts": 0, "retries": 0, "successes": 0}


def connect():
    return psycopg.connect(
        os.environ.get("CRDB_DSN", DEFAULT_DSN),
        row_factory=dict_row,
        autocommit=False,
        connect_timeout=5,
        application_name="crdb-bank",
    )


def run_tx(fn):
    """Run fn(conn) in one transaction, retrying the whole thing on
    serialization conflicts, deadlocks and lost connections (fresh
    connection each attempt, so it fails over to the next host).
    Backoff: 50ms doubling to 2s (+ jitter), up to 10 attempts."""
    delay = 0.05
    for attempt in range(1, MAX_ATTEMPTS + 1):
        retry_stats["attempts"] += 1
        conn = None
        try:
            conn = connect()
            with conn.transaction():
                result = fn(conn)
        except RETRYABLE as exc:
            if attempt == MAX_ATTEMPTS:
                raise
            retry_stats["retries"] += 1
            wait = delay + random.uniform(0, delay * 0.25)
            print(f"[retry] attempt {attempt} ({type(exc).__name__}), "
                  f"retrying in {wait:.2f}s", file=sys.stderr)
            time.sleep(wait)
            delay = min(delay * 2, 2.0)
        else:
            retry_stats["successes"] += 1
            return result
        finally:
            if conn is not None:
                conn.close()
