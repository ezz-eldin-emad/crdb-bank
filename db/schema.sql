-- Banking schema for CockroachDB v23.1
-- Apply with: see docs/schema-procedure.md
-- Safe to re-run: every statement uses IF NOT EXISTS.

CREATE TABLE IF NOT EXISTS customers (
    customer_id  UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    full_name    VARCHAR(150) NOT NULL,
    national_id  VARCHAR(20)  NOT NULL UNIQUE,
    email        VARCHAR(150) UNIQUE,
    phone        VARCHAR(20),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id     UUID          PRIMARY KEY DEFAULT gen_random_uuid(),
    account_number VARCHAR(20)   NOT NULL UNIQUE,
    customer_id    UUID          NOT NULL REFERENCES customers (customer_id),
    currency       CHAR(3)       NOT NULL DEFAULT 'EGP',
    balance        NUMERIC(19,4) NOT NULL DEFAULT 0,
    status         VARCHAR(10)   NOT NULL DEFAULT 'ACTIVE',
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT chk_balance_non_negative CHECK (balance >= 0),
    CONSTRAINT chk_account_status CHECK (status IN ('ACTIVE', 'FROZEN', 'CLOSED')),
    INDEX idx_accounts_customer (customer_id)
);

CREATE TABLE IF NOT EXISTS transactions (
    txn_id          UUID          PRIMARY KEY DEFAULT gen_random_uuid(),
    txn_type        VARCHAR(10)   NOT NULL,
    from_account_id UUID          REFERENCES accounts (account_id),
    to_account_id   UUID          REFERENCES accounts (account_id),
    amount          NUMERIC(19,4) NOT NULL,
    currency        CHAR(3)       NOT NULL DEFAULT 'EGP',
    status          VARCHAR(10)   NOT NULL DEFAULT 'COMMITTED',
    idempotency_key VARCHAR(64)   NOT NULL UNIQUE,
    description     VARCHAR(255),
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT chk_txn_type CHECK (txn_type IN ('DEPOSIT', 'WITHDRAWAL', 'TRANSFER')),
    CONSTRAINT chk_txn_status CHECK (status IN ('PENDING', 'COMMITTED', 'FAILED')),
    CONSTRAINT chk_amount_positive CHECK (amount > 0),
    CONSTRAINT chk_txn_accounts CHECK (
        (txn_type = 'DEPOSIT'    AND to_account_id IS NOT NULL AND from_account_id IS NULL) OR
        (txn_type = 'WITHDRAWAL' AND from_account_id IS NOT NULL AND to_account_id IS NULL) OR
        (txn_type = 'TRANSFER'   AND from_account_id IS NOT NULL AND to_account_id IS NOT NULL
                                 AND from_account_id <> to_account_id)
    ),
    INDEX idx_txn_from (from_account_id),
    INDEX idx_txn_to (to_account_id)
);

-- One row per account affected by a transaction.
-- PK starts with account_id so an account's history is stored contiguously.
CREATE TABLE IF NOT EXISTS ledger_entries (
    account_id    UUID          NOT NULL REFERENCES accounts (account_id),
    entry_id      UUID          NOT NULL DEFAULT gen_random_uuid(),
    txn_id        UUID          NOT NULL REFERENCES transactions (txn_id),
    direction     VARCHAR(6)    NOT NULL,
    amount        NUMERIC(19,4) NOT NULL,
    balance_after NUMERIC(19,4) NOT NULL,
    created_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, entry_id),
    CONSTRAINT chk_direction CHECK (direction IN ('DEBIT', 'CREDIT')),
    CONSTRAINT chk_entry_amount CHECK (amount > 0),
    INDEX idx_ledger_history (account_id, created_at DESC)
        STORING (direction, amount, balance_after, txn_id),
    INDEX idx_ledger_txn (txn_id)
);
