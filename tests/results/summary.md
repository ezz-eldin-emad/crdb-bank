# Section 5 — Load & Node-Failure Test Results

All results below are from actual runs against the 3-node CockroachDB v23.1.30
cluster (`infra/compose.yaml`, schema from `db/schema.sql`, database `bank`).
Both tests drive the application only through the Section 4 CLI
(`python -m app.cli ...`).

Raw evidence is kept next to this file:

- `tests/results/load/` — `operations.txt`, `operations.jsonl`, `summary.json`,
  `node-status-before.txt`, `node-status-after.txt`, `show-ranges.txt`,
  `node-metrics.txt`
- `tests/results/failure/` — `operations.txt`, `operations.jsonl`,
  `summary.json`, `timeline.txt`, `node-status-during.txt`,
  `node-status-after.txt`, `show-ranges-during.txt`

## How the tests were run

Cluster started with the Section 1 procedure (`infra/README.md`), schema
applied with the Section 2 procedure (`docs/schema-procedure.md`), and
`psycopg` installed in a local `.venv` from `requirements.txt`. From the
repository root:

```sh
.venv/bin/python tests/load_test.py
.venv/bin/python tests/failure_test.py
```

---

## 1. Concurrent load test

Run at 2026-12-20 23:55:07 UTC. Setup: 1 customer and 4 EGP accounts with
initial balance 1000 each (total 4000). Workload: 80 operations on 4 worker
threads (20 per worker), mixing transfers, deposits and withdrawals, each with
its own idempotency key.

### Outcomes

| Operation | Requested | Succeeded | Failed |
|---|---:|---:|---:|
| transfer | 27 | 27 | 0 |
| deposit | 27 | 27 | 0 |
| withdrawal | 26 | 26 | 0 |
| **Total** | **80** | **80** | **0** |

- Latency per CLI call: min 0.30 s, average 0.43 s, max 2.21 s.
- Retry messages in CLI stderr (`[retry] ...`): 3.
- Operation-by-operation outcomes: `tests/results/load/operations.txt`.

### Correctness checks after the load run

| Check | Result | Detail |
|---|---|---|
| All operations accounted for | PASS | 80 requested = 80 succeeded + 0 failed |
| Successful ops have their transaction row; failed ops left none | PASS | missing=0, failed_but_committed=0, txid_mismatch=0 |
| Ledger entries match transaction type (2 transfer / 1 deposit or withdrawal) | PASS | 80 / 80 transactions correct |
| Account balance = ledger net and non-negative | PASS | 1071, 999, 939, 1031 for the 4 accounts (all equal to ledger net) |
| Total balance = initial + deposits − withdrawals | PASS | actual 4040 = 4000 + 340 − 300 |

### Node utilisation evidence

Per-node counters from each node's DB Console (`/_status/vars`) before and
after the load run:

| Node | raft_commandsapplied before | after | delta |
|---|---:|---:|---:|
| cockroach1 (node_id 1) | 7966 | 8736 | +770 |
| cockroach2 (node_id 3) | 6202 | 6972 | +770 |
| cockroach3 (node_id 2) | 6048 | 6818 | +770 |

`cockroach node status --all` before and after the load run (identical):

| Node | is_live | ranges | replicas_leaders | replicas_leaseholders | ranges_unavailable |
|---|---|---:|---:|---:|---:|
| cockroach1 (id 1) | true | 67 | 28 | 28 | 0 |
| cockroach3 (id 2) | true | 67 | 19 | 19 | 0 |
| cockroach2 (id 3) | true | 67 | 20 | 20 | 0 |

`SHOW RANGES FROM DATABASE bank` after the load run showed every bank range
on all three nodes and leased on more than one node:

| Table | range_id | lease_holder | replicas |
|---|---:|---:|---|
| accounts | 65 | 1 | {1,2,3} |
| customers | 64 | 1 | {1,2,3} |
| ledger_entries | 67 | 1 | {1,2,3} |
| transactions | 66 | 3 | {1,2,3} |

