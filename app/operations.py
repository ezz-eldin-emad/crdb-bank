"""Banking operations built on the Section 3 transaction and idempotency APIs."""

from decimal import Decimal, InvalidOperation
from uuid import UUID

from app.db import run_tx
from app.idempotency import IdempotencyConflict, claim_or_get, new_key


class BankingError(Exception):
    """A request rejected by a banking business rule."""


def _amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise BankingError("amount must be a valid decimal number") from None
    if not amount.is_finite() or amount <= 0:
        raise BankingError("amount must be greater than zero")
    if amount.as_tuple().exponent < -4 or amount >= Decimal("1e15"):
        raise BankingError("amount supports at most 15 integer and 4 fractional digits")
    return amount


def _uuid(value):
    """Normalize an account id (str or UUID) to a UUID object."""
    return value if isinstance(value, UUID) else UUID(str(value))


def _required_text(value, label, maximum):
    value = str(value).strip()
    if not value or len(value) > maximum:
        raise BankingError(f"{label} must contain 1 to {maximum} characters")
    return value


def create_customer(full_name, national_id, email=None, phone=None):
    full_name = _required_text(full_name, "full name", 150)
    national_id = _required_text(national_id, "national ID", 20)
    if email is not None:
        email = _required_text(email, "email", 150)
    if phone is not None:
        phone = _required_text(phone, "phone", 20)

    def operation(conn):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO customers (full_name, national_id, email, phone) "
                "VALUES (%s, %s, %s, %s) RETURNING customer_id, created_at",
                (full_name, national_id, email, phone),
            )
            return cur.fetchone()

    return run_tx(operation)


def open_account(customer_id, account_number, currency="EGP", initial_deposit=0):
    account_number = _required_text(account_number, "account number", 20)
    currency = _required_text(currency, "currency", 3).upper()
    if len(currency) != 3:
        raise BankingError("currency must be a three-letter code")
    try:
        initial_deposit = Decimal(str(initial_deposit))
    except (InvalidOperation, ValueError):
        raise BankingError("initial deposit must be a valid decimal number") from None
    if not initial_deposit.is_finite() or initial_deposit < 0 or initial_deposit.as_tuple().exponent < -4:
        raise BankingError("initial deposit must be non-negative with at most 4 decimals")
    if initial_deposit >= Decimal("1e15"):
        raise BankingError("initial deposit exceeds the supported balance")

    def operation(conn):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO accounts (account_number, customer_id, currency, balance) "
                "VALUES (%s, %s, %s, %s) RETURNING account_id, account_number, customer_id, currency, balance, status, created_at",
                (account_number, customer_id, currency, initial_deposit),
            )
            account = cur.fetchone()
            if initial_deposit > 0:
                txn_id, _ = claim_or_get(
                    conn, new_key(), "DEPOSIT", None, account["account_id"], initial_deposit
                )
                cur.execute(
                    "UPDATE transactions SET currency = %s WHERE txn_id = %s",
                    (currency, txn_id),
                )
                cur.execute(
                    "INSERT INTO ledger_entries (account_id, txn_id, direction, amount, balance_after) "
                    "VALUES (%s, %s, 'CREDIT', %s, %s)",
                    (account["account_id"], txn_id, initial_deposit, initial_deposit),
                )
                account["opening_transaction_id"] = txn_id
            return account

    return run_tx(operation)


