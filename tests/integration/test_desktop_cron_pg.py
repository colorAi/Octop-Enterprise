"""An employee's timer can only start on the approved desktop and project."""

import os
from uuid import uuid4

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.company_projects import CompanyProjectRepo
from octop.infra.db.repos.company_runtime import CompanyRuntimeRepo, RuntimeConflict
from octop.infra.db.repos.cron import CronJobRepo
from octop.infra.db.repos.users import UserRepo
from tests.support.postgresql import requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


@pytest.fixture
def timer():
    db = PostgresPool(os.environ["OCTOP_TEST_DATABASE_URL"])
    run_migrations(db)
    tag = uuid4().hex
    users = UserRepo(db)
    owner = users.create(username="timer_" + tag, role="user")
    agent, project, job = "a" + tag, "p" + tag, "j" + tag
    agents, projects, jobs = AgentRepo(db), CompanyProjectRepo(db), CronJobRepo(db)
    try:
        agents.create(agent_id=agent, user_id=owner, name="Desk")
        projects.register(project, owner, "workstation", "Reports")
        jobs.create(
            cron_id=job,
            agent_id=agent,
            user_id=owner,
            trigger="interval:3600",
            prompt="Summarize the report",
            session_key=f"dashboard:{agent}:{owner}",
            task_type="agent",
        )
        yield db, jobs, job, owner, agent, project
    finally:
        jobs.delete(job)
        users.delete(owner)
        db.close()


def test_timer_reconnect_and_real_receipt(timer):
    db, jobs, job, owner, agent, project = timer
    queue = jobs.desktop
    queue.enqueue(job, "first")
    assert jobs.get(job).last_status == "needs_device"
    binding = queue.bind(
        job,
        owner,
        agent,
        project,
        "workstation",
        "Summarize the report",
        "interval:3600",
        None,
        False,
        uuid4().hex,
    )
    queue.enqueue(job, "first")  # A replay from before approval must stay inert.
    assert not queue.pending(owner, "workstation")
    queue.enqueue(job, "hour-2")
    assert jobs.get(job).last_status == "waiting_device"
    assert queue.pending(owner, "other-workstation") == []
    pending = queue.pending(owner, "workstation")
    assert len(pending) == 1 and pending[0]["binding_id"] == binding
    queue.enqueue(job, "hour-2")
    assert queue.pending(owner, "workstation") == pending
    run = pending[0]
    thread = run["thread_id"]
    CompanyProjectRepo(db).create_thread(
        project,
        owner,
        "workstation",
        thread_id=thread,
        agent_id=agent,
        device_id="new-login",
        title="Hourly report",
    )
    runtime = CompanyRuntimeRepo(db)
    request = {
        "task_id": run["task_id"],
        "thread_id": thread,
        "agent_id": agent,
        "project_id": project,
        "text": "Summarize the report",
    }
    args = {
        "task_id": run["task_id"],
        "thread_id": thread,
        "owner": owner,
        "agent_id": agent,
        "device_id": "new-login",
        "expert": {},
        "recovery_hash": "recovery",
        "request": request,
    }
    with pytest.raises(RuntimeConflict):
        runtime.acquire(installation_hash="other-workstation", **args)
    runtime.acquire(installation_hash="workstation", **args)
    assert not queue.pending(owner, "workstation")
    assert jobs.get(job).last_status == "running"
    with pytest.raises(RuntimeConflict, match="task_identity_conflict"):
        runtime.acquire(
            installation_hash="workstation", **{**args, "recovery_hash": "other-process"}
        )
    runtime.transition(run["task_id"], "completed")
    queue.enqueue(job, "hour-2")
    assert jobs.get(job).last_status == "ok"
    assert not queue.pending(owner, "workstation")


def test_changed_or_revoked_timer_cannot_consume_an_old_delivery(timer):
    db, jobs, job, owner, agent, project = timer
    queue = jobs.desktop
    binding = queue.bind(
        job,
        owner,
        agent,
        project,
        "workstation",
        "Summarize the report",
        "interval:3600",
        None,
        False,
        uuid4().hex,
    )
    queue.enqueue(job, "hour-1")
    first = queue.pending(owner, "workstation")[0]
    queue.enqueue(job, "hour-2")
    second = queue.pending(owner, "workstation")[0]
    assert second["task_id"] != first["task_id"]
    jobs.update(job, prompt="Changed instruction")
    assert not queue.pending(owner, "workstation")
    with pytest.raises(RuntimeConflict):
        queue.bind(
            job,
            owner,
            agent,
            project,
            "workstation",
            "Summarize the report",
            "interval:3600",
            None,
            False,
            uuid4().hex,
        )
    replacement = queue.bind(
        job,
        owner,
        agent,
        project,
        "workstation",
        "Changed instruction",
        "interval:3600",
        None,
        False,
        uuid4().hex,
    )
    assert replacement != binding
    queue.enqueue(job, "hour-3")
    queue.revoke(job, owner, "workstation", replacement)
    assert jobs.get(job).last_status == "needs_device"
    assert not queue.pending(owner, "workstation")


def test_approval_generation_owner_and_expiry(timer):
    from datetime import UTC, datetime, timedelta

    db, jobs, job, owner, agent, project = timer
    queue = jobs.desktop
    consent = (
        job,
        owner,
        agent,
        project,
        "workstation",
        "Summarize the report",
        "interval:3600",
        None,
        False,
    )
    approval = uuid4().hex
    binding = queue.bind(*consent, approval)
    queue.enqueue(job, "mail:repeat")
    (first,) = queue.pending(owner, "workstation")
    assert queue.bind(*consent, approval) == binding
    assert queue.pending(owner, "workstation") == [first]
    assert queue.pending(owner + 1, "workstation") == []
    queue.report(owner + 1, "workstation", first["task_id"], "error")
    assert queue.pending(owner, "workstation") == [first]
    assert queue.bind(*consent, uuid4().hex) != binding
    assert not queue.pending(owner, "workstation")
    queue.enqueue(job, "mail:repeat")
    assert not queue.pending(owner, "workstation")
    queue.enqueue(job, (datetime.now(UTC) - timedelta(minutes=1)).isoformat())
    assert not queue.pending(owner, "workstation")  # Late callback from before this approval.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE cron_jobs SET desktop_approved_at=? WHERE cron_id=?",
            ((datetime.now(UTC) - timedelta(days=3)).timestamp(), job),
        )
    queue.enqueue(job, (datetime.now(UTC) - timedelta(days=2)).isoformat())
    assert not queue.pending(owner, "workstation")
    assert jobs.get(job).last_status == "expired"
    queue.enqueue(job, None)
    (current,) = queue.pending(owner, "workstation")
    queue.report(owner, "workstation", current["task_id"], "unknown")
    assert jobs.get(job).last_status == "unknown"
    assert not queue.pending(owner, "workstation")