Note from `node status`: node_id 1 = cockroach1, node_id 2 = cockroach3,
node_id 3 = cockroach2. Every node applied the same +770 Raft commands for the
load, holds a replica of every table range, and serves leaders/leaseholders
(28 / 19 / 20).

---

## 2. Node-failure test

Run at 2026-12-20 23:56:17 UTC. Setup: 1 customer and 4 EGP accounts with
initial balance 1000 each (total 4000). Workload: continuous operations on 4
worker threads while `cockroach2` was stopped with the Section 1 procedure
(`docker compose stop cockroach2`) and restarted with `docker compose start
cockroach2`.

### Timeline (UTC)

| Time | Event |
|---|---|
| 23:56:19.289 | Load started (4 workers) |
| 23:56:27.290 | `docker compose stop cockroach2` issued |
| 23:56:31.291 | cockroach2 stopped |
| 23:56:37.665 | Captured node status and SHOW RANGES while node is stopped |
| 23:56:43.666 | `docker compose start cockroach2` issued |
| 23:56:44.094 | start command returned; waiting for node to become live |
| 23:56:46.895 | All three nodes live and available again |
| 23:56:51.118 | Load stopped |

### Outcomes and measured interruption

| Operation | Requested | Succeeded | Failed |
|---|---:|---:|---:|
| transfer | 115 | 115 | 0 |
| deposit | 115 | 115 | 0 |
| withdrawal | 115 | 115 | 0 |
| **Total** | **345** | **345** | **0** |

| Interruption measure | Value |
|---|---|
| Operations overlapping the stop-and-recovery window | 217 (217 succeeded, 0 failed) |
| Failed operations | 0 |
| Max latency during the stop-and-recovery window | 1.85 s |
| Overall max latency | 1.85 s (op 198, transfer) |
| Retry messages in CLI stderr | 4 (all `SerializationFailure`, attempt 1) |
| Recovery, stop command issued → all 3 nodes live | 19.6 s (includes the 12 s the node was deliberately kept down) |

The application continued serving operations while `cockroach2` was stopped:
no operation failed; the only visible interruption was slower completion for
contended operations (max 1.85 s vs 0.30–0.43 s normally) and 4 internal
retries. The count above covers operations overlapping from the stop command
until all three nodes were live again, so it includes the stop and recovery
periods as well as the interval when `cockroach2` was fully stopped.
Operation timeline: `tests/results/failure/operations.txt`.

### Node state while cockroach2 was stopped

`cockroach node status --all` at 23:56:37 (during the stop):

| Node | is_live | ranges | replicas_leaders | replicas_leaseholders |
|---|---|---:|---:|---:|
| cockroach1 (id 1) | true | 67 | 36 | 37 |
| cockroach3 (id 2) | true | 67 | 30 | 30 |
| cockroach2 (id 3) | **false** | 67 | 3 | 3 |

`SHOW RANGES FROM DATABASE bank` during the stop: all ranges still have
replicas `{1,2,3}`; `transactions` moved its lease holder from node 3 to node 2,
and `accounts`, `customers`, `ledger_entries` were leased on node 1.

After `docker compose start cockroach2`, at 23:56:46 all three nodes reported
`is_available = true` and `is_live = true` (`node-status-after.txt`).

### Correctness checks after the failure run

| Check | Result | Detail |
|---|---|---|
| All operations accounted for | PASS | 345 attempted = 345 succeeded + 0 failed |
| Successful ops have their transaction row; failed ops left none | PASS | missing=0, failed_but_committed=0, txid_mismatch=0 |
| Ledger entries match transaction type | PASS | 345 / 345 transactions correct |
| Account balance = ledger net and non-negative | PASS | 1144, 919, 1059, 801 for the 4 accounts (all equal to ledger net) |
| Total balance = initial + deposits − withdrawals | PASS | actual 3923 = 4000 + 1367 − 1444 |