def _apply_financial(txn_type, from_account, to_account, amount, key=None):
    amount = _amount(amount)
    key = key or new_key()
    if len(key) > 64 or not key:
        raise BankingError("idempotency key must contain 1 to 64 characters")

    def operation(conn):
        txn_id, is_new = claim_or_get(
            conn, key, txn_type, from_account, to_account, amount
        )
        if not is_new:
            return {"transaction_id": txn_id, "idempotency_key": key,
                    "replayed": True, "amount": amount}

        with conn.cursor() as cur:
            if txn_type == "DEPOSIT":
                cur.execute(
                    "UPDATE accounts SET balance = balance + %s "
                    "WHERE account_id = %s AND status = 'ACTIVE' "
                    "RETURNING balance, currency",
                    (amount, to_account),
                )
                destination = cur.fetchone()
                if destination is None:
                    raise BankingError("destination account does not exist or is not active")
                cur.execute(
                    "UPDATE transactions SET currency = %s WHERE txn_id = %s",
                    (destination["currency"], txn_id),
                )
                cur.execute(
                    "INSERT INTO ledger_entries (account_id, txn_id, direction, amount, balance_after) "
                    "VALUES (%s, %s, 'CREDIT', %s, %s)",
                    (to_account, txn_id, amount, destination["balance"]),
                )
                balance = destination["balance"]
            elif txn_type == "WITHDRAWAL":
                cur.execute(
                    "UPDATE accounts SET balance = balance - %s "
                    "WHERE account_id = %s AND status = 'ACTIVE' AND balance >= %s "
                    "RETURNING balance, currency",
                    (amount, from_account, amount),
                )
                source = cur.fetchone()
                if source is None:
                    raise BankingError("source account is missing, inactive, or has insufficient funds")
                cur.execute(
                    "UPDATE transactions SET currency = %s WHERE txn_id = %s",
                    (source["currency"], txn_id),
                )
                cur.execute(
                    "INSERT INTO ledger_entries (account_id, txn_id, direction, amount, balance_after) "
                    "VALUES (%s, %s, 'DEBIT', %s, %s)",
                    (from_account, txn_id, amount, source["balance"]),
                )
                balance = source["balance"]
            else:
                # Updating in UUID order gives concurrent opposing transfers a
                # consistent lock order; the guarded debit enforces no overdraft.
                cur.execute(
                    "SELECT account_id, currency, status FROM accounts "
                    "WHERE account_id IN (%s, %s) ORDER BY account_id FOR UPDATE",
                    (from_account, to_account),
                )
                # Rows come back with UUID objects; normalize the lookups so
                # they match regardless of the caller's id type.
                from_id, to_id = _uuid(from_account), _uuid(to_account)
                accounts = {row["account_id"]: row for row in cur.fetchall()}
                source_row, destination_row = accounts.get(from_id), accounts.get(to_id)
                if source_row is None or destination_row is None:
                    raise BankingError("source or destination account does not exist")
                if source_row["status"] != "ACTIVE" or destination_row["status"] != "ACTIVE":
                    raise BankingError("both accounts must be active")
                if source_row["currency"] != destination_row["currency"]:
                    raise BankingError("transfers require matching account currencies")
                cur.execute(
                    "UPDATE accounts SET balance = balance - %s "
                    "WHERE account_id = %s AND balance >= %s RETURNING balance",
                    (amount, from_account, amount),
                )
                debit = cur.fetchone()
                if debit is None:
                    raise BankingError("insufficient funds")
                cur.execute(
                    "UPDATE accounts SET balance = balance + %s "
                    "WHERE account_id = %s RETURNING balance",
                    (amount, to_account),
                )
                credit = cur.fetchone()
                cur.execute(
                    "UPDATE transactions SET currency = %s WHERE txn_id = %s",
                    (source_row["currency"], txn_id),
                )
                cur.execute(
                    "INSERT INTO ledger_entries (account_id, txn_id, direction, amount, balance_after) "
                    "VALUES (%s, %s, 'DEBIT', %s, %s), (%s, %s, 'CREDIT', %s, %s)",
                    (from_account, txn_id, amount, debit["balance"],
                     to_account, txn_id, amount, credit["balance"]),
                )
                balance = credit["balance"]

        return {"transaction_id": txn_id, "idempotency_key": key,
                "replayed": False, "amount": amount, "balance": balance}

    return run_tx(operation)


def deposit(account_id, amount, key=None):
    return _apply_financial("DEPOSIT", None, account_id, amount, key)


def withdraw(account_id, amount, key=None):
    return _apply_financial("WITHDRAWAL", account_id, None, amount, key)


def transfer(from_account, to_account, amount, key=None):
    if str(from_account) == str(to_account):
        raise BankingError("source and destination accounts must differ")
    return _apply_financial("TRANSFER", from_account, to_account, amount, key)


def get_balance(account_id):
    def operation(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT account_id, account_number, currency, balance, status "
                "FROM accounts WHERE account_id = %s", (account_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise BankingError("account not found")
            return row
    return run_tx(operation)


def transaction_history(account_id, limit=20):
    if not 1 <= int(limit) <= 100:
        raise BankingError("history limit must be between 1 and 100")

    def operation(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM accounts WHERE account_id = %s", (account_id,)
            )
            if cur.fetchone() is None:
                raise BankingError("account not found")
            cur.execute(
                "SELECT le.txn_id AS transaction_id, le.direction, le.amount, "
                "le.balance_after, le.created_at, t.txn_type, t.status, "
                "t.from_account_id, t.to_account_id, t.currency "
                "FROM ledger_entries le JOIN transactions t ON t.txn_id = le.txn_id "
                "WHERE le.account_id = %s ORDER BY le.created_at DESC LIMIT %s",
                (account_id, int(limit)),
            )
            return cur.fetchall()
    return run_tx(operation)
