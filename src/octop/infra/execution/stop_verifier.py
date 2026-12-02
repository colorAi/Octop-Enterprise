"""Unprivileged worker boot identity and lease/inspect stop verification."""

from __future__ import annotations

import hashlib
import socket
import uuid
from datetime import UTC, datetime
from typing import Any

from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo


def process_worker_identity(
    node: str,
    incarnation: str,
    *,
    hostname: str = "",
) -> tuple[str, str]:
    """Build unique worker identity without mounting ``/var/run/docker.sock``.

    Combines operator-supplied ``(OCTOP_NODE_ID, OCTOP_NODE_INCARNATION)`` with a
    fresh per-process boot UUID so two Python launches or container restarts never
    share an execution fence.
    """
    clean_node = (node or "").strip()
    clean_inc = (incarnation or "").strip()
    if not clean_node or not clean_inc or ":" in clean_inc:
        raise ExecutionConflict("worker_container_identity_invalid")
    boot_uuid = uuid.uuid4().hex
    host = (hostname or socket.gethostname() or "worker").strip() or "worker"
    return f"process:{host}:{boot_uuid[:16]}", f"{clean_inc}:boot:{boot_uuid}"


def worker_identity(docker: Any, reference: str, node: str, incarnation: str) -> tuple[str, str]:
    """Optional host-inspected Docker worker identity (legacy compatibility helper)."""
    inspected = docker.api.inspect_container(reference)
    labels = inspected.get("Config", {}).get("Labels", {}) or {}
    if (
        not node
        or not incarnation
        or labels.get("org.octop.node") != node
        or labels.get("org.octop.incarnation") != incarnation
        or inspected.get("State", {}).get("Running") is not True
        or inspected.get("RestartCount", 0) != 0
        or inspected.get("HostConfig", {}).get("RestartPolicy", {}).get("Name")
        not in {"", "no", None}
    ):
        raise ExecutionConflict("worker_container_identity_invalid")
    started = inspected.get("State", {}).get("StartedAt", "")
    if not started or str(started).startswith("0001-"):
        raise ExecutionConflict("worker_container_identity_invalid")
    return str(inspected["Id"]), ":".join(
        (incarnation, hashlib.sha256(started.encode()).hexdigest()[:16], uuid.uuid4().hex)
    )


def _validate_inspect_payload(
    process: dict[str, Any],
    inspected: dict[str, Any],
    *,
    node: str,
    incarnation: str,
) -> dict[str, Any]:
    labels = inspected.get("Config", {}).get("Labels", {}) or {}
    state = inspected.get("State", {}) or {}
    stored_cid = str(process.get("container_id") or "")
    parts = incarnation.split(":")
    started_hash_ok = True
    if len(parts) >= 3 and parts[1] != "boot":
        expected_hash = hashlib.sha256(str(state.get("StartedAt", "")).encode()).hexdigest()[:16]
        started_hash_ok = parts[1] == expected_hash
    cid_ok = not stored_cid.startswith("process:") and inspected.get("Id") == stored_cid
    if (
        not cid_ok
        or labels.get("org.octop.node") != node
        or labels.get("org.octop.incarnation") != parts[0]
        or not started_hash_ok
        or state.get("Running") is not False
        or state.get("Restarting") is not False
        or not state.get("FinishedAt")
        or str(state["FinishedAt"]).startswith("0001-")
    ):
        raise ExecutionConflict("executor_stop_unconfirmed")
    return {
        "source": "docker.inspect",
        "container_id": stored_cid,
        "inspected_container_id": str(inspected.get("Id") or ""),
        "running": False,
        "finished_at": str(state["FinishedAt"]),
        "exit_code": state.get("ExitCode"),
    }


