# CockroachDB cluster (Section 1)

## Cluster choice

This deployment uses **three CockroachDB v23.1 nodes**. The container image is
pinned to `cockroachdb/cockroach:v23.1.30`. All nodes share a private Compose
bridge network and each has its own named data volume. The volumes persist when
containers are stopped or removed with `docker compose down`.

The cluster is configured in insecure mode for local coursework development.
Do not expose these ports to an untrusted network or use this configuration for
production.

## Requirements

- Docker Engine with the Compose v2 plugin
- Host ports `26257`–`26259` and `8080`–`8082` available

Run all commands in this directory (`infra/`).

## Start

```sh
docker compose up -d
```

The first startup initializes the cluster. Allow a short time for all three
nodes to start, then initialize the new cluster once:

```sh
docker compose exec -T cockroach1 ./cockroach init --insecure --host=cockroach1:26257
```

Run this initialization command only for a new cluster. It is not needed after
the cluster has been initialized and its data volumes are preserved.

## Verify and capture evidence

Check container state and cluster membership:

```sh
docker compose ps
docker compose exec -T cockroach1 ./cockroach node status --insecure --host=cockroach1:26257
```

The node status command should list three nodes. Save its output, along with
the Compose version and timestamp, as the running-cluster evidence for the
project report. For example:

```sh
{
  date -Is
  docker compose version
  docker compose ps
  docker compose exec -T cockroach1 ./cockroach node status --insecure --host=cockroach1:26257
} 2>&1 | tee cluster-evidence.txt
```

The initial run evidence is saved in [`cluster-evidence.txt`](cluster-evidence.txt).
Regenerate it after deploying the Compose cluster; the project report can also
include a screenshot of node status and the DB Console.

The captured evidence was produced from this Compose definition using the
host's rootless Podman runtime and Docker Compose v2 provider. On a Podman
machine, the documented `docker compose` commands can be run as `podman compose`
when the Compose provider is installed.

## Application connection addresses

From a process running on the Docker host, connect using any node address:

| Node | SQL address | DB Console |
| --- | --- | --- |
| `cockroach1` | `localhost:26257` | <http://localhost:8080> |
| `cockroach2` | `localhost:26258` | <http://localhost:8081> |
| `cockroach3` | `localhost:26259` | <http://localhost:8082> |

Use PostgreSQL wire protocol, database `defaultdb`, user `root`, and disable
TLS for this local insecure cluster. For example:

```text
postgresql://root@localhost:26257/defaultdb?sslmode=disable
postgresql://root@localhost:26258/defaultdb?sslmode=disable
postgresql://root@localhost:26259/defaultdb?sslmode=disable
```

All three published SQL addresses are usable as application connection or
failover targets. A service added to this Compose project can instead connect
to `cockroach1:26257`, `cockroach2:26257`, and `cockroach3:26257` on the
`crdb` network.

## Stop and restart one node

Stop a single node while leaving the other two running:

```sh
docker compose stop cockroach2
```

The two remaining nodes retain a majority of the three-node cluster. Check
that they still accept a SQL connection and inspect membership:

```sh
docker compose exec -T cockroach1 ./cockroach sql --insecure --host=cockroach1:26257 -e 'SELECT 1'
docker compose exec -T cockroach1 ./cockroach node status --insecure --host=cockroach1:26257
```

Restart the stopped node:

```sh
docker compose start cockroach2
```

Wait for it to rejoin, then run the node status command again. Confirm that
three nodes are present and the restarted node is live and healthy before
continuing. Its data persists in `cockroach2-data` across stop/start and
`docker compose down` / `up`.

## Shut down

Stop and remove the containers while preserving the database volumes:

```sh
docker compose down
```

To permanently delete all cluster data as well, run:

```sh
docker compose down -v
```

The second command is destructive and removes all three node data volumes.
