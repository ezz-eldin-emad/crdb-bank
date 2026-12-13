"""Idempotent transaction claims (Section 3).

Every money-moving operation first claims its row in ``transactions`` with
its idempotency key, inside the same transaction that moves the money. If
the key already exists (a repeated submission), the original transaction id
comes back with ``is_new == False`` and the caller must not move money again.
"""

import uuid
from decimal import Decimal


class IdempotencyConflict(Exception):
    """The same idempotency key was reused with a different payload."""


def new_key():
    """Generate a fresh idempotency key."""
    return uuid.uuid4().hex


def _same(a, b):
    if a is None or b is None:
        return a is None and b is None
    return str(a) == str(b)


def claim_or_get(conn, key, txn_type, from_account, to_account, amount):
    """Claim a transaction by idempotency key inside the caller's transaction.

    Returns ``(txn_id, is_new)``. On a replay (same key, same payload) the
    original transaction id is returned with ``is_new == False``. Raises
    :class:`IdempotencyConflict` if the key exists with different data.
    """
    amount = Decimal(str(amount))
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO transactions
                (txn_type, from_account_id, to_account_id, amount, idempotency_key)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING txn_id
            """,
            (txn_type, from_account, to_account, amount, key),
        )
        row = cur.fetchone()
        if row is not None:
            return row["txn_id"], True

        cur.execute(
            """
            SELECT txn_id, txn_type, from_account_id, to_account_id, amount
            FROM transactions
            WHERE idempotency_key = %s
            """,
            (key,),
        )
        existing = cur.fetchone()

    if existing is None:
        raise RuntimeError(f"idempotency key {key!r} claimed but not found")
    if (
        existing["txn_type"] != txn_type
        or not _same(existing["from_account_id"], from_account)
        or not _same(existing["to_account_id"], to_account)
        or Decimal(existing["amount"]) != amount
    ):
        raise IdempotencyConflict(
            f"idempotency key {key!r} was already used with different data"
        )
    return existing["txn_id"], False
