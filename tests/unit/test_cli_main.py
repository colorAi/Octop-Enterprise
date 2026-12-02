"""tests/unit/test_cli_main.py — basic help/import smoke test."""

from __future__ import annotations

from click.testing import CliRunner

from octop.cli.main import cli


def test_root_help_lists_groups() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    out = result.output
    for grp in ("service", "user", "agent", "chat", "cron", "provider", "admin"):
        assert grp in out


def test_user_group_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["user", "--help"])
    assert result.exit_code == 0
    for cmd in ("create", "list", "passwd", "role", "disable", "delete"):
        assert cmd in result.output


def test_agent_group_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "--help"])
    assert result.exit_code == 0
    for cmd in ("create", "list", "start", "stop", "reload", "delete"):
        assert cmd in result.output


def test_admin_rotate_jwt_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["admin", "rotate-jwt-secret", "--help"])
    assert result.exit_code == 0


def test_provider_group_lists_test_subcommand() -> None:
    """Plan §13.6 requires ``provider test`` subcommand."""
    runner = CliRunner()
    result = runner.invoke(cli, ["provider", "--help"])
    assert result.exit_code == 0
    assert "test" in result.output


def test_provider_test_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["provider", "test", "--help"])
    assert result.exit_code == 0


def test_root_help_lists_global_options() -> None:
    """Plan §13.1 mandates root-level --user / --agent / --json options."""
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    out = result.output
    for opt in ("--user", "--agent", "--json"):
        assert opt in out


def test_channel_command_is_retired() -> None:
    """External IM channels command is retired in Octop Enterprise."""
    runner = CliRunner()
    result = runner.invoke(cli, ["channel", "list"])
    assert result.exit_code == 2
    assert "No such command" in result.output


def test_user_list_json_emits_dump(monkeypatch) -> None:
    """``user list`` is a Rich-rendered command outside agent scope; the
    same --json contract applies."""
    import json as _json

    payload = [{"id": 1, "username": "alice", "role": "user", "disabled": False}]

    def _fake_list(*, home=None):
        return payload

    from octop.cli.support import offline_ops as offline_mod

    monkeypatch.setattr(offline_mod, "list_users_offline", _fake_list)

    runner = CliRunner()
    result = runner.invoke(cli, ["--json", "user", "list"])
    assert result.exit_code == 0, result.output
    assert "│" not in result.output
    parsed = _json.loads(result.output.strip())
    assert parsed == payload


def test_root_help_does_not_import_subcommand_modules() -> None:
    """`octop --help` must not import individual command modules eagerly."""
    import importlib
    import sys

    for mod in list(sys.modules):
        if mod.startswith("octop.cli.commands."):
            del sys.modules[mod]
    importlib.invalidate_caches()
    # Force re-import of main itself so the lazy group is fresh.
    if "octop.cli.main" in sys.modules:
        del sys.modules["octop.cli.main"]
    from octop.cli.main import cli as fresh_cli

    runner = CliRunner()
    result = runner.invoke(fresh_cli, ["--help"])
    assert result.exit_code == 0

    leaked = [m for m in sys.modules if m.startswith("octop.cli.commands.")]
    assert leaked == [], f"Lazy loader leaked imports: {leaked}"
