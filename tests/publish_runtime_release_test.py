import importlib.util
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load_cli():
    spec = importlib.util.spec_from_file_location("publish_runtime_release", REPO / "scripts/publish-runtime-release.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class PublishRuntimeReleaseTests(unittest.TestCase):
    def test_classify_changed_files_accepts_python_and_deploy_scripts_rejects_server_ts(self):
        cli = _load_cli()
        manifest = {
            "pythonSources": {"adapters/astrbot/behavior.py": "a" * 64},
            "runtimeScripts": {
                "scripts/worker-update.mjs": "b" * 64,
                "scripts/production-start.mjs": "c" * 64,
            },
        }
        py, dep, ign, bad = cli.classify_changed_files(
            [
                "adapters/astrbot/behavior.py",
                "adapters/astrbot/new_helper.py",
                "scripts/worker-update.mjs",
                "scripts/publish-runtime-release.py",
                "tests/foo_test.py",
                "docs/note.md",
                "apps/control-api/src/app.ts",
                "scripts/production-start.mjs",
            ],
            manifest,
        )
        self.assertEqual(py, ["adapters/astrbot/behavior.py", "adapters/astrbot/new_helper.py"])
        self.assertEqual(dep, ["scripts/worker-update.mjs"])
        self.assertEqual(ign, ["docs/note.md", "scripts/publish-runtime-release.py", "tests/foo_test.py"])
        self.assertEqual(bad, ["apps/control-api/src/app.ts", "scripts/production-start.mjs"])

    def test_build_delta_bundle_generates_verified_manifest_and_archive(self):
        cli = _load_cli()
        head = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()
        prev = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD~1"], text=True).strip()
        old_manifest = {
            "builtAt": "2026-12-24T00:00:00.000000Z",
            "gitCommit": prev,
            "gitDirty": False,
            "sourceHashes": {},
            "pythonSources": {
                "adapters/astrbot/core_note.py": "0" * 64,
            },
            "runtimeScripts": {
                "scripts/worker-update.mjs": "1" * 64,
            },
            "contracts": {},
            "migrations": {},
            "artifactHashes": {"dist-server/apps/control-api/src/main.js": "2" * 64},
        }
        old_bytes = json.dumps(old_manifest).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "pkg"
            summary = cli.build_delta_bundle(
                repo=REPO,
                out_dir=out_dir,
                old_manifest_bytes=old_bytes,
                target_commit=head,
                python_files=["adapters/astrbot/core_note.py"],
                deploy_scripts=["scripts/worker-update.mjs"],
                task_name="FishBot-Test-Task",
                config_path="C:/FishBotPredeploy20261112/mobile-private-config.json",
            )
            self.assertEqual(summary["commit"], head)
            self.assertEqual(summary["changedFiles"], 3)
            spec = json.loads((out_dir / "release.json").read_text("utf-8"))
            self.assertEqual(spec["commit"], head)
            self.assertEqual(spec["previousCommit"], prev)
            self.assertEqual(spec["oldManifestSha256"], cli.sha256_bytes(old_bytes))
            with zipfile.ZipFile(out_dir / "release.zip") as zf:
                names = set(zf.namelist())
                self.assertEqual(
                    names,
                    {"adapters/astrbot/core_note.py", "scripts/worker-update.mjs", "dist-server/build.json"},
                )
                next_manifest = json.loads(zf.read("dist-server/build.json").decode("utf-8"))
                self.assertEqual(next_manifest["gitCommit"], head)
                self.assertFalse(next_manifest["gitDirty"])
                self.assertEqual(next_manifest["artifactHashes"], old_manifest["artifactHashes"])
                self.assertEqual(
                    next_manifest["pythonSources"]["adapters/astrbot/core_note.py"],
                    spec["files"]["adapters/astrbot/core_note.py"],
                )
                self.assertEqual(
                    next_manifest["runtimeScripts"]["scripts/worker-update.mjs"],
                    spec["files"]["scripts/worker-update.mjs"],
                )
            for script in ("stage.py", "verify-stage.mjs", "operator.mjs", "start.py", "close-release.py"):
                self.assertTrue((out_dir / script).is_file(), script)


if __name__ == "__main__":
    unittest.main()
