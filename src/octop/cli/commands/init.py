"""`octop init` — bootstrap a fresh Octop install (DB + first admin)."""

from __future__ import annotations

import shutil

import click


@click.command("init")
@click.option(
    "--admin-username",
    envvar="OCTOP_ADMIN_USERNAME",
    default=None,
    help="First admin username (or set OCTOP_ADMIN_USERNAME).",
)
@click.option(
    "--admin-password",
    envvar="OCTOP_ADMIN_PASSWORD",
    default=None,
    help="First admin password (or set OCTOP_ADMIN_PASSWORD).",
)
@click.option(
    "--admin-display-name",
    envvar="OCTOP_ADMIN_DISPLAY_NAME",
    default=None,
    help="Optional display name for the admin user.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Reserved for SQLite test fixtures. Enterprise installations require a new directory.",
)
@click.option(
    "--yes",
    "non_interactive",
    is_flag=True,
    default=False,
    help="Skip all interactive prompts.",
)
def init(
    admin_username: str | None,
    admin_password: str | None,
    admin_display_name: str | None,
    force: bool,
    non_interactive: bool,
) -> None:
    """Bootstrap an Octop server (~/.octop dir, DB migrations, first admin)."""
    from octop.config import initialize_config_file, load_config
    from octop.infra.agents.plugins.manager import PluginManager
    from octop.infra.db.factory import (
        POSTGRESQL_REQUIRED_MESSAGE,
        assert_postgresql_control_plane,
        open_database,
    )
    from octop.infra.db.installation import FRESH_INSTALL_REQUIRED
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.errors import OctopError
    from octop.infra.users.password import hash_password, validate_password_policy
    from octop.infra.utils.env_file import apply_env_file, env_file_path
    from octop.infra.utils.paths import PathLayout

    paths = PathLayout.from_env()
    home = paths.root

    if home.exists():
        apply_env_file(env_file_path(paths.root))
    config = load_config(paths.config, write_defaults=False)
    try:
        assert_postgresql_control_plane(config.database)
    except ValueError as exc:
        raise click.ClickException(POSTGRESQL_REQUIRED_MESSAGE) from exc
    if config.database.is_postgresql and force:
        raise click.ClickException(FRESH_INSTALL_REQUIRED)
    # Sidecar files (octop-login.txt, NAS share metadata) must not block first
    # bootstrap. Only an existing control-plane DB counts as an install.
    has_db = (home / "octop.db").is_file()
    if config.database.is_sqlite and home.exists() and any(home.iterdir()):
        if has_db and not force:
            click.echo(
                f"error: {home} already exists and is not empty. Use --force to reset.",
                err=True,
            )
            raise SystemExit(1)
        if force:
            if not non_interactive:
                from octop.cli.support import prompts as _prompts

                if not _prompts.confirm(
                    f"Wipe {home}? This deletes ALL Octop state.", default=False
                ):
                    click.echo("aborted", err=True)
                    raise SystemExit(1)
            shutil.rmtree(home)

    db = open_database(config, paths)
    try:
        try:
            run_migrations(db)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if config.database.is_postgresql and UserRepo(db).count():
            raise click.ClickException("Administrator setup has already been completed.")
        paths.ensure_root()
        initialize_config_file(paths.config)
        PluginManager(plugins_dir=paths.plugins_dir, config_path=paths.config).seed_bundled()

        username = admin_username
        password = admin_password
        display_name = admin_display_name

        if not non_interactive:
            from octop.cli.support import prompts as _prompts

            if not username:
                username = _prompts.text("Admin username:")
            if not password:
                password = _prompts.password("Admin password:")
            if display_name is None:
                display_name = _prompts.text("Display name (optional):", default="") or None

        if not username:
            click.echo("error: admin username is required", err=True)
            raise SystemExit(1)
        try:
            validate_password_policy(password or "")
        except OctopError as exc:
            click.echo(f"error: {exc.message}", err=True)
            raise SystemExit(1) from None

        UserRepo(db).create(
            username=username,
            password_hash=hash_password(password or ""),
            role="admin",
            display_name=display_name,
        )
    finally:
        db.close()

    click.echo(f"\u2705 Octop bootstrapped at {home}")
    click.echo(f"   admin user: {username}")
    click.echo("   next: `octop run` (optional: `octop agent use <id>` to pin default agent)")
