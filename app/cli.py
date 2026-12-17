"""Command-line interface for the CRDB banking demo."""

import argparse
import json
import sys
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import psycopg

from app import operations


def _json_value(value):
    if isinstance(value, (UUID, datetime, date)):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"cannot encode {type(value).__name__}")


def _parser():
    parser = argparse.ArgumentParser(
        prog="crdb-bank", description="CockroachDB banking operations demo"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    customer = commands.add_parser("customer", help="register a customer")
    customer.add_argument("full_name")
    customer.add_argument("national_id")
    customer.add_argument("--email")
    customer.add_argument("--phone")

    account = commands.add_parser("open-account", help="open an account")
    account.add_argument("customer_id", help="customer UUID")
    account.add_argument("account_number")
    account.add_argument("--currency", default="EGP")
    account.add_argument("--initial-deposit", default="0")

    for command, help_text in (("deposit", "deposit funds"), ("withdraw", "withdraw funds")):
        operation = commands.add_parser(command, help=help_text)
        operation.add_argument("account_id", help="account UUID")
        operation.add_argument("amount")
        operation.add_argument("--key", help="idempotency key; reuse it to safely retry")

    transfer = commands.add_parser("transfer", help="transfer funds between accounts")
    transfer.add_argument("from_account", help="source account UUID")
    transfer.add_argument("to_account", help="destination account UUID")
    transfer.add_argument("amount")
    transfer.add_argument("--key", help="idempotency key; reuse it to safely retry")

    balance = commands.add_parser("balance", help="show an account balance")
    balance.add_argument("account_id", help="account UUID")

    history = commands.add_parser("history", help="show account transaction history")
    history.add_argument("account_id", help="account UUID")
    history.add_argument("--limit", type=int, default=20)
    return parser


def _dispatch(args):
    if args.command == "customer":
        return operations.create_customer(args.full_name, args.national_id, args.email, args.phone)
    if args.command == "open-account":
        return operations.open_account(
            args.customer_id, args.account_number, args.currency, args.initial_deposit
        )
    if args.command == "deposit":
        return operations.deposit(args.account_id, args.amount, args.key)
    if args.command == "withdraw":
        return operations.withdraw(args.account_id, args.amount, args.key)
    if args.command == "transfer":
        return operations.transfer(args.from_account, args.to_account, args.amount, args.key)
    if args.command == "balance":
        return operations.get_balance(args.account_id)
    if args.command == "history":
        return operations.transaction_history(args.account_id, args.limit)
    raise AssertionError(f"unhandled command: {args.command}")


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        result = _dispatch(args)
    except (operations.BankingError, operations.IdempotencyConflict, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except psycopg.Error as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, default=_json_value, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