def confirm_worker_stopped(
    repo: ExecutionRepo,
    node: str,
    incarnation: str,
    *,
    reason: str = "operator_confirmed",
    inspect_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Confirm a worker incarnation has stopped without requiring ``docker.sock``.

    Supports two verification modes:
    1. Lease-fenced confirmation (default): requires that the worker's PostgreSQL
       lease has expired (either via graceful ``close()`` relinquishment or TTL expiry)
       and no legacy Docker sandbox reservations remain.
    2. Host ``docker inspect`` JSON payload (``inspect_payload``): validates container
       exit state and ``org.octop.*`` labels captured on the host.
    """
    process = repo.node(node)
    if not process or process["incarnation"] != incarnation or not process.get("container_id"):
        raise ExecutionConflict("executor_stop_unconfirmed")
    if process["state"] == "stopped":
        return {"node_id": node, "incarnation": incarnation, "already_stopped": True}

    sandboxes = repo.sandboxes(node, incarnation)
    workspaces = repo.workspaces(node, incarnation)
    if sandboxes or workspaces:
        raise ExecutionConflict("workspace_stop_unconfirmed")

    if not repo.lease_expired(node, incarnation):
        raise ExecutionConflict("executor_lease_still_active")

    if inspect_payload is not None:
        evidence = _validate_inspect_payload(
            process,
            inspect_payload,
            node=node,
            incarnation=incarnation,
        )
        evidence["sandboxes"] = []
        evidence["workspaces"] = []
    else:
        evidence = {
            "source": "lease_expired.operator_confirmed",
            "container_id": str(process["container_id"]),
            "running": False,
            "finished_at": datetime.now(UTC).isoformat(),
            "reason": reason.strip() or "operator_confirmed",
            "sandboxes": [],
            "workspaces": [],
        }

    repo.record_stop(node, incarnation, evidence)
    return {"node_id": node, "incarnation": incarnation, "already_stopped": False}


def confirm_container_stopped(
    repo: ExecutionRepo, docker: Any, node: str, incarnation: str
) -> None:
    """Host-side Docker client stop verifier (retained for legacy b5 sandbox cleanup)."""
    process = repo.node(node)
    if not process or process["incarnation"] != incarnation or not process["container_id"]:
        raise ExecutionConflict("executor_stop_unconfirmed")
    inspected = docker.api.inspect_container(process["container_id"])
    base_evidence = _validate_inspect_payload(
        process,
        inspected,
        node=node,
        incarnation=incarnation,
    )
    workspace_evidence = []
    sandboxes = repo.sandboxes(node, incarnation)
    for reservation in sandboxes:
        for name in (reservation["container_name"], reservation["container_name"] + "_init"):
            try:
                child = docker.api.inspect_container(name)
            except Exception as exc:
                if exc.__class__.__name__ == "NotFound":
                    continue
                raise
            child_labels = child.get("Config", {}).get("Labels", {}) or {}
            child_state = child.get("State", {})
            if (
                child_labels.get("org.octop.node") != node
                or child_labels.get("org.octop.incarnation") != incarnation
                or child_labels.get("octop.agent.id") != reservation["agent_id"]
                or child_state.get("Running") is not False
                or child_state.get("Restarting") is not False
                or child_state.get("Paused") is True
            ):
                raise ExecutionConflict("workspace_stop_unconfirmed")
    workspaces = {item["container_id"]: item for item in repo.workspaces(node, incarnation)}
    for child in docker.api.containers(
        all=True,
        filters={
            "label": [
                "org.octop.node=" + node,
                "org.octop.incarnation=" + incarnation,
                "octop.agent.id",
            ]
        },
    ):
        workspaces.setdefault(
            child["Id"],
            {"container_id": child["Id"], "agent_id": child["Labels"]["octop.agent.id"]},
        )
    for workspace in workspaces.values():
        sandbox = docker.api.inspect_container(workspace["container_id"])
        sandbox_state = sandbox.get("State", {})
        if (
            sandbox.get("Id") != workspace["container_id"]
            or sandbox.get("Config", {}).get("Labels", {}).get("octop.agent.id")
            != workspace["agent_id"]
            or sandbox_state.get("Running") is not False
            or sandbox_state.get("Restarting") is not False
            or sandbox_state.get("Paused") is True
            or (
                sandbox_state.get("Status") != "created"
                and (
                    not sandbox_state.get("FinishedAt")
                    or str(sandbox_state["FinishedAt"]).startswith("0001-")
                )
            )
        ):
            raise ExecutionConflict("workspace_stop_unconfirmed")
        workspace_evidence.append(
            {
                "container_id": sandbox["Id"],
                "finished_at": sandbox_state.get("FinishedAt"),
                "status": sandbox_state.get("Status"),
            }
        )
    repo.record_stop(
        node,
        incarnation,
        {
            **base_evidence,
            "workspaces": workspace_evidence,
            "sandboxes": [item["container_name"] for item in sandboxes],
        },
    )
