"""Exercise the portable shell entrypoint and its target resolver without downloading wheels."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "desktop" / "portable" / "vendor-wheels.sh"
BASH = shutil.which("bash")

# ``extra`` is empty for these; only the two override platforms add an argument.
NO_OVERRIDE_PLATS = ["darwin-arm64", "linux-amd64", "windows-amd64"]
OVERRIDE_PLATS = ["darwin-amd64", "windows-arm64"]

# The installers and packaging scripts are POSIX shell entry points.
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX-only shell scripts")

pytestmark = [posix_only, pytest.mark.skipif(not BASH, reason="bash required")]

UV_STUB = """#!/bin/sh
printf 'CMD %s\\n' "$*" >> "$VW_STUB_LOG"
i=0
for arg in "$@"; do
  i=$((i + 1))
  printf 'ARG%d=[%s]\\n' "$i" "$arg" >> "$VW_STUB_LOG"
done
if [ "$1" = "export" ]; then
  for arg in "$@"; do
    case "$arg" in
      *.txt) : > "$arg" ;;
    esac
  done
elif [ "$1 $2" = "python find" ]; then
  echo "$VW_STUB_PYTHON"
elif [ "$1 $2" = "pip compile" ]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "-o" ]; then
      echo 'packages = []' > "$2"
      break
    fi
    shift
  done
fi
exit 0
"""


def _run_vendor(plat: str, tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], str]:
    assert SCRIPT.is_file(), SCRIPT
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    uv = stub_dir / "uv"
    uv.write_text(UV_STUB, encoding="utf-8")
    uv.chmod(0o755)
    log = tmp_path / "uv-stub.log"

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    env["GREEN_ROOT"] = str(tmp_path / "green")
    env["VW_STUB_LOG"] = str(log)
    env["VW_STUB_PYTHON"] = sys.executable

    result = subprocess.run(
        [str(BASH), str(SCRIPT), plat],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    argv_log = log.read_text(encoding="utf-8") if log.exists() else ""
    return result, argv_log


@pytest.mark.parametrize("plat", NO_OVERRIDE_PLATS + OVERRIDE_PLATS)
def test_target_resolver_is_reached(plat: str, tmp_path: Path) -> None:
    result, argv_log = _run_vendor(plat, tmp_path)

    assert "unbound variable" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    assert any(
        line.startswith("CMD pip compile") and "--python-platform" in line
        for line in argv_log.splitlines()
    )


@pytest.mark.parametrize("plat", NO_OVERRIDE_PLATS)
def test_empty_optional_argv_adds_no_argument(plat: str, tmp_path: Path) -> None:
    result, argv_log = _run_vendor(plat, tmp_path)

    compile_target = [
        line
        for line in argv_log.splitlines()
        if line.startswith("CMD pip compile") and "--python-platform" in line
    ]
    assert compile_target, result.stderr
    assert "--overrides" not in compile_target[0]
    assert "=[]" not in argv_log, argv_log


@pytest.mark.parametrize("plat", OVERRIDE_PLATS)
def test_override_platform_still_passes_its_file(plat: str, tmp_path: Path) -> None:
    result, argv_log = _run_vendor(plat, tmp_path)

    assert "--overrides" in argv_log
    assert f"overrides-{plat}.txt]" in argv_log
