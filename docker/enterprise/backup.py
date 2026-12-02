#!/usr/bin/env python3
"""Quiesced Enterprise backup of the two databases, app files, media and deployment secrets."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path


def backup(
    env_file: Path,
    destination: Path,
    *,
    roles: bool = False,
    profile: str = "4g",
) -> None:
    if profile not in {"4g", "8g", "16g"}:
        raise SystemExit("Unknown resource profile")
    directory = Path(__file__).parent
    profile_file = directory / "profiles" / f"{profile}.env"
    compose = [
        "docker",
        "compose",
        "--env-file",
        str(env_file.resolve()),
    ]
    if roles:
        compose += ["--env-file", str(profile_file)]
    compose += ["-f", str(directory / ("compose.roles.yml" if roles else "compose.yml"))]
    config = json.loads(subprocess.check_output([*compose, "config", "--format", "json"]))
    runtime = "worker" if roles else "octop"
    mounts = config["services"][runtime]["volumes"]
    app = Path(next(m["source"] for m in mounts if m["target"] == "/data/.octop"))
    root = app.parent
    installation_id = config["services"][runtime]["environment"]["OCTOP_INSTALLATION_ID"]
    markers = [
        root / component / "enterprise-installation-id"
        for component in ("app", "media", "postgres")
    ]
    if not installation_id or any(
        not marker.is_file() or marker.read_text().strip() != installation_id for marker in markers
    ):
        raise SystemExit("Installation mismatch. Select the matching deployment configuration.")
    if destination.resolve().is_relative_to(root.resolve()):
        raise SystemExit("Backup destination must be outside the deployment data directory")
    psql = [
        *compose,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "octop_bootstrap",
    ]
    for database, marker in (
        ("octop", "_octop_app_installation_v1"),
        ("octop_im", "_octop_im_installation_v1"),
    ):
        recorded = subprocess.check_output(
            [
                *psql,
                "-d",
                database,
                "-c",
                f"SELECT installation_id FROM {marker} WHERE singleton",
            ],
            text=True,
        ).strip()
        if recorded != installation_id:
            raise SystemExit(
                f"Installation mismatch in {database}. Select the matching deployment."
            )
    image = config["services"][runtime]["image"]
    subprocess.run(["docker", "image", "inspect", image], check=True, stdout=subprocess.DEVNULL)
    running = subprocess.check_output(
        [*compose, "ps", "--services", "--status", "running"], text=True
    ).split()
    ordered = (
        ("edge", "web1", "web2", "web3", "worker", "worker2", "worker3", "communication")
        if roles
        else ("octop", "communication")
    )
    services = [s for s in ordered if s in running]
    executors = []
    maintenance = [*compose, "run", "--rm", "--no-deps", "worker", "octop", "execution"]
    if roles:
        nodes = json.loads(subprocess.check_output([*maintenance, "nodes"]))
        executors = [
            node for node in nodes if node["role"] == "worker" and node["state"] != "stopped"
        ]
    destination.mkdir(parents=True, exist_ok=False)
    destination.chmod(0o700)
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "complete": False,
        "components": ["octop", "octop_im", "app", "media", "secrets", "deployment.env"],
        "installation_id": installation_id,
        "application_image": image,
        "excluded": ["employee_computer_projects"],
        "files": {},
    }
    if roles:
        manifest.update(process_roles=True, resource_profile=profile, automatic_restart=False)
    try:
        if services:
            subprocess.run([*compose, "stop", *services], check=True)
        if executors:
            # A stopped container can leave its last heartbeat valid for one lease.
            # Wait once on the database clock. A renewal or new incarnation still fails confirm-stop.
            subprocess.run(
                [
                    *psql,
                    "-d",
                    "octop",
                    "-c",
                    "SELECT pg_sleep(GREATEST(0, MAX(lease_until) - EXTRACT(EPOCH FROM clock_timestamp()))) "
                    "FROM execution_nodes WHERE role='worker' AND state <> 'stopped'",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        for node in executors:
            subprocess.run(
                [
                    *maintenance,
                    "confirm-stop",
                    "--node",
                    node["node_id"],
                    "--incarnation",
                    node["incarnation"],
                ],
                check=True,
            )
        for database in ("octop", "octop_im"):
            with (destination / f"{database}.dump").open("wb") as stream:
                subprocess.run(
                    [
                        *compose,
                        "exec",
                        "-T",
                        "postgres",
                        "pg_dump",
                        "-U",
                        "octop_bootstrap",
                        "-Fc",
                        database,
                    ],
                    stdout=stream,
                    check=True,
                )
        with tarfile.open(destination / "files.tar.gz", "w:gz") as archive:
            for name in ("app", "media", "secrets"):
                archive.add(root / name, arcname=name)
            marker = Path("postgres/enterprise-installation-id")
            archive.add(root / marker, arcname=str(marker))
        shutil.copy2(env_file, destination / "deployment.env")
        if roles:
            shutil.copy2(profile_file, destination / "resource-profile.env")
        for path in destination.iterdir():
            with path.open("rb") as stream:
                manifest["files"][path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest["complete"] = True
    finally:
        # Restart even if writing the manifest fails (for example a full backup disk).
        try:
            (destination / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        finally:
            if services and not roles:
                subprocess.run([*compose, "start", *services], check=True)
            if roles:
                print(
                    "Role deployment remains stopped. Follow ROLES.md to restart with fresh worker identities."
                )
    print(destination / "manifest.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--roles",
        action="store_true",
        help="Use the role deployment and leave writers stopped for verified restart",
    )
    parser.add_argument("--profile", choices=("4g", "8g", "16g"), default="4g")
    args = parser.parse_args()
    backup(
        args.env,
        args.output,
        roles=args.roles,
        profile=args.profile,
    )
