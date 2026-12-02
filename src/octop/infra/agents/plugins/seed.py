"""Upgrade already-installed bundled plugins from the in-tree catalog.

New plugins are installed via the marketplace (copy today; remote ZIP later),
not by seed. Seed only refreshes local copies when the catalog version is newer.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

import yaml

from octop.infra.errors import corrupt_config_error
from octop.infra.utils.json_file import (
    JsonFileCorruptError,
    read_json_object,
    write_json_atomic,
)

# SHA-256 of the b5 catalog's plugin.yaml and main.py, joined with NUL after
# normalizing CRLF. Installed copies have no origin metadata. Both must match
# before retirement so a company's implementation under the same ID stays usable.
_RETIRED_BUNDLED_DIGESTS = {
    "air-quality": "bc23ed108556dffd4ff7e2dff49fc0d99aeff6e2fd7a070907a504a7b54bbca9",
    "bilibili-anime": "516a14ea4e59f58fbe530e07c71e4939ee35b535b250167bda1dbb7ea20cb465",
    "daily-english": "57ff3beb924309a96998bc4307d4cff02f375a2ef5f41c0fd5bd229506bdfc89",
    "fortune": "bed05b61fa883cbc2f5f16c809d8bf046f90704e083b371f6181c4d477821c47",
    "fun-facts": "e480614a71274fff3679447cdbb3d2a4a49fc1377226134db958b4492726ec62",
    "github-trending": "e1d03317cc3f4d5291d30b86f884f73c664039107021ade5472e964423c4cc30",
    "hot-topics": "e81307b66706173bb76cb375e0a0730b1414c036de4d60b1710a6041a892ada8",
    "market-quotes": "608ee7a19cd429af9e94f28098cc0b8462e1c4ce0e7dc78e0ed8614ae2596a1b",
    "meme-maker": "2032e36beb6d855be3aa6552e35b74de50c58173085d442c1822c8f3616a7e30",
    "mini-games": "7714e4025cca6dc81825d2a9056faf3208a0832fa63d9301789af78b9d66b8c1",
    "movie-search": "bdd3de9b95dfe43eb0b7b5264d4f80ad49891a76993882d1ea1d9562811b2d97",
    "parcel-tracker": "41770afc0dec7468323f42f14724eda2b55bf6910777016575bebc88709bbde6",
    "pomodoro": "3d024891ddd16d0b4548d1b8c605b903a0ac4be25a81683d7ec8fc6b609b7c59",
    "short-link": "7aba0040c502209b184616e9d050270ab3409c3ee3bf3aefa4ff875df90958f0",
    "slack-calendar": "f6c5bf742fc50f4ce0888af110ee9eaa8c99aaddb21197bc8df03df092034d85",
    "sports-scores": "a1d29dfc5bc6d3b76182203f877db194769fc36be6020941322ec8b457147070",
    "tetris": "dfca5b11d0377f90d2bfcacd92016451f940eae104518edc89cf7161ef4a185f",
    "travel-inspire": "56ec92b4a906c186e28c286355b99937b16200548f74ae6dad66964c0d0f9ae6",
    "weather": "55634260dae113112c5f8bd596f0a69992c3bb1bf163da504948674d4e70056a",
    "what-to-eat": "c3ec8785319318b170ef9c74d060cd5211d1f07c1bf7e8a9f478fb5937dcb327",
    "wiki-summary": "a196e83db42ee92c27575ca0aaf6cd31e75a33a34e676b9d9df7835847788543",
}


def is_retired_bundle(directory: Path, plugin_id: str) -> bool:
    expected = _RETIRED_BUNDLED_DIGESTS.get(plugin_id)
    if expected is None:
        return False
    try:
        files = [
            (directory / name).read_bytes().replace(b"\r\n", b"\n")
            for name in ("plugin.yaml", "main.py")
        ]
    except OSError:
        # Leave damaged installations to the loader's normal per-plugin error handling.
        return False
    return hashlib.sha256(b"\0".join(files)).hexdigest() == expected


def _read_config(config_path: Path) -> dict[str, Any]:
    """Load ``config.json`` for merging; ``{}`` when absent.

    A corrupt file raises instead of reading as empty: ``seed_bundled_plugins``
    always writes back, so merging into ``{}`` would destroy every other setting
    (issue #730).
    """
    try:
        data = read_json_object(config_path)
    except JsonFileCorruptError as exc:
        raise corrupt_config_error(exc.path, exc.detail) from exc
    return data if data is not None else {}


def _write_config(config_path: Path, data: dict[str, Any]) -> None:
    write_json_atomic(config_path, data)


def _plugin_version(plugin_dir: Path) -> tuple[int, ...]:
    path = plugin_dir / "plugin.yaml"
    if not path.is_file():
        return (0,)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return (0,)
    ver = str((raw or {}).get("version") or "0") if isinstance(raw, dict) else "0"
    parts: list[int] = []
    for bit in ver.split("."):
        try:
            parts.append(int(bit))
        except ValueError:
            parts.append(0)
    return tuple(parts) or (0,)


def seed_bundled_plugins(
    *,
    bundled_root: Path,
    plugins_dir: Path,
    config_path: Path,
) -> list[str]:
    """Upgrade already-installed bundled plugins when the catalog version is newer.

    New plugins are **not** auto-copied. Install them from the plugin marketplace
    (``PluginManager.install_from_market``), which copies from the in-tree
    catalog today and will fetch remote ZIPs later.

    Existing dest dirs are overwritten only when the bundled ``plugin.yaml``
    version is newer (enabled flag is preserved). Does not write config when
    nothing was upgraded.
    """
    if not bundled_root.is_dir():
        return []
    data = _read_config(config_path)
    plugins_cfg = data.get("plugins")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
        data["plugins"] = plugins_cfg

    copied: list[str] = []
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for child in sorted(bundled_root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        if not (child / "plugin.yaml").is_file():
            continue
        plugin_id = child.name
        dest = plugins_dir / plugin_id
        if not dest.exists():
            continue
        if _plugin_version(child) <= _plugin_version(dest):
            continue
        enabled_entry = plugins_cfg.get(plugin_id)
        shutil.rmtree(dest)
        shutil.copytree(child, dest)
        copied.append(plugin_id)
        if isinstance(enabled_entry, dict):
            plugins_cfg[plugin_id] = dict(enabled_entry)

    if not copied:
        return []
    data["plugins"] = plugins_cfg
    _write_config(config_path, data)
    return copied
