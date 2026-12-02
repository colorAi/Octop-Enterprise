"""Exercise the portable shell entry points in disposable build directories."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

PORTABLE = Path(__file__).resolve().parents[1] / "portable"
posix_only = pytest.mark.skipif(os.name != "posix", reason="Uses POSIX build tools")


@posix_only
def test_clean_preserves_client_manifest(tmp_path: Path) -> None:
    folder = tmp_path / "desktop" / "portable"
    folder.mkdir(parents=True)
    shutil.copy(PORTABLE / "Makefile", folder)
    manifest = folder / "requirements-client.txt"
    shutil.copy(PORTABLE / manifest.name, manifest)
    for name in ("requirements-windows-amd64.txt", "constraints-windows-amd64.txt"):
        (folder / name).touch()
    subprocess.run(["make", "-f", "desktop/portable/Makefile", "clean"], cwd=tmp_path, check=True)
    assert list(folder.glob("*.txt")) == [manifest]


def _wheel(directory: Path, name: str, version: str, tag: str = "py3-none-any") -> Path:
    dist = f"{name}-{version}.dist-info"
    wheel = directory / f"{name}-{version}-{tag}.whl"
    files = {
        f"{name}/__init__.py": "",
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{dist}/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n",
    }
    record = f"{dist}/RECORD"
    files[record] = "".join(f"{key},,\n" for key in [*files, record])
    with zipfile.ZipFile(wheel, "w") as archive:
        for key, body in files.items():
            archive.writestr(key, body)
    return wheel


@pytest.fixture
def portable_project(tmp_path: Path):
    python = subprocess.run(
        ["uv", "python", "find", "--no-python-downloads", "3.12"], text=True, capture_output=True
    )
    if python.returncode:
        pytest.skip("Offline portable build fixture needs CPython 3.12")
    repo = tmp_path / "repo"
    folder = repo / "desktop" / "portable"
    folder.mkdir(parents=True)
    for path in PORTABLE.glob("*.sh"):
        shutil.copy(path, folder)
    for path in PORTABLE.glob("*.py"):
        shutil.copy(path, folder)
    shutil.copytree(PORTABLE / "templates", folder / "templates")
    index = repo / "test-index"
    index.mkdir()
    for version in ("1.0", "2.0"):
        _wheel(index, "portable_example", version)
    _wheel(index, "portable_example", "1.0", "cp312-cp312-win_arm64")
    _wheel(index, "portable_build_helper", "1.0")
    _wheel(index, "standalone_only", "1.0")
    project_wheel = _wheel(index, "octop", "0.1")
    (repo / "pyproject.toml").write_text(
        '[build-system]\nrequires=["portable-build-helper==1.0"]\nbuild-backend="backend"\nbackend-path=["."]\n'
        '[project]\nname="octop"\nversion = "0.1"\nrequires-python=">=3.12"\n'
        'dependencies=["portable-example==1.0", "standalone-only==1.0"]\n[project.optional-dependencies]\nlocal-embedding=[]\n'
    )
    (repo / "backend.py").write_text(
        "import shutil\nfrom pathlib import Path\n"
        "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
        f"    name = {project_wheel.name!r}\n"
        "    shutil.copy(Path(__file__).parent / 'test-index' / name, wheel_directory)\n"
        "    return name\n"
    )
    (folder / "requirements-client.txt").write_text("portable-example>=1\n")
    build = tmp_path / "green"
    env = {
        **os.environ,
        "UV_NO_INDEX": "1",
        "UV_OFFLINE": "1",
        "UV_FIND_LINKS": str(index),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "GREEN_ROOT": str(build),
    }
    subprocess.run(["uv", "lock", "--python", python.stdout.strip()], cwd=repo, env=env, check=True)
    return folder, build, env, python.stdout.strip()


@posix_only
def test_vendor_collects_target_locked_wheels_for_offline_install(
    portable_project, tmp_path: Path
) -> None:
    folder, build, env, python = portable_project
    subprocess.run(
        ["bash", "vendor-wheels.sh", "--client-only", "windows-arm64"],
        cwd=folder,
        env=env,
        check=True,
    )
    wheels = build / "wheels" / "client" / "windows-arm64"
    assert "portable_example-1.0-cp312-cp312-win_arm64.whl" in {
        p.name for p in wheels.glob("*.whl")
    }
    assert not list(wheels.glob("portable_example-2.0-*.whl"))
    installed = tmp_path / "installed"
    clean_env = {**env, "UV_FIND_LINKS": str(wheels)}
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--no-cache",
            "--python",
            python,
            "--python-platform",
            "aarch64-pc-windows-msvc",
            "--target",
            str(installed),
            "portable-example",
        ],
        env=clean_env,
        check=True,
    )
    assert (installed / "portable_example-1.0.dist-info" / "METADATA").is_file()


@posix_only
def test_slim_build_keeps_full_portable_and_inputs(portable_project) -> None:
    folder, build, env, python = portable_project
    arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "amd64"
    plat = f"{platform.system().lower()}-{arch}"
    runtime_bin = build / "runtimes" / plat / "bin"
    runtime_bin.mkdir(parents=True)
    (runtime_bin / "python3").symlink_to(python)
    offline = {**env, "OCTOP_GREEN_OFFLINE": "1", "UV_CACHE_DIR": str(build / "offline-full")}
    offline.pop("UV_FIND_LINKS")
    subprocess.run(["bash", "vendor-wheels.sh", plat], cwd=folder, env=env, check=True)
    # A pre-existing flat wheel cache can also supply the local project's build backend.
    wheels = build / "wheels" / plat
    for dependency in (wheels / "build").glob("*.whl"):
        dependency.rename(wheels / dependency.name)
    (wheels / "build").rmdir()
    subprocess.run(["bash", "package.sh", plat], cwd=folder, env=offline, check=True)
    stage = build / "release" / f"Octop-{plat}"
    full_zip = stage.parent / f"Octop-portable-{plat}-0.1.zip"
    pins = build / f"requirements-{plat}.txt"
    original_zip, original_pins = full_zip.read_bytes(), pins.read_bytes()

    subprocess.run(
        ["bash", "vendor-wheels.sh", "--client-only", plat], cwd=folder, env=env, check=True
    )
    offline["UV_CACHE_DIR"] = str(build / "offline-client")
    subprocess.run(
        ["bash", "package.sh", "--client-only", plat], cwd=folder, env=offline, check=True
    )
    assert full_zip.read_bytes() == original_zip
    assert pins.read_bytes() == original_pins
    assert (stage / "packages" / "standalone_only-1.0.dist-info" / "METADATA").exists()
    assert (stage / "start.sh").exists()
    slim = stage.parent / "client" / f"Octop-client-runtime-{plat}-0.1.zip"
    with zipfile.ZipFile(slim) as archive:
        assert (
            f"Octop-{plat}/packages/portable_example-1.0.dist-info/METADATA" in archive.namelist()
        )
        assert f"Octop-{plat}/start.sh" not in archive.namelist()
        assert not any("standalone_only" in path for path in archive.namelist())
