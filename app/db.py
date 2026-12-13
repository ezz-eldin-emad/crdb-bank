"""Database connection, failover and transaction retry (Section 3)."""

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
BASE_DELAY = 0.05  # seconds
MAX_DELAY = 2.0

# Errors worth retrying with a fresh connection and a fresh transaction:
# serialization conflicts, deadlocks, and lost connections (on the next
# attempt libpq fails over to the next live host in the DSN).
RETRYABLE_ERRORS = (
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
    psycopg.OperationalError,
)

# Simple counters, read by tests/reporting (Section 5).
retry_stats = {"attempts": 0, "retries": 0, "successes": 0}


def connect():
    """Open a new connection to the cluster (first live host wins)."""
    return psycopg.connect(
        os.environ.get("CRDB_DSN", DEFAULT_DSN),
        row_factory=dict_row,
        autocommit=False,
        connect_timeout=5,
        application_name="crdb-bank",
    )


def run_tx(fn, max_attempts=MAX_ATTEMPTS):
    """Run ``fn(conn)`` inside one transaction and return its result.

    The whole transaction is retried on serialization conflicts, deadlocks
    and connection loss, with exponential backoff (50ms doubling to a 2s cap,
    plus a small jitter) up to ``max_attempts`` attempts. Each attempt uses
    a fresh connection, so a lost node fails over to the next host in the
    DSN. Any other error (permanent/business errors) propagates at once.
    """
    delay = BASE_DELAY
    for attempt in range(1, max_attempts + 1):
        retry_stats["attempts"] += 1
        conn = None
        try:
            conn = connect()
            with conn.transaction():
                result = fn(conn)
        except RETRYABLE_ERRORS as exc:
            if attempt == max_attempts:
                raise
            retry_stats["retries"] += 1
            wait = delay + random.uniform(0, delay * 0.25)
            print(
                f"[retry] attempt {attempt} failed ({type(exc).__name__});"
                f" retrying in {wait:.2f}s",
                file=sys.stderr,
            )
            time.sleep(wait)
            delay = min(delay * 2, MAX_DELAY)
        else:
            retry_stats["successes"] += 1
            return result
        finally:
            if conn is not None:
                conn.close()
