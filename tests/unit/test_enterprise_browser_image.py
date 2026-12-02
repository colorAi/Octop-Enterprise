"""The offline build must honor an explicitly requested browser smoke check."""

from pathlib import Path


def test_browser_verification_argument_is_in_final_reuse_stage():
    dockerfile = Path(__file__).resolve().parents[2] / "docker/enterprise/Dockerfile.runtime-reuse"
    stage = dockerfile.read_text(encoding="utf-8").rsplit("\nFROM ", 1)[1]
    verify_step = stage.index("RUN --network=none VERIFY_BROWSER=")
    assert "ARG VERIFY_BROWSER=0" in stage[:verify_step].splitlines()
