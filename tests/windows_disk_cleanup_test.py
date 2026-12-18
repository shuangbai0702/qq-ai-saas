"""Exercise the production maintenance entry point with isolated Windows profiles."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/windows-fishbot-disk-cleanup.ps1"


@unittest.skipUnless(os.name == "nt", "Windows PowerShell maintenance")
class DiskCleanupTest(unittest.TestCase):
    def test_retention_and_repeat_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = time.time() - 10 * 86400

            def write(path, data=b"log", stamp=old):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                os.utime(path, (stamp, stamp))
                return path

            config = {k: str(root / k) for k in (
                "sourceRoot", "stateRoot", "postgresData", "postgresBin", "node", "python")}
            config["dataRoot"] = str(root / "runtime")
            write(root / "mobile-private-config.json", json.dumps(config).encode())
            write(root / "sourceRoot/dist-server/build.json", json.dumps({"gitCommit": "a"*40}).encode())
            bot = root / "runtime/bots" / str(uuid.uuid4())
            logs = bot / "qq/profile/12345678/nt_qq/nt_data/log"
            pre = bot / "llbot/qq/profile/nt_qq/global/nt_data/Log/log"
            obsolete = [write(logs / "qq-log_2026-01-01-01_1.qqxlog"),
                        write(pre / "prelogin-log_2026-01-01-01.qqxlog")]
            busy = write(logs / "qq-log_2026-01-01-02.qqxlog")
            keep = [write(logs / "qq-log_2026-01-02-01.qqxlog", stamp=time.time()),
                    write(logs / "qq-log_2026-01-02-02.qqxlog", stamp=time.time()),
                    write(pre / "prelogin-log_2026-01-02-01.qqxlog", stamp=old+60),
                    write(logs / "unrelated.qqxlog"), write(logs / "session.db"),
                    write(bot / "behavior.sqlite"), busy]
            outside = root / "outside"
            keep.extend([write(outside / f"qq-log_2026-01-03-0{i}.qqxlog", stamp=old+i)
                         for i in range(2)])
            link = logs.parents[3] / "87654321/nt_qq/nt_data/log"
            link.parent.mkdir(parents=True)
            subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                            "$ErrorActionPreference='Stop'; New-Item -ItemType Junction "
                            "-Path $env:TEST_LINK -Target $env:TEST_OUTSIDE | Out-Null"],
                           env=dict(os.environ, TEST_LINK=str(link), TEST_OUTSIDE=str(outside)),
                           check=True, timeout=15)
            for i in range(-2,7):
                folder = root / "control" / (f"adhoc{i}" if i < 0 else f"test-release-2026110{i+1}-r2")
                commit = f"{i+3:040x}" if i != 1 else "a" * 40
                archive = write(folder / "release.zip", b"zip")
                write(folder / "release.json", json.dumps({
                    "commit": commit, "archiveSha256": hashlib.sha256(b"zip").hexdigest()
                }).encode())
                write(folder / "result.json", json.dumps({
                    "commit": commit, "ok": i != 2, "proof": {"runtimeApplied": True}
                }).encode(), old+i)
                if i == 3:
                    write(archive, b"changed")
                backup = write(folder / "before-code/app.js")
                os.utime(backup.parent, (old, old))
                if i == 0:
                    oldest_backup = backup
                else:
                    keep.append(backup)
                os.utime(folder, (old, old))
                (obsolete if i in (-1,0) else keep).append(archive)

            def run(apply):
                command = r"""
$ErrorActionPreference = 'Stop'
function Get-CimInstance {}
function Get-ScheduledTask {
    [pscustomobject]@{Actions=@([pscustomobject]@{WorkingDirectory="$env:TEST_ROOT\control\adhoc-2"})}
}
$lock = [IO.File]::Open($env:TEST_BUSY,'Open','ReadWrite','None')
try {
    & $env:TEST_SCRIPT -DeploymentRoot $env:TEST_ROOT -MigrationRoot "$env:TEST_ROOT\absent" -Apply:($env:TEST_APPLY -eq '1')
} finally { $lock.Dispose() }
"""
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                    env=dict(os.environ, TEST_ROOT=str(root), TEST_SCRIPT=str(SCRIPT),
                             TEST_BUSY=str(busy), TEST_APPLY=str(int(apply))),
                    capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return json.loads(result.stdout)

            preview = run(False)
            self.assertEqual(preview["EligibleBytes"], 12)
            self.assertEqual(preview["ReleaseArchiveEligibleBytes"], 6)
            self.assertEqual(preview["ProtocolLogEligibleBytes"], 6)
            self.assertEqual(preview["BusyFiles"], 1)
            self.assertEqual(preview["ArchiveMismatches"], 1)
            self.assertEqual(preview["Failed"], 0)
            self.assertTrue(all(p.exists() for p in obsolete + keep))
            applied = run(True)
            self.assertEqual(applied["RemovedFileBytes"], 12)
            self.assertFalse(any(p.exists() for p in obsolete))
            self.assertEqual(applied["Failed"], 0)
            self.assertEqual(oldest_backup.exists(), applied["TargetMet"])
            self.assertEqual(run(True)["Removed"], 0)
            self.assertTrue(all(p.exists() for p in keep))


if __name__ == "__main__":
    unittest.main()
