"""Verify failure-safe shutdown/restart contracts without touching a Docker engine."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "enterprise_backup", Path(__file__).resolve().parents[3] / "docker/enterprise/backup.py"
)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)


@pytest.mark.parametrize(
    ("roles", "fail"),
    [(roles, fail) for roles in (False, True) for fail in ("none", "dump", "manifest")]
    + [(True, "renewed")],
)
def test_backup_resumes_services_and_marks_failures(tmp_path, monkeypatch, fail, roles):
    data = tmp_path / "data"
    for name in ("app", "media", "secrets", "postgres"):
        (data / name).mkdir(parents=True)
        (data / name / "sample").write_text(name)
    for component in ("app", "media", "postgres"):
        (data / component / "enterprise-installation-id").write_text("fixture-instance")
    env = tmp_path / "deployment.env"
    env.write_text("private fixture")
    output = tmp_path / "backup"
    calls = []
    lease_released = False
    config = {
        "services": {
            "worker" if roles else "octop": {
                "image": "fixture:source",
                "environment": {"OCTOP_INSTALLATION_ID": "fixture-instance"},
                "volumes": [{"source": str(data / "app"), "target": "/data/.octop"}],
            }
        }
    }

    def read(args, **kwargs):
        if args[:2] == ["docker", "ps"]:
            return "bind-mounted-sandbox\n"
        if "config" in args:
            return json.dumps(config).encode()
        if "psql" in args:
            return "fixture-instance\n"
        if "nodes" in args:
            return json.dumps(
                [{"node_id": "worker", "incarnation": "boot", "role": "worker", "state": "ready"}]
            ).encode()
        return "edge\nweb1\nweb2\nworker\ncommunication\n" if roles else "octop\ncommunication\n"

    def run(args, **kwargs):
        nonlocal lease_released
        calls.append(args)
        if "psql" in args and "pg_sleep" in args[-1]:
            assert any("stop" in call for call in calls)
            lease_released = fail != "renewed"
        if "confirm-stop" in args and not lease_released:
            raise subprocess.CalledProcessError(1, args, stderr="executor_lease_still_active")
        if "pg_dump" in args:
            if fail == "dump" and args[-1] == "octop_im":
                raise subprocess.CalledProcessError(1, args)
            kwargs["stdout"].write(b"fixture dump")

    monkeypatch.setattr(_module.subprocess, "check_output", read)
    monkeypatch.setattr(_module.subprocess, "run", run)
    if fail == "manifest":
        write_text = Path.write_text

        def fail_manifest(path, *args, **kwargs):
            if path.name == "manifest.json":
                raise OSError("disk full")
            return write_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fail_manifest)
    if fail != "none":
        with pytest.raises((subprocess.CalledProcessError, OSError)):
            _module.backup(env, output, roles=roles)
    else:
        _module.backup(env, output, roles=roles)
    if roles:
        assert not any("start" in call for call in calls)
        assert ["docker", "stop", "bind-mounted-sandbox"] not in calls
        proof = next(i for i, call in enumerate(calls) if "confirm-stop" in call)
        if fail == "renewed":
            assert not any("pg_dump" in call for call in calls)
        else:
            dump = next(i for i, call in enumerate(calls) if "pg_dump" in call)
            assert proof < dump
    else:
        assert calls[-1][-3:] == ["start", "octop", "communication"]
    if fail == "manifest":
        return
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["complete"] is (fail == "none")
    if fail == "none":
        assert set(manifest["files"]) == {
            "octop.dump",
            "octop_im.dump",
            "files.tar.gz",
            "deployment.env",
        } | ({"resource-profile.env"} if roles else set())


def test_backup_refuses_mixed_installations(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "enterprise-installation-id").write_text("older-installation")
    config = {
        "services": {
            "octop": {
                "environment": {"OCTOP_INSTALLATION_ID": "new-installation"},
                "volumes": [{"target": "/data/.octop", "source": str(app)}],
            }
        }
    }
    monkeypatch.setattr(_module.subprocess, "check_output", lambda *a, **kw: json.dumps(config))
    with pytest.raises(SystemExit, match="Installation mismatch"):
        _module.backup(tmp_path / "env", tmp_path / "out")
    assert not (tmp_path / "out").exists()
