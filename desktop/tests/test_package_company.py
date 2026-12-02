"""Targeted offline packaging contract tests; no installers or downloads."""

import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

_spec = importlib.util.spec_from_file_location(
    "package_company", Path(__file__).resolve().parents[1] / "package-company.py"
)
module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(module)


class CompanyPackageTest(unittest.TestCase):
    def test_uninstall_preserves_employee_workspace_files(self):
        script = (
            Path(__file__).resolve().parents[1] / "src/build/windows/nsis/project.nsi"
        ).read_text()
        uninstall = script.split('Section "uninstall"', 1)[1]
        self.assertNotRegex(uninstall, r'(?i)RMDir\s+/r\s+"?\$INSTDIR')
        self.assertIn('Delete "$INSTDIR\\${PRODUCT_EXECUTABLE}"', uninstall)
        self.assertIn('RMDir "$INSTDIR"', uninstall)

    def setUp(self):
        self.release = {
            "octop_version": "1.0.0",
            "source_commit": "fixture",
            "source_dirty": False,
            "device_protocol_version": 2,
            "company_protocol_version": 1,
            "python_source_sha256": "",
        }
        mock = patch.object(module, "release_identity", return_value=self.release)
        mock.start()
        self.addCleanup(mock.stop)

    def payload(self, root: Path, arch: str = "arm64") -> Path:
        source = root / f"darwin-{arch}"
        names = [
            "launch.py",
            "runtime/bin/python3",
            "packages/octop/company_runtime.py",
            "packages/octop/engine/__init__.py",
            "packages/octop/engine/rules/dangerous_shell_commands.yaml",
            "tools/ffmpeg",
            "tools/ffprobe",
        ]
        names += [f"packages/{m}/__init__.py" for m in module.RUNTIME_MODULES]
        arch_magic = 0x100000C if arch == "arm64" else 0x1000007
        for name in names:
            item = source / name
            item.parent.mkdir(parents=True, exist_ok=True)
            if name in ("runtime/bin/python3", "tools/ffmpeg", "tools/ffprobe"):
                item.write_bytes(
                    b"\xcf\xfa\xed\xfe" + arch_magic.to_bytes(4, "little") + b"\0" * 56
                )
            elif name == "packages/octop/engine/__init__.py":
                item.write_text('ENGINE_VERSION = "1.1.0"\n')
            elif name == "packages/octop/engine/rules/dangerous_shell_commands.yaml":
                item.write_text("rules: []\n")
            else:
                item.write_text("company-runtime")
        app_metadata = source / "packages/octop-1.0.0.dist-info/METADATA"
        app_metadata.parent.mkdir()
        app_metadata.write_text("Version: 1.0.0\n")
        names.append(app_metadata.relative_to(source).as_posix())
        self.release["python_source_sha256"] = module.python_source_digest(
            source / "packages/octop"
        )
        (source / "company-runtime-build.json").write_text(
            json.dumps(
                {
                    "platform": "darwin",
                    "arch": arch,
                    "protocol_version": 1,
                    "engine_version": "1.1.0",
                    "octop_version": "1.0.0",
                    "smoke_test_passed": True,
                    "file_hashes": {
                        name: hashlib.sha256((source / name).read_bytes()).hexdigest()
                        for name in names
                    },
                }
            )
        )
        return source

    def test_manifest_freezes_all_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            archive = module.package_runtime(source, root / "payload.zip", "darwin", "arm64")
            with zipfile.ZipFile(archive) as bundle:
                manifest = json.loads(
                    bundle.read("Octop-company-darwin-arm64/company-runtime-manifest.json")
                )
                self.assertEqual(manifest["arch"], "arm64")
                self.assertEqual(manifest["octop_version"], "1.0.0")
                self.assertEqual(manifest["engine_version"], "1.1.0")
                self.assertEqual(manifest["device_protocol_version"], 2)
                for name, digest in manifest["files"].items():
                    self.assertEqual(
                        hashlib.sha256(
                            bundle.read("Octop-company-darwin-arm64/" + name)
                        ).hexdigest(),
                        digest,
                    )

    def test_repack_is_identical_after_timestamp_and_permission_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            python = source / "runtime/bin/python3"
            python.chmod(0o755)
            first = module.package_runtime(source, root / "first.zip", "darwin", "arm64")
            for item in source.rglob("*"):
                if item.is_file():
                    info = item.stat()
                    os.utime(item, (info.st_atime + 60, info.st_mtime + 60))
            (source / "launch.py").chmod(0o600)
            python.chmod(0o700)
            second = module.package_runtime(source, root / "second.zip", "darwin", "arm64")
            self.assertEqual(first.read_bytes(), second.read_bytes())
            with zipfile.ZipFile(second) as bundle:
                for entry in bundle.infolist():
                    self.assertEqual(entry.date_time, (1980, 1, 1, 0, 0, 0))
                executable = bundle.getinfo("Octop-company-darwin-arm64/runtime/bin/python3")
                self.assertEqual((executable.external_attr >> 16) & 0o777, 0o755)
                entry = bundle.getinfo("Octop-company-darwin-arm64/launch.py")
                self.assertEqual((entry.external_attr >> 16) & 0o777, 0o644)

    def test_missing_tools_and_wrong_arch_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            with self.assertRaisesRegex(ValueError, "different platform"):
                module.package_runtime(source, root / "bad.zip", "darwin", "amd64")
            (source / "tools/ffmpeg").unlink()
            with self.assertRaisesRegex(ValueError, "Missing offline runtime dependency"):
                module.package_runtime(source, root / "bad.zip", "darwin", "arm64")

    def test_changes_after_smoke_test_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            (source / "packages/octop/company_runtime.py").write_text("modified source")
            with self.assertRaisesRegex(ValueError, "differs from"):
                module.package_runtime(source, root / "bad.zip", "darwin", "arm64")

    def test_guard_rules_yaml_missing_or_modified_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            yaml_path = source / "packages/octop/engine/rules/dangerous_shell_commands.yaml"
            yaml_path.write_text("rules:\n  - id: tampered\n")
            with self.assertRaisesRegex(ValueError, "differs from"):
                module.package_runtime(source, root / "bad.zip", "darwin", "arm64")
            yaml_path.unlink()
            self.release["python_source_sha256"] = module.python_source_digest(
                source / "packages/octop"
            )
            with self.assertRaisesRegex(ValueError, "Missing offline runtime dependency"):
                module.package_runtime(source, root / "bad2.zip", "darwin", "arm64")

    def test_unverified_payload_is_marked_unverified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            (source / "company-runtime-build.json").unlink()
            archive = module.package_runtime(source, root / "untested.zip", "darwin", "arm64")
            with zipfile.ZipFile(archive) as bundle:
                manifest = json.loads(
                    bundle.read("Octop-company-darwin-arm64/company-runtime-manifest.json")
                )
                self.assertFalse(manifest["target_smoke_verified"])

    def test_old_application_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.payload(root)
            next((source / "packages").glob("octop-*.dist-info/METADATA")).write_text(
                "Version: 0.0.1\n"
            )
            with self.assertRaisesRegex(ValueError, "version must match"):
                module.package_runtime(source, root / "bad.zip", "darwin", "arm64")

    def test_single_arch_dmg_excludes_other_arch_payload(self):
        import plistlib

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage = root / "stage"
            build = root / "build"
            output = root / "out"
            (build / "darwin").mkdir(parents=True)
            (build / "darwin/Info.plist").write_bytes(plistlib.dumps({"CFBundleName": "Octop"}))
            (build / "darwin/icons.icns").write_bytes(b"icns")
            stage.mkdir()
            output.mkdir()
            (stage / "Octop-arm64").write_bytes(b"arm64-bin")
            (stage / "Octop-amd64").write_bytes(b"amd64-bin")
            p_arm = stage / "Octop-darwin-arm64.zip"
            p_amd = stage / "Octop-darwin-amd64.zip"
            p_arm.write_bytes(b"arm64-zip")
            p_amd.write_bytes(b"amd64-zip")
            commands = []

            def fake_run(*args, cwd=None, env=None):
                commands.append([str(a) for a in args])

            with patch.object(module, "run", side_effect=fake_run):
                dmg = module.build_macos_dmg(
                    stage=stage,
                    source=stage,
                    build=build,
                    output=output,
                    version="1.1.0b1",
                    arches=("arm64",),
                    dmg_label="arm64",
                    payloads={("darwin", "arm64"): p_arm, ("darwin", "amd64"): p_amd},
                    legacy_shell_only=False,
                    sign_identity=None,
                )
            self.assertEqual(dmg.name, "Octop-company-macos-arm64-1.1.0b1.dmg")
            res = stage / "dmg-arm64/Octop.app/Contents/Resources"
            self.assertTrue((res / "Octop-darwin-arm64.zip").is_file())
            self.assertFalse((res / "Octop-darwin-amd64.zip").exists())
            self.assertFalse(any("lipo" in cmd[0] for cmd in commands))


if __name__ == "__main__":
    unittest.main()
