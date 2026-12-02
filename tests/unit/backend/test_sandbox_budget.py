"""Execution budget invariants, zero-budget containerless mode, and stop verification."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from tests.unit.db.test_execution import seed_execution

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo
from octop.infra.execution.profiles import memory_bytes
from octop.infra.execution.stop_verifier import (
    confirm_container_stopped,
    confirm_worker_stopped,
)

MEMORY = 256 * 1024**2


@pytest.fixture
def budget(tmp_path):
    pool = SqlitePool(tmp_path / "budget.db")
    run_migrations(pool)
    ExecutionRepo(pool).configure_sandbox_budget(total=2 * MEMORY, sandbox=MEMORY)
    repo, user = seed_execution(pool)
    yield pool, repo, user
    pool.close()


def reserve(repo, name, node="worker", boot="boot1"):
    return repo.reserve_sandbox(node, boot, "expert", name, MEMORY)


def test_atomic_global_limit_duplicate_reservations_and_generation_fence(budget):
    _, repo, _ = budget
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda n: reserve(repo, str(n)), range(16)))
    assert sum(token is not None for token in results) == 2
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    assert repo.sandbox_pressure()
    name = str(next(i for i, token in enumerate(results) if token))
    token = results[int(name)]
    assert reserve(repo, name) == token
    repo.release_sandbox("worker", "boot1", name, "stale-token")
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    repo.release_sandbox("worker", "boot1", name, token)
    assert not repo.sandbox_pressure()
    replacement = reserve(repo, name)
    assert replacement and replacement != token
    repo.release_sandbox("worker", "boot1", name, token)
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY


def test_expiry_never_releases_legacy_reservation_and_cold_config_requires_stop(budget):
    pool, repo, _ = budget
    reserve(repo, "one")
    reserve(repo, "two", "worker2", "boot2")
    with pool.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='worker'")
    repo.expire_nodes()
    assert reserve(repo, "three", "worker2", "boot2") is None
    with pytest.raises(ExecutionConflict, match="fenced"):
        reserve(repo, "one")
    with pytest.raises(ExecutionConflict, match="stop_unconfirmed"):
        repo.configure_sandbox_budget(total=0, sandbox=0)
    with pytest.raises(ExecutionConflict, match="workspace_stop_unconfirmed"):
        confirm_worker_stopped(repo, "worker", "boot1")
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY


def test_zero_sandbox_budget_for_containerless_mode_once_workers_stopped(budget):
    _, repo, _ = budget
    repo.relinquish_lease("worker", "boot1")
    confirm_worker_stopped(repo, "worker", "boot1", reason="cutover")
    repo.relinquish_lease("worker2", "boot2")
    confirm_worker_stopped(repo, "worker2", "boot2", reason="cutover")
    repo.configure_sandbox_budget(total=0, sandbox=0)
    assert repo.sandbox_budget()["limit_bytes"] == 0
    assert repo.sandbox_budget()["sandbox_bytes"] == 0
    assert not repo.sandbox_pressure()


def test_new_stop_verifier_can_confirm_old_workers_before_schema_repair(budget):
    pool, repo, _ = budget
    with pool.transaction() as conn:
        conn.execute("DROP TABLE execution_sandboxes")
        conn.execute("DROP TABLE execution_sandbox_budget")
    worker = {
        "Id": "container1",
        "Config": {"Labels": {"org.octop.node": "worker", "org.octop.incarnation": "boot1"}},
        "State": {"Running": False, "Restarting": False, "FinishedAt": "verified"},
    }
    docker = SimpleNamespace(
        api=SimpleNamespace(inspect_container=lambda _: worker, containers=lambda **kwargs: [])
    )
    confirm_container_stopped(repo, docker, "worker", "boot1")
    assert repo.node("worker")["state"] == "stopped"
    run_migrations(pool)
    assert repo.sandbox_budget()["used_bytes"] == 0


@pytest.mark.parametrize(
    "value,expected", [("256m", MEMORY), ("1G", 1024**3), ("8192k", 8 * 1024**2), ("1024", 1024)]
)
def test_memory_size_units(value, expected):
    assert memory_bytes(value) == expected


@pytest.mark.parametrize("value", ["", "0", "-1g", "0.5g", "1gb", "2t", "unlimited"])
def test_invalid_memory_sizes(value):
    with pytest.raises(ValueError):
        memory_bytes(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("locale,part", [("zh", "沙箱总内存"), ("en", "sandbox memory budget")])
async def test_capacity_error_is_localized_and_retryable(locale, part):
    from octop.api.common.execution import execution_error_response

    request = Request({"type": "http", "headers": [(b"accept-language", locale.encode())]})
    response = await execution_error_response(
        request, ExecutionConflict("sandbox_memory_exhausted")
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    error = json.loads(response.body)["error"]
    assert error["code"] == "SANDBOX_MEMORY_EXHAUSTED" and part in error["message"]
