# Schema Application Procedure

Applies [`db/schema.sql`](../db/schema.sql) to the CockroachDB cluster defined in [`infra/`](../infra/README.md).

## Prerequisites

- Docker Desktop running, with the Compose plugin.
- The cluster started and initialized as described in `infra/README.md`:

  ```
  cd infra
  docker compose up -d
  docker compose exec -T cockroach1 ./cockroach init --insecure --host=cockroach1:26257
  ```

- All three nodes report `is_available` and `is_live` as `true`:

  ```
  docker compose exec -T cockroach1 ./cockroach node status --insecure --host=cockroach1:26257
  ```

## Apply

Run from the `infra/` directory, in a Windows `cmd` shell. PowerShell does not support the `<` redirection used in step 2; use `cmd`, or pipe the file with `Get-Content`.

1. Create the database:

   ```
   docker compose exec -T cockroach1 ./cockroach sql --insecure --host=cockroach1:26257 -e "CREATE DATABASE IF NOT EXISTS bank;"
   ```

2. Apply the schema:

   ```
   docker compose exec -T cockroach1 ./cockroach sql --insecure --host=cockroach1:26257 -d bank < ..\db\schema.sql
   ```

   On Linux/macOS use `< ../db/schema.sql`.

## Verify

```
docker compose exec -T cockroach1 ./cockroach sql --insecure --host=cockroach1:26257 -d bank -e "SHOW TABLES;"
```

Expected: four tables, `accounts`, `customers`, `ledger_entries`, `transactions`.

## Re-running

`schema.sql` uses `IF NOT EXISTS` for every table, so applying it again to a database that already has the schema is safe and changes nothing.

## Starting from a fresh cluster

This deletes all cluster data.

```
docker compose down -v
docker compose up -d
docker compose exec -T cockroach1 ./cockroach init --insecure --host=cockroach1:26257
```

Then repeat **Apply** and **Verify**.

## Application connection string

```
postgresql://root@localhost:26257/bank?sslmode=disable
```

Ports `26258` and `26259` reach the other two nodes. The schema lives in the `bank` database, so applications must connect to `bank`, not `defaultdb`.
