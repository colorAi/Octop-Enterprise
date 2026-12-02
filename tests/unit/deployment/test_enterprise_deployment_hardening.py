"""Regression checks for enterprise fresh-install, proxy forwarding, and slim packaging."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

ROOT = Path(__file__).resolve().parents[3]


def _load_compose(relative: str) -> dict:
    return yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))


@pytest.mark.skipif(os.name != "posix", reason="PostgreSQL image uses a POSIX shell")
def test_postgres_entrypoint_syntax_and_top_level_ownership(tmp_path: Path) -> None:
    script = ROOT / "docker/enterprise/postgres-entrypoint.sh"
    subprocess.run(["/bin/sh", "-n", str(script)], check=True)
    text = script.read_text(encoding="utf-8")

    # Installation mismatch must fail BEFORE any ownership change or exec.
    check_idx = text.index("Installation mismatch")
    chown_idx = text.index("chown postgres:postgres")
    chmod_idx = text.index("chmod 0700")
    exec_idx = text.index("exec /usr/local/bin/docker-entrypoint.sh")
    assert check_idx < chown_idx < chmod_idx < exec_idx
    # Must remain non-recursive so the 0444 installation marker stays untouched.
    assert "chown -R" not in text

    # Dry-run mismatch rejection via sh in a sandboxed copy pointing to tmp_path.
    fake_data = tmp_path / "pg"
    fake_data.mkdir(mode=0o700)
    (fake_data / "enterprise-installation-id").write_text("other-id\n", encoding="ascii")
    patched = text.replace("/var/lib/postgresql/data", str(fake_data))
    runner = tmp_path / "entrypoint.sh"
    runner.write_text(patched, encoding="utf-8")
    res = subprocess.run(
        ["/bin/sh", str(runner)],
        env={**os.environ, "OCTOP_INSTALLATION_ID": "expected-id"},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "Installation mismatch" in res.stderr


def test_compose_forwarding_public_market_and_dependencies() -> None:
    monolith = _load_compose("docker/enterprise/compose.yml")
    octop_env = monolith["services"]["octop"]["environment"]
    assert octop_env["OCTOP_ENABLE_PUBLIC_SKILLHUB"] == "${OCTOP_ENABLE_PUBLIC_SKILLHUB:-}"
    assert monolith["services"]["communication"]["build"]["args"]["GOPROXY"] == "${GOPROXY:-}"

    roles = _load_compose("docker/enterprise/compose.roles.yml")
    for svc in ("worker", "web1", "web2"):
        env = roles["services"][svc]["environment"]
        assert env["OCTOP_ENABLE_PUBLIC_SKILLHUB"] == "${OCTOP_ENABLE_PUBLIC_SKILLHUB:-}"
    assert roles["services"]["communication"]["build"]["args"]["GOPROXY"] == "${GOPROXY:-}"

    # web2 should wait on optional worker2/worker3 consistently with web1.
    web2_deps = roles["services"]["web2"]["depends_on"]
    assert web2_deps["worker2"] == {"condition": "service_healthy", "required": False}
    assert web2_deps["worker3"] == {"condition": "service_healthy", "required": False}

    # Only substitute deployment variables, leaving nginx request variables intact.
    edge_env = roles["services"]["edge"]["environment"]
    assert edge_env["OCTOP_MAX_BODY_SIZE"] == "${OCTOP_MAX_BODY_SIZE:-50m}"
    raw_filter = edge_env["NGINX_ENVSUBST_FILTER"]
    assert "(?:" not in raw_filter
    effective_filter = raw_filter.replace("$$", "$")
    assert re.search(effective_filter, "OCTOP_WEB3_UPSTREAM")
    assert re.search(effective_filter, "OCTOP_MAX_BODY_SIZE")
    assert re.search(effective_filter, "OCTOP_INGRESS_PROXY_IP")
    assert not re.search(effective_filter, "remote_addr")


@pytest.mark.parametrize(
    ("settings", "override", "expected"),
    [
        ({}, "", False),
        ({"enable_public_skillhub": True}, "", True),
        ({"enable_public_skillhub": True}, "false", False),
        ({}, "true", True),
    ],
)
def test_public_market_setting_inherits_file_unless_overridden(
    tmp_path, monkeypatch, settings, override, expected
):
    from octop.config import load_config

    config = tmp_path / "config.json"
    config.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setenv("OCTOP_ENABLE_PUBLIC_SKILLHUB", override)
    assert load_config(config, write_defaults=False).enable_public_skillhub is expected


@pytest.mark.skipif(os.name != "posix", reason="The container entrypoints use a POSIX shell")
@pytest.mark.parametrize(
    ("bind", "upstream", "expected"),
    [
        ("127.0.0.1", "", "10.51.73.1"),
        ("0.0.0.0", "", "127.0.0.1"),
        ("192.168.5.28", "192.168.5.9", "192.168.5.9"),
    ],
)
def test_ingress_chooses_the_published_proxy_and_executes_monolith_command(
    bind, upstream, expected
):
    deploy = ROOT / "docker/enterprise"
    monolith = _load_compose("docker/enterprise/compose.yml")["services"]["octop"]
    edge = _load_compose("docker/enterprise/compose.roles.yml")["services"]["edge"]
    assert edge["entrypoint"] == [*monolith["entrypoint"], "/docker-entrypoint.sh"]
    remote_script = monolith["entrypoint"][1]
    mount = f"./ingress-entrypoint.sh:{remote_script}:ro"
    assert mount in edge["volumes"] and mount in monolith["volumes"]
    env = {
        "OCTOP_PUBLISHED_ADDRESS": bind,
        "OCTOP_PROXY_GATEWAY": "10.51.73.1",
        "OCTOP_INGRESS_PROXY_IP": upstream,
    }
    check = 'echo "$OCTOP_INGRESS_PROXY_IP"; echo "$FORWARDED_ALLOW_IPS"'
    command = [
        monolith["entrypoint"][0],
        str(deploy / "ingress-entrypoint.sh"),
        "/bin/sh",
        "-c",
        check,
    ]
    ingress, trusted = subprocess.check_output(command, env=env, text=True).splitlines()
    assert ingress == expected
    assert set(trusted.split(",")) == {"127.0.0.1", "::1", expected}
    env["FORWARDED_ALLOW_IPS"] = "10.51.73.9"
    assert subprocess.check_output(command, env=env, text=True).splitlines() == [
        expected,
        "10.51.73.9",
    ]


def test_nginx_templates_preserve_https_origin_and_forwarded_headers() -> None:
    roles_nginx = (ROOT / "docker/enterprise/roles-nginx.conf").read_text(encoding="utf-8")
    assert "set_real_ip_from ${OCTOP_INGRESS_PROXY_IP};" in roles_nginx
    assert "geo $realip_remote_addr $octop_trusted_proxy" in roles_nginx
    assert "proxy_set_header X-Forwarded-Proto $octop_forwarded_proto;" in roles_nginx
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in roles_nginx
    assert "proxy_set_header Host $http_host;" in roles_nginx
    assert "client_max_body_size ${OCTOP_MAX_BODY_SIZE};" in roles_nginx

    outer_nginx = (ROOT / "docker/enterprise/nginx.conf.example").read_text(encoding="utf-8")
    assert "proxy_set_header Host $http_host;" in outer_nginx
    assert "proxy_set_header X-Forwarded-Proto https;" in outer_nginx
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in outer_nginx
    assert "proxy_request_buffering off;" in outer_nginx


@pytest.mark.asyncio
async def test_default_forwarded_allow_ips_enables_https_ws_origin_and_blocks_spoofing() -> None:
    services = _load_compose("docker/enterprise/compose.roles.yml")["services"]
    prefix = "10.51.73"

    def template(value: str) -> str:
        return value.replace("${OCTOP_PROXY_NET_PREFIX:-172.30.240}", prefix)

    edge_ip = template(services["edge"]["networks"]["proxy"]["ipv4_address"])
    trusted = template(services["web1"]["environment"]["FORWARDED_ALLOW_IPS"]).replace(
        "${OCTOP_FORWARDED_ALLOW_IPS:-127.0.0.1,::1}", "127.0.0.1,::1"
    )
    assert edge_ip in trusted.split(",")
    worker_peers = template(services["worker"]["environment"]["FORWARDED_ALLOW_IPS"]).split(",")
    for name in ("web1", "web2", "web3"):
        web_networks = services[name]["networks"]
        assert template(web_networks["proxy"]["ipv4_address"]) in worker_peers
        assert set(services["worker"]["networks"]) & set(web_networks) == {"proxy"}
    assert edge_ip not in worker_peers
    assert all("/" not in peer and "*" not in peer for peer in [*worker_peers, *trusted.split(",")])
    seen: list[dict] = []

    async def inner(scope, receive, send):
        seen.append(dict(scope))

    app = ProxyHeadersMiddleware(inner, trusted_hosts=trusted)

    # Trusted Docker edge proxy forwarding HTTPS websocket on non-443 port :8444.
    ws_scope = {
        "type": "websocket",
        "scheme": "ws",
        "client": (edge_ip, 45678),
        "headers": [
            (b"host", b"192.168.5.28:8444"),
            (b"origin", b"https://192.168.5.28:8444"),
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-for", b"192.168.5.100"),
        ],
    }
    await app(ws_scope, None, None)  # type: ignore[arg-type]
    resolved = seen[-1]
    assert resolved["scheme"] == "wss"
    assert resolved["client"] == ("192.168.5.100", 0)
    expected_origin = (
        f"{'https' if resolved['scheme'] == 'wss' else 'http'}://"
        f"{dict(resolved['headers'])[b'host'].decode()}"
    )
    assert dict(resolved["headers"])[b"origin"].decode() == expected_origin

    # Untrusted external peer cannot spoof X-Forwarded-Proto or X-Forwarded-For.
    spoof_scope = {
        "type": "websocket",
        "scheme": "ws",
        "client": ("203.0.113.9", 55555),
        "headers": [
            (b"host", b"192.168.5.28:8444"),
            (b"origin", b"https://192.168.5.28:8444"),
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-for", b"10.0.0.1"),
        ],
    }
    await app(spoof_scope, None, None)  # type: ignore[arg-type]
    untrusted = seen[-1]
    assert untrusted["scheme"] == "ws"
    assert untrusted["client"] == ("203.0.113.9", 55555)


def test_communication_dockerfile_supports_optional_goproxy() -> None:
    dockerfile = (ROOT / "services/communication/Dockerfile").read_text(encoding="utf-8")
    assert "ARG GOPROXY=" in dockerfile
    assert "go mod download" in dockerfile


def test_slim_client_packaging_uses_uv_lock_constraints_and_portable_python() -> None:
    package_sh = ROOT / "desktop/portable/package.sh"
    vendor_sh = ROOT / "desktop/portable/vendor-wheels.sh"

    pkg_text = package_sh.read_text(encoding="utf-8")
    assert "--constraints" in pkg_text
    assert "--extra local-embedding" in pkg_text
    assert 'host_now="$(host_plat)"' not in pkg_text
    assert "elif command -v python >/dev/null 2>&1; then" in pkg_text

    vendor_text = vendor_sh.read_text(encoding="utf-8")
    assert "--client-only" in vendor_text
    assert "--constraints" in vendor_text

    # Every client requirement must either be locked in uv.lock or explicitly pinned with ==.
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_names = {pkg["name"].lower().replace("_", "-") for pkg in lock.get("package", [])}
    req_lines = [
        line.strip()
        for line in (ROOT / "desktop/portable/requirements-client.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert req_lines
    for raw in req_lines:
        spec = raw.split(";", 1)[0].strip()
        match = re.match(r"^([A-Za-z0-9_.-]+)(.*)$", spec)
        assert match is not None, f"Unparseable requirement: {raw}"
        name = match.group(1).lower().replace("_", "-")
        constraint = match.group(2).strip()
        if name not in locked_names:
            assert constraint.startswith("=="), (
                f"Client package {name!r} is absent from uv.lock and must be pinned with =="
            )


@pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None, reason="Uses the POSIX build shell"
)
@pytest.mark.parametrize("script", ["package.sh", "vendor-wheels.sh", "_common.sh", "rebuild.sh"])
def test_portable_shell_syntax(script: str) -> None:
    subprocess.run(["bash", "-n", script], cwd=ROOT / "desktop/portable", check=True)
