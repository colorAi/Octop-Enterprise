"""Knowledge grants and ACLs across repeated initialization of a 1.1 PostgreSQL database."""

import os
import uuid
from contextlib import ExitStack

import pytest

from tests.support.postgresql import requires_postgresql


@requires_postgresql
@pytest.mark.postgresql
def test_employee_knowledge_postgresql() -> None:
    from types import SimpleNamespace

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.knowledge import KnowledgeRepo
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.knowledge.access import KnowledgeAccess

    with ExitStack() as cleanup:
        pool = PostgresPool(os.environ["OCTOP_TEST_DATABASE_URL"])
        cleanup.callback(pool.close)
        run_migrations(pool)
        users = UserRepo(pool)
        repo = KnowledgeRepo(pool)

        def create_user(role: str) -> int:
            user_id = users.create(username=f"knowledge_{uuid.uuid4().hex}", role=role)
            cleanup.callback(users.delete, user_id)
            return user_id

        admin = create_user("admin")
        employee = create_user("user")
        other = create_user("user")
        base = repo.create_base(owner_user_id=admin, name="Company knowledge")
        cleanup.callback(repo.delete_base, base.id)
        access = KnowledgeAccess(SimpleNamespace(user_repo=users, knowledge_repo=repo))
        access.set(employee, [base.id], actor="admin")
        run_migrations(pool)
        assert base.id in {row.id for row in repo.list_visible(employee)}
        assert base.id not in {row.id for row in repo.list_visible(other)}
        assert repo.has_assignment(employee, base.id)
        access.set(employee, [], actor="admin")
        assert base.id not in {row.id for row in repo.list_visible(employee)}
        access.set(employee, [base.id], actor="admin")
        repo.delete_base(base.id)
        assert repo.assigned_base_ids(employee) == []
