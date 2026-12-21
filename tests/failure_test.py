"""Section 5 — Node-failure test.

Runs continuous load through the Section 4 CLI, stops `cockroach2` with the
Section 1 stop procedure while the load is running, restarts it, records the
interruption and verifies data integrity afterwards.

Run from the repository root (cluster up and schema applied):

    .venv/bin/python tests/failure_test.py
"""

import json
import os
import random
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

REPO = Path(__file__).resolve().parent.parent
INFRA = REPO / "infra"
RESULTS = Path(__file__).resolve().parent / "results" / "failure"
DSN = os.environ.get("CRDB_DSN", "postgresql://root@localhost:26257/bank?sslmode=disable")

WORKERS = 4
NODE_TO_STOP = "cockroach2"
WARMUP_SECONDS = 8          # load runs normally for this long first
DOWN_SECONDS = 12           # node stays stopped while load continues
POST_RECOVERY_SECONDS = 4   # load continues after the node is back
ACCOUNTS = 4
INITIAL_DEPOSIT = Decimal("1000")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def now():
    return datetime.now(timezone.utc)


def run_cli(args, timeout=120):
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


def compose(*args, timeout=120):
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


def all_nodes_live(status_text):
    lines = [line for line in status_text.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    header = lines[0].split("\t")
    try:
        avail = header.index("is_available")
        live = header.index("is_live")
    except ValueError:
        return False
    rows = [line.split("\t") for line in lines[1:]]
    return len(rows) == 3 and all(
        len(row) > max(avail, live) and row[avail] == "true" and row[live] == "true"
        for row in rows
    )


# --------------------------------------------------------------------------
# workload
# --------------------------------------------------------------------------

def setup_accounts(tag):
    customer = must_cli(["customer", f"Failure Test {tag}", f"F{tag}"])
    accounts = []
    for i in range(ACCOUNTS):
        account = must_cli([
            "open-account", customer["customer_id"], f"F{tag}{i}",
            "--currency", "EGP", "--initial-deposit", str(INITIAL_DEPOSIT),
        ])
        accounts.append(account["account_id"])
    return customer, accounts


def op_args(op):
    if op["type"] == "transfer":
        return ["transfer", op["from"], op["to"], op["amount"], "--key", op["key"]]
    if op["type"] == "deposit":
        return ["deposit", op["to"], op["amount"], "--key", op["key"]]
    return ["withdraw", op["from"], op["amount"], "--key", op["key"]]


def worker(wid, accounts, tag, stop_event, lock, state, out_file):
    rng = random.Random(100 + wid)
    while not stop_event.is_set():
        with lock:
            idx = state["next_index"]
            state["next_index"] += 1

        kind = ("transfer", "deposit", "withdraw")[idx % 3]
        amount = str(rng.randint(5, 20))
        if kind == "transfer":
            a, b = rng.sample(range(ACCOUNTS), 2)
            op = {"type": kind, "from": accounts[a], "to": accounts[b], "amount": amount}
        elif kind == "deposit":
            op = {"type": kind, "to": accounts[rng.randrange(ACCOUNTS)], "amount": amount}
        else:
            op = {"type": kind, "from": accounts[rng.randrange(ACCOUNTS)], "amount": amount}
        op["index"] = idx
        op["key"] = f"fail-{tag}-{idx:04d}"
        op["worker"] = wid

        started = now()
        start = time.perf_counter()
        try:
            proc, _ = run_cli(op_args(op), timeout=120)
            elapsed = time.perf_counter() - start
            stderr = proc.stderr.strip()
            if proc.returncode == 0:
                ok = True
                result = json.loads(proc.stdout)
                error = None
            else:
                ok = False
                result = None
                error = (proc.stderr or proc.stdout).strip()
        except subprocess.TimeoutExpired:
            elapsed = time.perf_counter() - start
            ok, result, stderr, error = False, None, "", "timeout after 120s"

        rec = {
            **op,
            "ok": ok,
            "started": started.isoformat(timespec="milliseconds"),
            "ended": now().isoformat(timespec="milliseconds"),
            "elapsed_s": round(elapsed, 3),
            "result": result,
            "error": error,
            "stderr": stderr,
        }
        with lock:
            state["records"].append(rec)
            out_file.write(json.dumps(rec, default=str) + "\n")
            out_file.flush()


# --------------------------------------------------------------------------
# correctness checks
# --------------------------------------------------------------------------

def verify(records, accounts, initial_total):
    successes = [r for r in records if r["ok"]]
    failures = [r for r in records if not r["ok"]]
    checks = []

    checks.append({
        "check": "all operations accounted for",
        "pass": len(successes) + len(failures) == len(records),
        "detail": f"{len(records)} attempted = {len(successes)} succeeded + {len(failures)} failed",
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
    started = now()

    print(f"Setting up customer and {ACCOUNTS} accounts (initial {INITIAL_DEPOSIT} each)...")
    customer, accounts = setup_accounts(tag)
    initial_total = INITIAL_DEPOSIT * ACCOUNTS

    events = []
    stop_event = threading.Event()
    lock = threading.Lock()
    state = {"records": [], "next_index": 0}
    out_file = open(RESULTS / "operations.jsonl", "w")

    def log_event(message):
        stamp = now()
        events.append({"time": stamp.isoformat(timespec="milliseconds"), "event": message})
        print(f"  [{stamp.strftime('%H:%M:%S')}] {message}")

    threads = [
        threading.Thread(
            target=worker,
            args=(i, accounts, tag, stop_event, lock, state, out_file),
            daemon=True,
        )
        for i in range(WORKERS)
    ]
    log_event(f"load started ({WORKERS} workers)")
    for thread in threads:
        thread.start()

    time.sleep(WARMUP_SECONDS)

    log_event(f"stopping {NODE_TO_STOP}: docker compose stop {NODE_TO_STOP}")
    stop_issued = now()
    proc = compose("stop", NODE_TO_STOP)
    if proc.returncode != 0:
        raise RuntimeError(f"docker compose stop failed: {proc.stderr}")
    stop_done = now()
    log_event(f"{NODE_TO_STOP} stopped")

    time.sleep(5)
    (RESULTS / "node-status-during.txt").write_text(node_status_all())
    (RESULTS / "show-ranges-during.txt").write_text(show_ranges())
    log_event("captured node status and SHOW RANGES while node is stopped")

    while (now() - stop_done).total_seconds() < DOWN_SECONDS:
        time.sleep(0.5)

    log_event(f"starting {NODE_TO_STOP}: docker compose start {NODE_TO_STOP}")
    proc = compose("start", NODE_TO_STOP)
    if proc.returncode != 0:
        raise RuntimeError(f"docker compose start failed: {proc.stderr}")
    start_issued = now()
    log_event(f"{NODE_TO_STOP} start command returned; waiting for it to become live")

    status_after = ""
    recovered_at = None
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status_after = node_status_all()
        if all_nodes_live(status_after):
            recovered_at = now()
            break
        time.sleep(1)
    if recovered_at is None:
        (RESULTS / "node-status-after.txt").write_text(status_after)
        raise RuntimeError("node did not rejoin within 120s")
    (RESULTS / "node-status-after.txt").write_text(status_after)
    log_event("all three nodes are live and available again")

    time.sleep(POST_RECOVERY_SECONDS)
    stop_event.set()
    for thread in threads:
        thread.join()
    out_file.close()
    ended = now()
    log_event("load stopped")

    records = sorted(state["records"], key=lambda r: r["index"])
    successes = [r for r in records if r["ok"]]
    failures = [r for r in records if not r["ok"]]
    retry_messages = sum(r["stderr"].count("[retry]") for r in records)

    by_type = {}
    for kind in ("transfer", "deposit", "withdraw"):
        of_kind = [r for r in records if r["type"] == kind]
        by_type[kind] = {
            "total": len(of_kind),
            "succeeded": sum(1 for r in of_kind if r["ok"]),
            "failed": sum(1 for r in of_kind if not r["ok"]),
        }

    # operations overlapping the stop-and-recovery window
    # [stop_issued, recovered_at]: this is intentionally wider than the
    # exact interval where the node was stopped, because it also covers
    # the stop command and the wait until every node is live again.
    down_ops = []
    for rec in records:
        rec_start = datetime.fromisoformat(rec["started"])
        rec_end = datetime.fromisoformat(rec["ended"])
        if rec_end >= stop_issued and rec_start <= recovered_at:
            down_ops.append(rec)
    down_ok = [r for r in down_ops if r["ok"]]
    down_failed = [r for r in down_ops if not r["ok"]]
    longest = max(records, key=lambda r: r["elapsed_s"]) if records else None
    down_elapsed = [r["elapsed_s"] for r in down_ops]
    recovery_seconds = round((recovered_at - stop_issued).total_seconds(), 2)

    log_lines = [f"Node-failure run started {started.isoformat(timespec='seconds')}", ""]
    for rec in records:
        stamp = rec["started"][11:23]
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
            detail = (rec["error"] or "unknown error").splitlines()[-1]
        log_lines.append(
            f"{stamp} op {rec['index']:04d} {rec['type']:<8} {desc:<28} {status:<6} "
            f"{rec['elapsed_s']:.2f}s {detail}"
        )
    log_lines += [
        "",
        f"Timeline: load {started.strftime('%H:%M:%S')} -> {ended.strftime('%H:%M:%S')} UTC",
        f"Requested: {len(records)}  Succeeded: {len(successes)}  Failed: {len(failures)}",
        f"Retry messages seen in CLI stderr: {retry_messages}",
    ]
    (RESULTS / "operations.txt").write_text("\n".join(log_lines) + "\n")

    timed_events = list(events)
    (RESULTS / "timeline.txt").write_text(
        "\n".join(f"{e['time']}  {e['event']}" for e in timed_events) + "\n"
    )

    checks = verify(records, accounts, initial_total)

    summary = {
        "run": "node-failure",
        "started_at": started.isoformat(timespec="seconds"),
        "ended_at": ended.isoformat(timespec="seconds"),
        "node_stopped": NODE_TO_STOP,
        "workers": WORKERS,
        "accounts": accounts,
        "customer_id": customer["customer_id"],
        "initial_deposit_per_account": str(INITIAL_DEPOSIT),
        "events": timed_events,
        "outcomes": {
            "total": len(records),
            "succeeded": len(successes),
            "failed": len(failures),
            "by_type": by_type,
        },
        "interruption": {
            "stop_and_recovery_window_start": stop_issued.isoformat(timespec="milliseconds"),
            "node_recovered_at": recovered_at.isoformat(timespec="milliseconds"),
            "stop_and_recovery_window_seconds": recovery_seconds,
            "operations_overlapping_stop_and_recovery_window": len(down_ops),
            "stop_and_recovery_window_succeeded": len(down_ok),
            "stop_and_recovery_window_failed": len(down_failed),
            "stop_and_recovery_window_max_latency_s": max(down_elapsed) if down_elapsed else None,
            "overall_max_latency_s": longest["elapsed_s"] if longest else None,
            "longest_operation": {
                "index": longest["index"], "type": longest["type"],
                "started": longest["started"], "elapsed_s": longest["elapsed_s"],
                "ok": longest["ok"],
            } if longest else None,
            "failed_operations": [
                {
                    "index": r["index"], "type": r["type"], "started": r["started"],
                    "elapsed_s": r["elapsed_s"],
                    "error": (r["error"] or "").splitlines()[-1] if r["error"] else "",
                }
                for r in failures
            ],
            "retry_messages": retry_messages,
        },
        "checks": checks,
    }
    (RESULTS / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")

    summary_lines = [
        f"Node-failure test — {summary['started_at']} (UTC), node stopped: {NODE_TO_STOP}",
        f"Workload: continuous, {WORKERS} workers, {ACCOUNTS} accounts (initial {INITIAL_DEPOSIT} each)",
        f"Outcomes: {len(records)} operations, {len(successes)} succeeded, {len(failures)} failed",
    ]
    for kind, counts in by_type.items():
        summary_lines.append(f"  {kind:<8} {counts['succeeded']}/{counts['total']} succeeded")
    summary_lines += [
        f"Retry messages in CLI stderr: {retry_messages}",
        "",
        "Timeline (UTC):",
    ]
    for e in timed_events:
        summary_lines.append(f"  {e['time']}  {e['event']}")
    summary_lines += [
        "",
        "Interruption during the stop-and-recovery window:",
        f"  operations overlapping stop-and-recovery window: {len(down_ops)} "
        f"({len(down_ok)} succeeded, {len(down_failed)} failed)",
        f"  max latency in stop-and-recovery window: {max(down_elapsed) if down_elapsed else 0:.2f}s",
        f"  overall max latency: {longest['elapsed_s']:.2f}s "
        f"(op {longest['index']} {longest['type']}, ok={longest['ok']})" if longest else "",
        f"  recovery (stop command -> all 3 nodes live): {recovery_seconds}s",
    ]
    if failures:
        summary_lines.append("  failed operations:")
        for r in failures[:20]:
            last = (r["error"] or "").splitlines()[-1] if r["error"] else ""
            summary_lines.append(f"    op {r['index']} {r['type']} at {r['started']} "
                                 f"({r['elapsed_s']}s): {last}")
    summary_lines += ["", "Correctness checks:"]
    for chk in checks:
        summary_lines.append(f"  [{'PASS' if chk['pass'] else 'FAIL'}] {chk['check']} — {chk['detail']}")
    summary_text = "\n".join(line for line in summary_lines if line is not None) + "\n"
    (RESULTS / "summary.txt").write_text(summary_text)
    print()
    print(summary_text)

    return 0 if all(chk["pass"] for chk in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
