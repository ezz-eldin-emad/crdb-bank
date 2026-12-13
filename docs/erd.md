# ERD

Entity-relationship diagram for [`db/schema.sql`](../db/schema.sql). The entities come from the operation mapping in [`schema-rationale.md`](schema-rationale.md).

```mermaid
erDiagram
    CUSTOMERS ||--o{ ACCOUNTS : owns
    ACCOUNTS ||--o{ LEDGER_ENTRIES : has
    TRANSACTIONS ||--|{ LEDGER_ENTRIES : produces
    ACCOUNTS |o--o{ TRANSACTIONS : "from_account"
    ACCOUNTS |o--o{ TRANSACTIONS : "to_account"

    CUSTOMERS {
        uuid customer_id PK
        varchar full_name
        varchar national_id UK
        varchar email UK
        varchar phone
        timestamptz created_at
    }

    ACCOUNTS {
        uuid account_id PK
        varchar account_number UK
        uuid customer_id FK
        char currency
        numeric balance
        varchar status
        timestamptz created_at
    }

    TRANSACTIONS {
        uuid txn_id PK
        varchar txn_type
        uuid from_account_id FK
        uuid to_account_id FK
        numeric amount
        char currency
        varchar status
        varchar idempotency_key UK
        varchar description
        timestamptz created_at
    }

    LEDGER_ENTRIES {
        uuid account_id PK, FK
        uuid entry_id PK
        uuid txn_id FK
        varchar direction
        numeric amount
        numeric balance_after
        timestamptz created_at
    }
```

## Relationships

| Relationship | Meaning |
|---|---|
| `CUSTOMERS` 1 — 0..N `ACCOUNTS` | A customer owns zero or more accounts |
| `ACCOUNTS` 1 — 0..N `LEDGER_ENTRIES` | An account has many ledger entries |
| `TRANSACTIONS` 1 — 1..N `LEDGER_ENTRIES` | A transaction produces one entry (deposit, withdrawal) or two (transfer) |
| `ACCOUNTS` 0..1 — 0..N `TRANSACTIONS` (`from_account_id`) | Source account; empty for deposits |
| `ACCOUNTS` 0..1 — 0..N `TRANSACTIONS` (`to_account_id`) | Destination account; empty for withdrawals |
