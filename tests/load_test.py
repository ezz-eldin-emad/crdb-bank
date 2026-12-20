"""Section 5 — Concurrent load test.

Drives the Section 4 CLI with concurrent operations, records every outcome,
captures node-utilisation evidence, and verifies data integrity afterwards.

Run from the repository root (cluster up and schema applied):

    .venv/bin/python tests/load_test.py
"""

import json
import os
import random
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.request import urlopen
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

REPO = Path(__file__).resolve().parent.parent
INFRA = REPO / "infra"
RESULTS = Path(__file__).resolve().parent / "results" / "load"
DSN = os.environ.get("CRDB_DSN", "postgresql://root@localhost:26257/bank?sslmode=disable")

WORKERS = 4
OPS_PER_WORKER = 20
TOTAL_OPS = WORKERS * OPS_PER_WORKER
ACCOUNTS = 4
INITIAL_DEPOSIT = Decimal("1000")

# DB Console host ports from infra/README.md -> compose service name.
CONSOLE_PORTS = {"cockroach1": 8080, "cockroach2": 8081, "cockroach3": 8082}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def run_cli(args, timeout=60):
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        cwd=REPO, capture_output=True, text=True, timeout=timeout,
    )
    return proc, time.perf_counter() - start


def must_cli(args):
    proc, _ = run_cli(args)
    if proc.returncode != 0:
        raise RuntimeError(f"CLI failed: {' '.join(args)}\n{proc.stderr}")
    return json.loads(proc.stdout)


def compose(*args, timeout=60):
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=INFRA, capture_output=True, text=True, timeout=timeout,
    )


def node_status_all():
    proc = compose(
        "exec", "-T", "cockroach1", "./cockroach", "node", "status", "--all",
        "--insecure", "--host=cockroach1:26257",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"node status failed: {proc.stderr}")
    return proc.stdout


