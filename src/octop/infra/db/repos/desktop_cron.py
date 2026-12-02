"""Durable timer occurrences bound to one employee's approved desktop project."""

from __future__ import annotations

import contextlib
import hashlib
import time
from datetime import datetime
from typing import Any
from uuid import uuid4

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos.company_runtime import RuntimeConflict

DESKTOP_RUN_WINDOW = 24 * 60 * 60


class DesktopCronRepo:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def bind(
        self,
        job: str,
        owner: int,
        agent: str,
        project: str,
        installation: str,
        prompt: str,
        trigger: str,
        model: str | None,
        fresh: bool,
        approval_id: str,
    ) -> str:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT j.* FROM cron_jobs j JOIN agents a ON a.agent_id=j.agent_id "
                "JOIN company_projects p ON p.project_id=? AND p.owner_user_id=j.user_id "
                "WHERE j.cron_id=? AND j.user_id=? AND j.agent_id=? AND a.user_id=j.user_id "
                "AND a.enabled=1 AND a.kind='expert' AND j.task_type='agent' FOR UPDATE OF j",
                (project, job, owner, agent),
            ).fetchone()
            if not row or (
                row["prompt"],
                row["schedule_spec"],
                row["model"],
                bool(row["fresh_thread"]),
            ) != (prompt, trigger, model, fresh):
                raise RuntimeConflict("schedule_changed")
            if row["mcp_servers"] and row["mcp_servers"] != "[]":
                raise RuntimeConflict("schedule_desktop_tools_required")
            binding = hashlib.sha256(
                f"{job}\0{project}\0{installation}\0{approval_id}".encode()
            ).hexdigest()[:32]
            if row["desktop_binding_id"] == binding:
                return binding
            conn.execute(
                "UPDATE cron_jobs SET desktop_project_id=?,desktop_installation_hash=?,"
                "desktop_binding_id=?,desktop_approved_at=EXTRACT(EPOCH FROM clock_timestamp()),desktop_last_task_id=NULL,last_status=NULL,last_error=NULL "
                "WHERE cron_id=?",
                (project, installation, binding, job),
            )
            return binding

    def revoke(self, job: str, owner: int, installation: str, binding: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE cron_jobs SET desktop_project_id=NULL,desktop_installation_hash=NULL,"
                "desktop_binding_id=NULL,desktop_approved_at=NULL,desktop_last_task_id=NULL,last_status='needs_device',last_error=NULL "
                "WHERE cron_id=? AND user_id=? AND desktop_installation_hash=? AND desktop_binding_id=?",
                (job, owner, installation, binding),
            )

    def enqueue(self, job: str, fire_key: str | None) -> None:
        scheduled_at = None
        if fire_key:
            # Calendar triggers carry an ISO timestamp. Mail events carry an opaque ID.
            with contextlib.suppress(ValueError):
                scheduled_at = datetime.fromisoformat(fire_key).timestamp()
        fired = int(scheduled_at if scheduled_at is not None else time.time())
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM cron_jobs WHERE cron_id=? FOR UPDATE", (job,)
            ).fetchone()
            if not row or row["task_type"] != "agent" or (fire_key and not row["enabled"]):
                return
            if (
                scheduled_at is not None
                and row["desktop_approved_at"]
                and scheduled_at < row["desktop_approved_at"]
            ):
                return  # A late scheduler callback belongs to the preceding authorization.
            token = uuid4().hex
            task = "sjob_" + token
            thread = "timer_" + (
                token
                if row["fresh_thread"] or not row["desktop_binding_id"]
                else row["desktop_binding_id"]
            )
            new = conn.execute(
                "INSERT INTO desktop_cron_runs(task_id,cron_id,fire_key,binding_id,thread_id,expires_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(cron_id,fire_key) DO NOTHING RETURNING task_id",
                (
                    task,
                    job,
                    fire_key or "manual:" + token,
                    row["desktop_binding_id"] or "",
                    thread,
                    fired + DESKTOP_RUN_WINDOW,
                ),
            ).fetchone()
            if not new:
                return
            if not row["desktop_binding_id"] or not row["desktop_project_id"]:
                conn.execute(
                    "UPDATE cron_jobs SET last_status='needs_device',last_run_at=?,last_error=NULL WHERE cron_id=?",
                    (fired, job),
                )
                return
            if not row["desktop_last_task_id"] or fired >= (row["last_run_at"] or 0):
                # A returning device picks up only the latest still-valid occurrence.
                conn.execute(
                    "UPDATE cron_jobs SET desktop_last_task_id=?,last_run_at=?,last_status='waiting_device',last_error=NULL WHERE cron_id=?",
                    (task, fired, job),
                )

    def pending(self, owner: int, installation: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT j.cron_id,r.binding_id,r.task_id,r.thread_id FROM cron_jobs j "
                "JOIN desktop_cron_runs r ON r.task_id=j.desktop_last_task_id AND r.binding_id=j.desktop_binding_id "
                "WHERE j.user_id=? AND j.desktop_installation_hash=? AND j.desktop_project_id IS NOT NULL "
                "AND j.last_status='waiting_device' AND r.expires_at>? ORDER BY r.expires_at,j.cron_id LIMIT 100",
                (owner, installation, int(time.time())),
            ).fetchall()
        return [dict(row) for row in rows]

    def report(self, owner: int, installation: str, task: str, status: str) -> None:
        if status not in {"unknown", "error"}:
            raise ValueError("invalid_schedule_status")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE cron_jobs SET last_status=? WHERE user_id=? AND desktop_installation_hash=? "
                "AND desktop_last_task_id=? AND last_status='waiting_device' "
                "AND NOT EXISTS (SELECT 1 FROM company_runtime_tasks WHERE task_id=?)",
                (status, owner, installation, task, task),
            )


def authorize_scheduled_start(
    conn: Any, task: str, owner: int, installation: str, request: dict[str, Any]
) -> None:
    """Fence a poll against an edit, rebind, newer fire or expiry at actual task acquisition."""
    row = conn.execute(
        "SELECT j.agent_id,j.desktop_project_id,j.prompt,j.model,r.thread_id FROM cron_jobs j "
        "JOIN desktop_cron_runs r ON r.cron_id=j.cron_id AND r.binding_id=j.desktop_binding_id "
        "WHERE r.task_id=? AND j.desktop_last_task_id=r.task_id AND j.user_id=? "
        "AND j.desktop_installation_hash=? AND j.last_status='waiting_device' AND r.expires_at>? "
        "FOR UPDATE OF j",
        (task, owner, installation, int(time.time())),
    ).fetchone()
    if any(
        request.get(key)
        for key in (
            "edit_message_id",
            "hitl_policy",
            "knowledge_base_ids",
            "conversation_mode",
            "reasoning_mode",
            "reasoning_effort",
        )
    ):
        raise RuntimeConflict("schedule_no_longer_due")
    if not row or (
        row["agent_id"],
        row["desktop_project_id"],
        row["prompt"],
        row["model"],
        row["thread_id"],
    ) != (
        request.get("agent_id"),
        request.get("project_id"),
        request.get("text"),
        request.get("model"),
        request.get("thread_id"),
    ):
        raise RuntimeConflict("schedule_no_longer_due")
