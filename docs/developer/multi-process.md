# Enterprise process architecture

The [role deployment](../../docker/enterprise/ROLES.md) runs an edge proxy, Web processes, a fixed topology of runtime Workers, one Go communication service and PostgreSQL. Resource profiles select the Worker count and limits; they do not establish a tested user capacity.

Web processes authenticate requests and serve lightweight metadata. Colleague messages, groups and notifications under `/api/im/` go directly from the authenticated Web process to Go. The assigned Worker handles device requests, model proxy calls and schedule admission. Employee chat and scheduled expert tasks execute on the designated desktop. Built-in group experts use the group executor on the server.

Worker identity consists of its node, operator boot nonce, and per-process boot UUID. Recreating a Worker requires verified evidence (`octop execution confirm-stop` with the exact incarnation after PostgreSQL lease release/expiry) that the previous generation stopped; neither Web nor Worker mounts `/var/run/docker.sock` or creates personal workspace containers. Shared tasks, events, commands and usage reservations are durable; external model and tool results can remain unknown and must be reconciled without automatic replay.

[Group experts](../user/group-experts.md) require this distributed execution mode, application PostgreSQL schema 37+, communication schema 21 and protocol 2 on every configured Worker. The primary Worker renews an expiring capability proof in Go. An unavailable or incompatible node disables new group expert admission.

The compatibility enterprise monolith supports ordinary messaging but does not assemble the group expert Worker executor. It must not run concurrently with distributed Workers against the same execution domain.

For initialization, resource profiles, backups, verified stops and recovery commands, use the [operator guide](../../docker/enterprise/ROLES.md). The persistence boundary is defined in the [execution contract](execution-contract.md).