def show_ranges():
    proc = compose(
        "exec", "-T", "cockroach1", "./cockroach", "sql", "--insecure",
        "--host=cockroach1:26257", "-d", "bank",
        "-e", "SHOW RANGES FROM DATABASE bank;",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SHOW RANGES failed: {proc.stderr}")
    return proc.stdout


def scrape_node_metrics():
    """Read a few per-node counters from each node's DB Console metrics."""
    out = {}
    for service, port in CONSOLE_PORTS.items():
        with urlopen(f"http://localhost:{port}/_status/vars", timeout=10) as resp:
            text = resp.read().decode()
        applied = re.search(r'^raft_commandsapplied\{[^}]*\}\s+([0-9.e+]+)', text, re.M)
        node_id = re.search(r'^raft_commandsapplied\{[^}]*node_id="(\d+)"', text, re.M)
        out[service] = {
            "node_id": node_id.group(1) if node_id else "?",
            "raft_commandsapplied": int(float(applied.group(1))) if applied else None,
        }
    return out


def metrics_text(before, after):
    lines = ["Per-node counters from DB Console /_status/vars (before load -> after load):", ""]
    for service in CONSOLE_PORTS:
        b, a = before[service], after[service]
        lines.append(
            f"{service} (node_id={b['node_id']}): "
            f"raft_commandsapplied {b['raft_commandsapplied']} -> "
            f"{a['raft_commandsapplied']} "
            f"(+{a['raft_commandsapplied'] - b['raft_commandsapplied']})"
        )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# workload
# --------------------------------------------------------------------------

def setup_accounts(tag):
    customer = must_cli(["customer", f"Load Test {tag}", f"L{tag}"])
    accounts = []
    for i in range(ACCOUNTS):
        account = must_cli([
            "open-account", customer["customer_id"], f"L{tag}{i}",
            "--currency", "EGP", "--initial-deposit", str(INITIAL_DEPOSIT),
        ])
        accounts.append(account["account_id"])
    return customer, accounts


def build_operations(accounts, tag):
    rng = random.Random(42)
    ops = []
    for i in range(TOTAL_OPS):
        kind = ("transfer", "deposit", "withdraw")[i % 3]
        amount = str(rng.randint(5, 20))
        if kind == "transfer":
            a, b = rng.sample(range(ACCOUNTS), 2)
            op = {"type": kind, "from": accounts[a], "to": accounts[b], "amount": amount}
        elif kind == "deposit":
            op = {"type": kind, "to": accounts[rng.randrange(ACCOUNTS)], "amount": amount}
        else:
            op = {"type": kind, "from": accounts[rng.randrange(ACCOUNTS)], "amount": amount}
        op["index"] = i
        op["key"] = f"load-{tag}-{i:03d}"
        ops.append(op)
    return ops


def op_args(op):
    if op["type"] == "transfer":
        return ["transfer", op["from"], op["to"], op["amount"], "--key", op["key"]]
    if op["type"] == "deposit":
        return ["deposit", op["to"], op["amount"], "--key", op["key"]]
    return ["withdraw", op["from"], op["amount"], "--key", op["key"]]


def execute(op):
    started = datetime.now(timezone.utc)
    start = time.perf_counter()
    try:
        proc, _ = run_cli(op_args(op), timeout=60)
        elapsed = time.perf_counter() - start
        if proc.returncode == 0:
            ok = True
            result = json.loads(proc.stdout)
            error = proc.stderr.strip()
        else:
            ok = False
            result = None
            error = (proc.stderr or proc.stdout).strip()
    except subprocess.TimeoutExpired:
        elapsed = time.perf_counter() - start
        ok, result, error = False, None, "timeout after 60s"
    return {
        **op,
        "ok": ok,
        "started": started.isoformat(timespec="milliseconds"),
        "elapsed_s": round(elapsed, 3),
        "result": result,
        "error": error,
    }


# --------------------------------------------------------------------------
# correctness checks
# --------------------------------------------------------------------------

def verify(records, accounts, initial_total):
    successes = [r for r in records if r["ok"]]
    failures = [r for r in records if not r["ok"]]
    checks = []

    checks.append({
        "check": "all operations accounted for",
        "pass": len(successes) + len(failures) == len(records) == TOTAL_OPS,
        "detail": f"{TOTAL_OPS} requested = {len(successes)} succeeded + {len(failures)} failed",
    })

    account_uuids = [UUID(a) for a in accounts]
    keys = [r["key"] for r in records]

    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT idempotency_key, txn_id, txn_type FROM transactions "
            "WHERE idempotency_key = ANY(%s)",
            (keys,),
        ).fetchall()
        by_key = {row["idempotency_key"]: row for row in rows}

        missing = [r["key"] for r in successes if r["key"] not in by_key]
        unexpected = [r["key"] for r in failures if r["key"] in by_key]
        id_mismatch = [
            r["key"] for r in successes
            if r["key"] in by_key
            and str(by_key[r["key"]]["txn_id"]) != str(r["result"]["transaction_id"])
        ]
        checks.append({
            "check": "every successful operation has its transaction row; failed operations left none",
            "pass": not missing and not unexpected and not id_mismatch,
            "detail": f"missing={len(missing)}, failed_but_committed={len(unexpected)}, "
                      f"txn_id_mismatch={len(id_mismatch)}",
        })

        txn_ids = [row["txn_id"] for row in rows]
        ledger_counts = {
            row["txn_id"]: row["n"] for row in conn.execute(
                "SELECT txn_id, count(*) AS n FROM ledger_entries "
                "WHERE txn_id = ANY(%s) GROUP BY txn_id",
                (txn_ids,),
            ).fetchall()
        }
        wrong_entries = []
        for rec in successes:
            row = by_key.get(rec["key"])
            if row is None:
                continue
            expected = 2 if rec["type"] == "transfer" else 1
            if ledger_counts.get(row["txn_id"], 0) != expected:
                wrong_entries.append(rec["key"])
        checks.append({
            "check": "ledger entries match transaction type (2 for transfer, 1 for deposit/withdrawal)",
            "pass": not wrong_entries,
            "detail": f"{len(successes) - len(wrong_entries)} / {len(successes)} transactions correct",
        })

        balances = {
            str(row["account_id"]): row["balance"] for row in conn.execute(
                "SELECT account_id, balance FROM accounts WHERE account_id = ANY(%s)",
                (account_uuids,),
            ).fetchall()
        }
        nets = {
            str(row["account_id"]): row["net"] for row in conn.execute(
                "SELECT account_id, "
                "COALESCE(SUM(CASE WHEN direction = 'CREDIT' THEN amount ELSE -amount END), 0) AS net "
                "FROM ledger_entries WHERE account_id = ANY(%s) GROUP BY account_id",
                (account_uuids,),
            ).fetchall()
        }
        mismatch = [a for a in accounts if balances.get(a) != nets.get(a, Decimal("0"))]
        negative = [a for a in accounts if balances.get(a, Decimal("0")) < 0]
        checks.append({
            "check": "each account balance equals its ledger net and is non-negative",
            "pass": not mismatch and not negative,
            "detail": ", ".join(
                f"{a[:8]}: balance={balances.get(a)}, ledger={nets.get(a, Decimal('0'))}"
                for a in accounts
            ),
        })

        deposits = sum((Decimal(r["amount"]) for r in successes if r["type"] == "deposit"), Decimal("0"))
        withdrawals = sum((Decimal(r["amount"]) for r in successes if r["type"] == "withdraw"), Decimal("0"))
        actual_total = sum(balances.values(), Decimal("0"))
        expected_total = initial_total + deposits - withdrawals
        checks.append({
            "check": "total balance = initial + successful deposits - successful withdrawals",
            "pass": actual_total == expected_total,
            "detail": f"actual={actual_total}, expected={expected_total} "
                      f"(initial={initial_total}, deposits={deposits}, withdrawals={withdrawals})",
        })

    return checks


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    tag = str(int(time.time()))
    started = datetime.now(timezone.utc)

    print(f"Setting up customer and {ACCOUNTS} accounts (initial {INITIAL_DEPOSIT} each)...")
    customer, accounts = setup_accounts(tag)
    initial_total = INITIAL_DEPOSIT * ACCOUNTS

    status_before = node_status_all()
    metrics_before = scrape_node_metrics()
    (RESULTS / "node-status-before.txt").write_text(status_before)

    ops = build_operations(accounts, tag)
    print(f"Running {TOTAL_OPS} concurrent operations with {WORKERS} workers...")
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(execute, op) for op in ops]
        records = [f.result() for f in futures]

    status_after = node_status_all()
    metrics_after = scrape_node_metrics()
    ranges_text = show_ranges()
    (RESULTS / "node-status-after.txt").write_text(status_after)
    (RESULTS / "show-ranges.txt").write_text(ranges_text)
    (RESULTS / "node-metrics.txt").write_text(metrics_text(metrics_before, metrics_after))

    with open(RESULTS / "operations.jsonl", "w") as f:
        for rec in records:
            f.write(json.dumps(rec, default=str) + "\n")

    successes = [r for r in records if r["ok"]]
    failures = [r for r in records if not r["ok"]]
    elapsed = [r["elapsed_s"] for r in records]
    retries = sum(r["error"].count("[retry]") for r in records)

    by_type = {}
    for kind in ("transfer", "deposit", "withdraw"):
        of_kind = [r for r in records if r["type"] == kind]
        by_type[kind] = {
            "total": len(of_kind),
            "succeeded": sum(1 for r in of_kind if r["ok"]),
            "failed": sum(1 for r in of_kind if not r["ok"]),
        }

    log_lines = [f"Concurrent load run {started.isoformat(timespec='seconds')}", ""]
    for rec in records:
        if rec["type"] == "transfer":
            desc = f"{rec['from'][:8]}->{rec['to'][:8]} {rec['amount']}"
        elif rec["type"] == "deposit":
            desc = f"{rec['to'][:8]} +{rec['amount']}"
        else:
            desc = f"{rec['from'][:8]} -{rec['amount']}"
        if rec["ok"]:
            status = "OK"
            detail = f"txn={rec['result']['transaction_id']}"
        else:
            status = "FAILED"
            detail = rec["error"].splitlines()[-1] if rec["error"] else "unknown error"
        log_lines.append(
            f"op {rec['index']:03d} {rec['type']:<8} {desc:<28} {status:<6} "
            f"{rec['elapsed_s']:.2f}s {detail}"
        )
    log_lines += [
        "",
        f"Requested: {TOTAL_OPS}  Succeeded: {len(successes)}  Failed: {len(failures)}",
        f"Latency: min={min(elapsed):.2f}s avg={sum(elapsed)/len(elapsed):.2f}s max={max(elapsed):.2f}s",
        f"Retry messages seen in CLI stderr: {retries}",
    ]
    (RESULTS / "operations.txt").write_text("\n".join(log_lines) + "\n")

    checks = verify(records, accounts, initial_total)

    summary = {
        "run": "concurrent-load",
        "started_at": started.isoformat(timespec="seconds"),
        "workers": WORKERS,
        "operations": TOTAL_OPS,
        "accounts": accounts,
        "customer_id": customer["customer_id"],
        "initial_deposit_per_account": str(INITIAL_DEPOSIT),
        "outcomes": {
            "succeeded": len(successes),
            "failed": len(failures),
            "by_type": by_type,
        },
        "latency_seconds": {
            "min": min(elapsed),
            "avg": round(sum(elapsed) / len(elapsed), 3),
            "max": max(elapsed),
        },
        "retry_messages": retries,
        "utilization": {
            "raft_commandsapplied_before": {s: metrics_before[s]["raft_commandsapplied"] for s in CONSOLE_PORTS},
            "raft_commandsapplied_after": {s: metrics_after[s]["raft_commandsapplied"] for s in CONSOLE_PORTS},
            "raft_commandsapplied_delta": {
                s: metrics_after[s]["raft_commandsapplied"] - metrics_before[s]["raft_commandsapplied"]
                for s in CONSOLE_PORTS
            },
        },
        "checks": checks,
    }
    (RESULTS / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")

    summary_lines = [
        f"Concurrent load test — {summary['started_at']}",
        f"Workload: {TOTAL_OPS} operations, {WORKERS} workers, {ACCOUNTS} accounts"
        f" (initial {INITIAL_DEPOSIT} each)",
        f"Outcomes: {len(successes)} succeeded, {len(failures)} failed",
    ]
    for kind, counts in by_type.items():
        summary_lines.append(f"  {kind:<8} {counts['succeeded']}/{counts['total']} succeeded")
    summary_lines += [
        f"Latency: min={min(elapsed):.2f}s avg={sum(elapsed)/len(elapsed):.2f}s max={max(elapsed):.2f}s",
        f"Retry messages in CLI stderr: {retries}",
        "",
        "Correctness checks:",
    ]
    for chk in checks:
        summary_lines.append(f"  [{'PASS' if chk['pass'] else 'FAIL'}] {chk['check']} — {chk['detail']}")
    summary_lines += ["", metrics_text(metrics_before, metrics_after).rstrip()]
    summary_text = "\n".join(summary_lines) + "\n"
    (RESULTS / "summary.txt").write_text(summary_text)
    print()
    print(summary_text)

    return 0 if all(chk["pass"] for chk in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
