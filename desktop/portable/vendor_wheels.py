"""Cache uv's resolved distributions for the portable target and its build backend."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen


def cache_artifact(url: str, digest: str | None, work: Path, destination: Path) -> None:
    filename = Path(unquote(urlsplit(url).path)).name
    staged = work / filename
    cached = destination / filename
    if digest and cached.is_file():
        with cached.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                return
    with urlopen(url, timeout=90) as source, staged.open("wb") as out:
        shutil.copyfileobj(source, out)
    if digest:
        with staged.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"SHA-256 mismatch for {filename}")
    if filename.endswith(".whl"):
        os.replace(staged, cached)
        return
    # Native targets may depend on a project that only publishes a source distribution.
    with tempfile.TemporaryDirectory(dir=work) as build:
        subprocess.run(
            ["uv", "build", "--wheel", "--python", sys.executable, "--out-dir", build, str(staged)],
            check=True,
        )
        (wheel,) = Path(build).glob("*.whl")
        os.replace(wheel, destination / wheel.name)


def cache_wheels(requirements: Path, destination: Path, options: list[str]) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination) as temp:
        work = Path(temp)
        lock = work / "pylock.toml"
        subprocess.run(
            [
                "uv",
                "pip",
                "compile",
                "--python",
                sys.executable,
                "--format",
                "pylock.toml",
                "--generate-hashes",
                *options,
                str(requirements),
                "-o",
                str(lock),
            ],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        for package in tomllib.loads(lock.read_text(encoding="utf-8")).get("packages", []):
            # uv can select both a native wheel and a compatible pure-Python wheel.
            for artifact in package.get("wheels") or [package["sdist"]]:
                cache_artifact(artifact["url"], artifact["hashes"].get("sha256"), work, destination)


if __name__ == "__main__":
    wheel_dir, inputs = map(Path, sys.argv[1:3])
    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    build_requires = tomllib.loads(project.read_text(encoding="utf-8"))["build-system"]["requires"]
    # The local project wheel is built on the packaging host, including when targeting another OS.
    with tempfile.TemporaryDirectory() as temp:
        build_inputs = Path(temp) / "build-requirements.txt"
        build_inputs.write_text("\n".join(build_requires) + "\n", encoding="utf-8")
        cache_wheels(build_inputs, wheel_dir / "build", [])
    cache_wheels(inputs, wheel_dir, sys.argv[3:])
