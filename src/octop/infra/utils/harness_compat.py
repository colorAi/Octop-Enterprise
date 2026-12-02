"""Compatibility gate for optional server-side ``octop-harness`` integrations."""

from importlib.metadata import version

from packaging.specifiers import SpecifierSet

MIN_HARNESS_VERSION = "1.0.3"
SUPPORTED_HARNESS_VERSION = MIN_HARNESS_VERSION
_HARNESS_RANGE = f">={MIN_HARNESS_VERSION},<1.1"


def require_supported_harness() -> None:
    actual = version("octop-harness")
    if actual not in SpecifierSet(_HARNESS_RANGE):
        raise RuntimeError(
            f"Unsupported octop-harness {actual}; this release requires {_HARNESS_RANGE}"
        )
