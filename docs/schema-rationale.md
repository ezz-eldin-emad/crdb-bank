# Schema Rationale

## 1\. Operation → Stored Data Mapping

|#|Operation|Type|Data that must be persisted|Tables / columns|
|-|-|-|-|-|
|1|Account creation|Write|Customer details; account number, owner, currency, initial balance (0), status|`customers`, `accounts`|
|2|Deposit|Write|Transaction record (type, amount, destination account); CREDIT ledger entry; updated balance|`transactions`, `ledger\_entries`, `accounts.balance`|
|3|Withdrawal|Write|Transaction record (type, amount, source account); DEBIT ledger entry; updated balance (never negative)|`transactions`, `ledger\_entries`, `accounts.balance`|
|4|Transfer|Write|One transaction record with source and destination; DEBIT entry on source; CREDIT entry on destination; two updated balances|`transactions`, `ledger\_entries`, `accounts.balance`|
|5|Balance inquiry|Read|Nothing new; reads the current balance|`accounts.balance`|
|6|Transaction history|Read|Nothing new; reads the account's entries by date with the balance after each|`ledger\_entries` (joined to `transactions`)|

### Why each table exists

|Table|Stores|Used by operations|
|-|-|-|
|`customers`|The customer's details|1|
|`accounts`|The account, its current balance and status|1, 2, 3, 4, 5|
|`transactions`|The financial event (what happened)|2, 3, 4|
|`ledger\_entries`|The effect of an event on one account|2, 3, 4, 6|

### Supporting columns

* `transactions.idempotency\_key` (UNIQUE): if the application retries a request (for example after a network failure), the duplicate insert is rejected, so the operation is not applied twice. Operations: 2, 3, 4.
* `ledger\_entries.balance\_after`: lets history show the balance after each entry without recomputation. Operation: 6.

## 2\. Distributed-Design Rationale

|Decision|Reason|
|-|-|
|UUID primary keys (`gen\_random\_uuid()`)|Sequential keys create a write hotspot on one range/node. Random UUIDs spread writes across the cluster and need no coordination to generate|
|`ledger\_entries` PK is `(account\_id, entry\_id)`|One account's entries are stored together, so history is a single range scan instead of a scatter-gather across nodes|
|Index `(account\_id, created\_at DESC)` with `STORING`|`entry\_id` is random, so time ordering needs an index; `STORING` serves history from the index alone|
|`balance` stored on `accounts`|Balance inquiry is a single primary-key read. The ledger is the source of truth; balance is kept in step in the same transaction|
|`CHECK (balance >= 0)`|The no-overdraft rule is enforced by the database, even under concurrent requests|
|`NUMERIC(19,4)` for money|Exact decimal arithmetic; no floating-point rounding errors|
|Transfer is one ACID transaction|Transaction insert, two ledger entries, and two balance updates commit or fail together, even if the accounts live on different nodes|
|`SERIALIZABLE` isolation (CockroachDB default)|Concurrent operations behave as if run one at a time; no lost updates|
|Retry on SQLSTATE `40001`|CockroachDB may abort a contended transaction; Section 4 must retry|
|Update accounts in a fixed order in transfers (smaller `account\_id` first)|Avoids conflicts between opposite concurrent transfers (A→B and B→A)|
|`idempotency\_key UNIQUE`|Safe retries after timeouts or node failover|
|`transactions` and `ledger\_entries` are append-only|No UPDATE/DELETE; history is an audit trail|



