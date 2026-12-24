#!/usr/bin/env python3
"""Automated operator CLI for zero-QQ-restart FishBot runtime releases & ops.

Subcommands:
  release   Build a verified Python/deploy-script delta from committed Git blobs,
            upload & stage on the remote Windows host, run operateRuntimeRelease
            under SYSTEM (preserving all QQ processes), poll progress/result, and
            clean up the one-time scheduled task automatically.
  compress  Record PG audit_events and trigger admin_force_compress for a bot,
            polling until physical Journal retirement completes.
  health    Inspect public HTTPS entry, Control API, Node Agent heartbeat,
            Shared AI Worker readiness/commit, and all online QQ bot protocols.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "mobile-cloud"
DEFAULT_CONFIG = "C:/FishBotPredeploy20261112/mobile-private-config.json"
ALLOWED_DEPLOY_SCRIPTS = frozenset({
    "scripts/runtime-release.mjs",
    "scripts/worker-update.mjs",
    "scripts/prepare-ai-stop.mjs",
    "scripts/verify-production.mjs",
})
IGNORED_NON_RUNTIME_PREFIXES = (
    "tests/",
    "docs/",
    ".github/",
)
IGNORED_NON_RUNTIME_FILES = frozenset({
    "AGENTS.md",
    "README.md",
    "scripts/publish-runtime-release.py",
})


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def run_local(cmd: list[str], *, cwd: Path = REPO_ROOT, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=check)


def run_local_bytes(cmd: list[str], *, cwd: Path = REPO_ROOT) -> bytes:
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, check=True)
    return res.stdout


def ssh_powershell(host: str, script: str, *, timeout: int = 30) -> str:
    res = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=15", host, "powershell -NoProfile -Command -"],
        input=script.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"SSH PowerShell failed ({res.returncode}): {err}")
    return res.stdout.decode("utf-8", "replace")


def ssh_python(host: str, remote_python: str, code: str, *, timeout: int = 40) -> str:
    res = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=15", host, f"& '{remote_python}' -X utf8 -"],
        input=code.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"SSH Python failed ({res.returncode}): {err}")
    return res.stdout.decode("utf-8", "replace")


def fetch_remote_profile(host: str, config_path: str) -> dict:
    raw = ssh_powershell(host, f"Get-Content '{config_path}' -Raw", timeout=20).strip()
    if not raw:
        raise RuntimeError(f"Empty remote config at {config_path}")
    return json.loads(raw.lstrip("\ufeff"))


def fetch_remote_manifest(host: str, source_root: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "build.json"
        remote_posix = source_root.replace("\\", "/").rstrip("/") + "/dist-server/build.json"
        res = subprocess.run(
            ["scp", "-o", "ConnectTimeout=15", f"{host}:{remote_posix}", str(local)],
            capture_output=True,
            timeout=30,
        )
        if res.returncode != 0:
            raise RuntimeError(f"SCP build.json failed: {res.stderr.decode('utf-8', 'replace').strip()}")
        return local.read_bytes()


def classify_changed_files(changed_files: list[str], old_manifest: dict) -> tuple[list[str], list[str], list[str], list[str]]:
    """Classify git-changed paths into (python_files, deploy_scripts, ignored, unsupported)."""
    py_sources = set(old_manifest.get("pythonSources", {}).keys())
    runtime_scripts = set(old_manifest.get("runtimeScripts", {}).keys())
    python_files: list[str] = []
    deploy_scripts: list[str] = []
    ignored: list[str] = []
    unsupported: list[str] = []
    for raw in sorted(set(changed_files)):
        rel = raw.replace("\\", "/").strip()
        if not rel:
            continue
        if rel in py_sources or (rel.startswith("adapters/astrbot/") and rel.endswith(".py")):
            python_files.append(rel)
        elif rel in ALLOWED_DEPLOY_SCRIPTS and rel in runtime_scripts:
            deploy_scripts.append(rel)
        elif rel in IGNORED_NON_RUNTIME_FILES or any(rel.startswith(p) for p in IGNORED_NON_RUNTIME_PREFIXES):
            ignored.append(rel)
        else:
            unsupported.append(rel)
    return python_files, deploy_scripts, ignored, unsupported


def build_delta_bundle(
    *,
    repo: Path,
    out_dir: Path,
    old_manifest_bytes: bytes,
    target_commit: str,
    python_files: list[str],
    deploy_scripts: list[str],
    task_name: str,
    config_path: str,
    note: str = "",
) -> dict:
    """Build deterministic release.zip, release.json, and host operator scripts."""
    old_manifest_sha = sha256_bytes(old_manifest_bytes)
    old_manifest = json.loads(old_manifest_bytes.decode("utf-8-sig"))
    prev_commit = old_manifest["gitCommit"]
    if old_manifest.get("gitDirty"):
        raise ValueError("Live production manifest reports gitDirty=true; inspect before releasing")

    release_paths = sorted(set(python_files) | set(deploy_scripts))
    if not release_paths:
        raise ValueError("No runtime Python or deploy-script files changed between commits")

    blobs: dict[str, bytes] = {}
    for rel in release_paths:
        blobs[rel] = run_local_bytes(["git", "show", f"{target_commit}:{rel}"], cwd=repo)

    new_manifest = json.loads(json.dumps(old_manifest))
    new_manifest["builtAt"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    new_manifest["gitCommit"] = target_commit
    new_manifest["gitDirty"] = False
    for rel in python_files:
        new_manifest.setdefault("pythonSources", {})[rel] = sha256_bytes(blobs[rel])
    for rel in deploy_scripts:
        new_manifest.setdefault("runtimeScripts", {})[rel] = sha256_bytes(blobs[rel])
    components = []
    if python_files:
        components.append("astrbot")
    if deploy_scripts:
        components.append("deploy-scripts")
    new_manifest["note"] = note or (
        f"Automated runtime delta from committed blobs ({prev_commit[:7]}..{target_commit[:7]}). "
        "Existing verified Node and web artifacts unchanged."
    )
    new_manifest["componentRelease"] = {
        "baselineCommit": prev_commit,
        "changedFiles": release_paths,
        "components": components,
    }
    blobs["dist-server/build.json"] = (json.dumps(new_manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / "release.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(blobs):
            zi = zipfile.ZipInfo(rel, date_time=(2026, 12, 24, 12, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, blobs[rel])

    archive_sha = sha256_bytes(zip_path.read_bytes())
    files_map = {rel: sha256_bytes(raw) for rel, raw in sorted(blobs.items())}
    verify_files: dict[str, str] = {}
    for field in ("sourceHashes", "pythonSources", "runtimeScripts", "contracts", "migrations", "artifactHashes"):
        verify_files.update(new_manifest.get(field, {}))
    verify_files["dist-server/build.json"] = files_map["dist-server/build.json"]

    spec = {
        "commit": target_commit,
        "previousCommit": prev_commit,
        "oldManifestSha256": old_manifest_sha,
        "archiveSha256": archive_sha,
        "files": files_map,
        "retired": [],
        "verifyFiles": verify_files,
    }
    (out_dir / "release.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    (out_dir / "stage.py").write_text(
        f"""from pathlib import Path
import hashlib, json, zipfile, subprocess
folder = Path(__file__).resolve().parent
cfg = json.loads(Path({config_path!r}).read_text('utf-8-sig'))
root = Path(cfg['sourceRoot']).resolve()
spec = json.loads((folder / 'release.json').read_text('utf-8-sig'))
sha = lambda raw: hashlib.sha256(raw).hexdigest()
def target(b, name):
    assert name and '\\\\' not in name and '..' not in name.split('/')
    file = (b / name).resolve(); assert file.is_relative_to(b.resolve()); return file
manifest = root / 'dist-server/build.json'
old = json.loads(manifest.read_text('utf-8-sig'))
assert sha(manifest.read_bytes()) == spec['oldManifestSha256'], 'Production manifest changed'
assert old['gitCommit'] == spec['previousCommit'] and not old['gitDirty']
assert sha((folder / 'release.zip').read_bytes()) == spec['archiveSha256'], 'Archive mismatch'
old_files = {{n: h for k in ['sourceHashes', 'pythonSources', 'runtimeScripts', 'contracts', 'migrations', 'artifactHashes'] for n, h in old.get(k, {{}}).items()}}
for name, digest in old_files.items():
    assert sha(target(root, name).read_bytes()) == digest, 'Old release drift: ' + name
with zipfile.ZipFile(folder / 'release.zip') as archive:
    assert set(archive.namelist()) == set(spec['files'])
    staged = folder / 'staged'; staged.mkdir(exist_ok=False)
    for name, digest in spec['files'].items():
        raw = archive.read(name); assert sha(raw) == digest
        file = target(staged, name); file.parent.mkdir(parents=True, exist_ok=True); file.write_bytes(raw)
expected = {{name: sha(target(root, name).read_bytes()) if target(root, name).is_file() else None for name in set(spec['files']) | set(spec['retired'])}}
(folder / 'expected-before.json').write_text(json.dumps(expected, indent=2), encoding='utf-8')
for name in ('scripts/runtime-release.mjs', 'scripts/worker-update.mjs', 'scripts/prepare-ai-stop.mjs', 'scripts/verify-production.mjs'):
    dest = target(staged, name)
    if name in spec['files']:
        assert sha(dest.read_bytes()) == spec['files'][name]
    else:
        raw = target(root, name).read_bytes()
        assert sha(raw) == spec['verifyFiles'][name] == old_files[name]
        dest.parent.mkdir(parents=True, exist_ok=True); dest.write_bytes(raw)
result = subprocess.run([cfg['node'], str(folder / 'verify-stage.mjs')], cwd=root, capture_output=True, timeout=40)
assert result.returncode == 0, result.stderr.decode('utf-8', 'replace')[-1800:]
print(result.stdout.decode('utf-8').strip())
""",
        encoding="utf-8",
    )

    (out_dir / "verify-stage.mjs").write_text(
        f"""import fs from 'node:fs/promises';
import path from 'node:path';
import assert from 'node:assert/strict';
import {{fileURLToPath, pathToFileURL}} from 'node:url';
const dir = path.dirname(fileURLToPath(import.meta.url));
const profile = JSON.parse(await fs.readFile({config_path!r}, 'utf8'));
const {{checkRuntimeRelease}} = await import(pathToFileURL(dir + '/staged/scripts/runtime-release.mjs'));
const checked = await checkRuntimeRelease(profile, dir);
assert.equal(checked.spec.commit, '{target_commit}');
console.log(JSON.stringify({{ok: true, commit: checked.spec.commit, alreadyApplied: checked.alreadyApplied, files: Object.keys(checked.spec.files).length, verifiedFiles: Object.keys(checked.spec.verifyFiles).length}}));
""",
        encoding="utf-8",
    )

    (out_dir / "operator.mjs").write_text(
        f"""import fs from 'node:fs/promises';
import path from 'node:path';
import assert from 'node:assert/strict';
import {{fileURLToPath, pathToFileURL}} from 'node:url';
const dir = path.dirname(fileURLToPath(import.meta.url));
try {{
  const profile = JSON.parse(await fs.readFile({config_path!r}, 'utf8'));
  const expected = JSON.parse(await fs.readFile(dir + '/expected-agent.json', 'utf8'));
  const record = JSON.parse(await fs.readFile(path.join(profile.stateRoot, 'services/agent.process.json'), 'utf8'));
  assert.deepEqual([record.pid, record.created], [expected.pid, expected.created]);
  const {{operateRuntimeRelease}} = await import(pathToFileURL(dir + '/staged/scripts/runtime-release.mjs'));
  const result = await operateRuntimeRelease(profile, dir);
  assert.equal(result.ok, true);
  assert.equal(result.commit, '{target_commit}');
  console.log(JSON.stringify(result));
}} catch (error) {{
  await fs.writeFile(dir + '/failure.json', JSON.stringify({{at: Date.now(), error: String(error.stack || error)}}));
  process.exitCode = 1;
}}
""",
        encoding="utf-8",
    )

    (out_dir / "start.py").write_text(
        f"""from pathlib import Path
import base64, json, subprocess
folder = Path(__file__).resolve().parent
cfg = json.loads(Path({config_path!r}).read_text('utf-8-sig'))
name = {task_name!r}
assert not (folder / 'result.json').exists(), 'Inspect durable result before retry'
record = json.loads((Path(cfg['stateRoot']) / 'services/agent.process.json').read_text('utf-8-sig'))
(folder / 'expected-agent.json').write_text(json.dumps({{'pid': record['pid'], 'created': record['created']}}), encoding='utf-8')
code = \"\"\"$ProgressPreference='SilentlyContinue';$ErrorActionPreference='Stop'
if(Get-ScheduledTask -TaskName 'TASK' -ErrorAction SilentlyContinue){{throw 'Release task already exists'}}
$action=New-ScheduledTaskAction -Execute 'NODE' -Argument '"FOLDER/operator.mjs"' -WorkingDirectory 'ROOT'
$principal=New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings=New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew -Hidden
Register-ScheduledTask -TaskName 'TASK' -Action $action -Principal $principal -Settings $settings|Out-Null
Start-ScheduledTask -TaskName 'TASK'
\"\"\".replace('TASK', name).replace('NODE', cfg['node']).replace('FOLDER', folder.as_posix()).replace('ROOT', cfg['sourceRoot'])
result = subprocess.run(['powershell.exe', '-NoProfile', '-EncodedCommand', base64.b64encode(code.encode('utf-16le')).decode()], capture_output=True, timeout=20)
assert result.returncode == 0, result.stderr.decode('utf-8', 'replace')[-1800:]
print(json.dumps({{'started': True, 'task': name}}))
""",
        encoding="utf-8",
    )

    (out_dir / "close-release.py").write_text(
        f"""from pathlib import Path
import subprocess, json, os
t = Path(__file__).resolve().parent
r = json.loads((t / 'result.json').read_text('utf-8-sig'))
assert r['ok'] and r['proof']['runtimeApplied'] and r['commit'] == '{target_commit}'
cmd = \"\"\"$ErrorActionPreference='Stop'
$name={task_name!r}
$task=Get-ScheduledTask -TaskName $name
$info=Get-ScheduledTaskInfo -TaskName $name
if($task.State -ne 'Ready' -or $info.LastTaskResult -ne 0 -or $task.Triggers.Count -gt 0 -or $task.Actions.Count -ne 1 -or $task.Actions[0].Arguments.Trim('"') -ne $env:EXPECTED_OPERATOR){{throw 'Unexpected one-time release task'}}
Unregister-ScheduledTask -TaskName $name -Confirm:$false
\"\"\"
subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', cmd], env=dict(os.environ, EXPECTED_OPERATOR=(t / 'operator.mjs').as_posix()), check=True)
print(json.dumps({{'oneTimeReleaseTaskClosed': True}}))
""",
        encoding="utf-8",
    )

    return {
        "commit": target_commit,
        "previousCommit": prev_commit,
        "oldManifestSha256": old_manifest_sha,
        "archiveSha256": archive_sha,
        "changedFiles": len(files_map),
        "verifyFiles": len(verify_files),
        "pythonFiles": python_files,
        "deployScripts": deploy_scripts,
    }


def cmd_release(args: argparse.Namespace) -> int:
    status = run_local(["git", "status", "--porcelain"]).stdout.strip()
    if status:
        print(json.dumps({"ok": False, "error": "Working tree is dirty; commit changes before releasing", "dirty": status.splitlines()[:10]}, ensure_ascii=False, indent=2))
        return 2

    target_commit = run_local(["git", "rev-parse", "--verify", f"{args.commit}^{{commit}}"]).stdout.strip()
    if not re.fullmatch(r"[a-f0-9]{40}", target_commit):
        raise RuntimeError(f"Invalid target commit: {target_commit}")

    profile = fetch_remote_profile(args.host, args.config)
    remote_python = profile["python"]
    state_root = profile["stateRoot"]
    old_manifest_bytes = fetch_remote_manifest(args.host, profile["sourceRoot"])
    old_manifest = json.loads(old_manifest_bytes.decode("utf-8-sig"))
    live_commit = old_manifest["gitCommit"]

    if live_commit == target_commit:
        print(json.dumps({"ok": True, "alreadyApplied": True, "commit": target_commit}, ensure_ascii=False, indent=2))
        return 0

    diff_out = run_local(["git", "diff", "--name-only", f"{live_commit}..{target_commit}"]).stdout
    changed = [line.strip() for line in diff_out.splitlines() if line.strip()]
    python_files, deploy_scripts, ignored, unsupported = classify_changed_files(changed, old_manifest)
    if unsupported:
        print(json.dumps({
            "ok": False,
            "error": "Non-Python/non-deploy-script files changed; full build release required",
            "liveCommit": live_commit,
            "targetCommit": target_commit,
            "unsupportedFiles": unsupported,
        }, ensure_ascii=False, indent=2))
        return 3
    if not python_files and not deploy_scripts:
        print(json.dumps({
            "ok": True,
            "noRuntimeChanges": True,
            "liveCommit": live_commit,
            "targetCommit": target_commit,
            "ignoredFiles": ignored,
        }, ensure_ascii=False, indent=2))
        return 0

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    folder_name = f"auto-release-{target_commit[:7]}-{stamp}"
    task_name = f"FishBot-AutoRelease-{target_commit[:7]}-{stamp}"
    remote_dir_posix = state_root.replace("\\", "/").rstrip("/") + "/" + folder_name
    remote_dir_win = remote_dir_posix.replace("/", "\\")

    with tempfile.TemporaryDirectory() as tmp:
        pkg_dir = Path(tmp) / "pkg"
        summary = build_delta_bundle(
            repo=REPO_ROOT,
            out_dir=pkg_dir,
            old_manifest_bytes=old_manifest_bytes,
            target_commit=target_commit,
            python_files=python_files,
            deploy_scripts=deploy_scripts,
            task_name=task_name,
            config_path=args.config,
        )
        print(f"[build] delta {live_commit[:7]}..{target_commit[:7]}: {len(python_files)} py + {len(deploy_scripts)} deploy scripts (ignored {len(ignored)} non-runtime)", flush=True)

        ssh_powershell(args.host, f"New-Item -ItemType Directory -Force -Path '{remote_dir_win}' | Out-Null", timeout=20)
        files_to_copy = [str(p) for p in sorted(pkg_dir.iterdir()) if p.is_file()]
        scp_res = subprocess.run(
            ["scp", "-o", "ConnectTimeout=15", *files_to_copy, f"{args.host}:{remote_dir_posix}/"],
            capture_output=True,
            timeout=60,
        )
        if scp_res.returncode != 0:
            raise RuntimeError(f"SCP upload failed: {scp_res.stderr.decode('utf-8', 'replace').strip()}")

        stage_out = ssh_powershell(args.host, f"& '{remote_python}' '{remote_dir_win}\\stage.py'", timeout=60).strip()
        print(f"[stage] {stage_out}", flush=True)
        if args.dry_run:
            print(json.dumps({"ok": True, "dryRun": True, "remoteDir": remote_dir_win, **summary}, ensure_ascii=False, indent=2))
            return 0

        start_out = ssh_powershell(args.host, f"& '{remote_python}' '{remote_dir_win}\\start.py'", timeout=30).strip()
        print(f"[start] {start_out}", flush=True)

        poll_code = f"""import json
from pathlib import Path
d = Path({remote_dir_posix!r})
out = {{}}
for k in ('result', 'failure', 'progress'):
    p = d / (k + '.json')
    if p.is_file():
        try: out[k] = json.loads(p.read_text('utf-8-sig'))
        except Exception: pass
print(json.dumps(out, ensure_ascii=False))
"""
        deadline = time.time() + args.timeout
        last_phase = None
        result = None
        while time.time() < deadline:
            time.sleep(3)
            snap = json.loads(ssh_python(args.host, remote_python, poll_code, timeout=20).strip() or "{}")
            prog = snap.get("progress") or {}
            phase_sig = (prog.get("phase"), prog.get("waitingFor"), tuple(prog.get("blockers") or []))
            if prog and phase_sig != last_phase:
                last_phase = phase_sig
                print(f"[progress] {json.dumps(prog, ensure_ascii=False)}", flush=True)
            if "result" in snap:
                result = snap["result"]
                break
            if "failure" in snap:
                result = {"ok": False, "error": snap["failure"].get("error")}
                break

        if result and result.get("ok"):
            close_out = ssh_powershell(args.host, f"& '{remote_python}' '{remote_dir_win}\\close-release.py'", timeout=30).strip()
            print(f"[close] {close_out}", flush=True)
            print(json.dumps({"ok": True, "remoteDir": remote_dir_win, "result": result}, ensure_ascii=False, indent=2))
            return 0

        # Auto-clean failed one-time scheduled task so future retries never collide.
        ssh_powershell(
            args.host,
            f"Unregister-ScheduledTask -TaskName '{task_name}' -Confirm:$false -ErrorAction SilentlyContinue",
            timeout=20,
        )
        print(json.dumps({
            "ok": False,
            "remoteDir": remote_dir_win,
            "taskCleaned": True,
            "result": result or {"error": "Timed out polling release receipt"},
        }, ensure_ascii=False, indent=2))
        return 1


def cmd_compress(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", args.bot_id):
        raise ValueError(f"Invalid bot UUID: {args.bot_id}")
    profile = fetch_remote_profile(args.host, args.config)
    remote_python = profile["python"]
    code = f"""import json, sqlite3, subprocess, sys, time, urllib.request, uuid
from pathlib import Path

cfg = json.loads(Path({args.config!r}).read_text('utf-8-sig'))
sys.path.insert(0, str(Path(cfg['sourceRoot']) / 'adapters/astrbot'))
import journal_storage

bot = {args.bot_id!r}
allow_partial = {not args.no_partial!r}
reason = {args.reason!r}
data_root = Path(cfg['dataRoot'])
bot_dir = data_root / 'bots' / bot

pg_js = r'''const fs=require('fs'),{{createRequire}}=require('module'),{{pathToFileURL}}=require('url');(async()=>{{
const c=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));Object.assign(process.env,c.environment);
const rq=createRequire(c.sourceRoot+'/package.json'),{{Client}}=rq('pg'),{{configuredDatabaseUrl}}=await import(pathToFileURL(c.sourceRoot+'/dist-server/packages/database/index.js'));
const db=new Client({{connectionString:await configuredDatabaseUrl()}});await db.connect();try{{
 const payload=JSON.parse(process.argv[3]);
 const [bot]=(await db.query('SELECT id,tenant_id,expected_uin,desired_state,group_id FROM bots WHERE id=$1 AND deleted_at IS NULL',[process.argv[2]])).rows;
 if(!bot||bot.desired_state!=='running'||!bot.group_id)throw Error('Bot not running in shared group');
 await db.query("INSERT INTO audit_events(tenant_id,event,bot_id,detail) VALUES($1,'admin.memory.force_compress',$2,$3)",[bot.tenant_id,bot.id,JSON.stringify({{...payload,source:'publish_runtime_release_cli',authorization:process.argv[4],qqSend:false}})]);
 process.stdout.write(JSON.stringify({{groupId:bot.group_id,uin:bot.expected_uin}}));
}}finally{{await db.end()}}
}})().catch(e=>{{console.error(e.name,e.message);process.exit(1)}});'''

req_id = str(uuid.uuid4())
payload = {{
    'action': 'admin_force_compress',
    'requestId': req_id,
    'administrator': 'operator-cli:publish-runtime-release',
    'allowPartial': allow_partial,
    'discardUnavailable': False,
    'contentFilterRecovery': True,
}}
res = subprocess.run([cfg['node'], '-e', pg_js, {args.config!r}, bot, json.dumps(payload), reason], capture_output=True, timeout=20)
assert res.returncode == 0, res.stderr.decode('utf-8', 'replace')
meta = json.loads(res.stdout.decode('utf-8'))

group = json.loads((data_root / 'bots' / meta['groupId'] / 'ai/group.json').read_text('utf-8-sig'))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
def req(route, data=None, member=None):
    headers = {{'Authorization': 'Bearer ' + group['token'], 'X-Group-Generation': str(group['generation'])}}
    if data is not None:
        headers.update({{'Content-Type': 'application/json', 'X-Member-Generation': str(member['generation']), 'X-Member-Revision': str(member['revision'])}})
    r = urllib.request.Request('http://127.0.0.1:' + str(group['healthPort']) + route, headers=headers, data=json.dumps(data).encode('utf-8') if data is not None else None)
    with opener.open(r, timeout=15) as resp:
        return json.load(resp)

health = req('/health')
member = health['members'][bot]
receipt = req('/members/' + bot + '/behavior-data', payload, member=member)
status = receipt
if receipt.get('started'):
    deadline = time.time() + {args.timeout}
    while time.time() < deadline:
        time.sleep(1.5)
        status = req('/members/' + bot + '/behavior-data', {{'action': 'admin_force_compress_status', 'requestId': req_id}}, member=member)
        if status.get('state') in ('completed', 'failed', 'cancelled'):
            break

db = sqlite3.connect((bot_dir / 'behavior.sqlite').as_uri() + '?mode=ro', uri=True, timeout=5)
def read_blob(scope, sha):
    r = db.execute('SELECT data FROM fishbot_readonly_journal_blobs WHERE scope=? AND sha=?', (scope, sha)).fetchone()
    return r[0] if r else None
jrow = db.execute("SELECT scope,state,payload FROM fishbot_readonly_journals WHERE scope='\"bot_shared\"'").fetchone()
wire_len = len(journal_storage.decode(jrow[2], jrow[0], read_blob).get('wire') or []) if jrow and jrow[2] else 0
ckpts = db.execute('SELECT id,state,round_count,through_round_id FROM memory_reconstruction_checkpoints ORDER BY id DESC LIMIT 2').fetchall()
db.close()
print(json.dumps({{'requestId': req_id, 'status': status, 'wireLen': wire_len, 'recentCheckpoints': ckpts}}, ensure_ascii=False, indent=2))
"""
    out = ssh_python(args.host, remote_python, code, timeout=args.timeout + 30)
    print(out.strip())
    data = json.loads(out)
    return 0 if (data.get("status") or {}).get("state") == "completed" else 1


def cmd_health(args: argparse.Namespace) -> int:
    profile = fetch_remote_profile(args.host, args.config)
    remote_python = profile["python"]
    code = f"""import json, subprocess, time, urllib.request
from pathlib import Path

cfg = json.loads(Path({args.config!r}).read_text('utf-8-sig'))
root = Path(cfg['sourceRoot'])
data_root = Path(cfg['dataRoot'])
manifest = json.loads((root / 'dist-server/build.json').read_text('utf-8-sig'))
hb = json.loads((data_root / 'agent-heartbeat.json').read_text('utf-8-sig'))

opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
def http_get(url, headers=None):
    h = {{'User-Agent': 'Mozilla/5.0'}}
    if headers: h.update(headers)
    try:
        with opener.open(urllib.request.Request(url, headers=h), timeout=8) as r:
            return r.status, r.read().decode('utf-8', 'replace')[:250]
    except Exception as e:
        return None, str(e)

api_local = http_get('http://127.0.0.1:8787/v1/health')
public_origin = None
if api_local[0] == 200:
    try: public_origin = json.loads(api_local[1]).get('publicOrigin')
    except Exception: pass
api_public = http_get(public_origin.rstrip('/') + '/v1/health') if public_origin else (None, 'no_public_origin')

pg_js = r'''const fs=require('fs'),{{pathToFileURL}}=require('url');(async()=>{{
const c=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));Object.assign(process.env,c.environment);
const {{openDatabase,configuredDatabaseUrl}}=await import(pathToFileURL(c.sourceRoot+'/dist-server/packages/database/index.js'));
const db=await openDatabase(c.dataRoot,await configuredDatabaseUrl());try{{
 const bots=await db.query("SELECT b.id,b.name,b.expected_uin,b.group_id,b.generation,b.revision,i.protocol_port FROM bots b JOIN instances i ON i.bot_id=b.id WHERE b.desired_state='running' AND b.deleted_at IS NULL ORDER BY b.name");
 process.stdout.write(JSON.stringify(bots));
}}finally{{await db.close()}}
}})().catch(e=>{{console.error(e.message);process.exit(1)}});'''
bots = json.loads(subprocess.check_output([cfg['node'], '-e', pg_js, {args.config!r}], timeout=20).decode('utf-8'))

workers = {{}}
for gid in sorted({{b['group_id'] for b in bots if b.get('group_id')}}):
    g = json.loads((data_root / 'bots' / gid / 'ai/group.json').read_text('utf-8-sig'))
    st, body = http_get(f"http://127.0.0.1:{{g['healthPort']}}/health", {{'Authorization': 'Bearer ' + g['token'], 'X-Group-Generation': str(g['generation'])}})
    if st == 200:
        d = json.loads(body if len(body) < 250 else opener.open(urllib.request.Request(f"http://127.0.0.1:{{g['healthPort']}}/health", headers={{'Authorization': 'Bearer ' + g['token'], 'X-Group-Generation': str(g['generation'])}}), timeout=5).read().decode('utf-8'))
        workers[gid] = {{'ready': d.get('ready'), 'pid': d.get('pid'), 'members': len(d.get('members') or {{}}), 'idle': (d.get('activity') or {{}}).get('idle')}}
    else:
        workers[gid] = {{'error': body}}

bot_rows = []
for b in bots:
    rt = json.loads((data_root / 'bots' / b['id'] / 'ai/runtime.json').read_text('utf-8-sig'))
    st, body = http_get(f"http://127.0.0.1:{{b['protocol_port'] + 1}}/get_status", {{'Authorization': 'Bearer ' + rt.get('token', '')}})
    online = False
    if st == 200:
        try: online = bool((json.loads(body).get('data') or {{}}).get('online'))
        except Exception: pass
    bot_rows.append({{'id': b['id'], 'name': b['name'], 'uin': b['expected_uin'], 'qqOnline': online, 'model': (rt.get('config') or {{}}).get('model')}})

print(json.dumps({{
    'commit': manifest.get('gitCommit'),
    'agentPid': hb.get('pid'),
    'agentHeartbeatAgeSec': round(time.time() - hb.get('at', 0) / 1000, 1),
    'apiLocalStatus': api_local[0],
    'apiPublicStatus': api_public[0],
    'workers': workers,
    'bots': bot_rows,
}}, ensure_ascii=False, indent=2))
"""
    print(ssh_python(args.host, remote_python, code, timeout=30).strip())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FishBot zero-QQ-restart runtime release & ops CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_rel = sub.add_parser("release", help="Build, stage, apply, and verify a zero-QQ-restart runtime delta")
    p_rel.add_argument("--host", default=DEFAULT_HOST)
    p_rel.add_argument("--config", default=DEFAULT_CONFIG)
    p_rel.add_argument("--commit", default="HEAD")
    p_rel.add_argument("--dry-run", action="store_true")
    p_rel.add_argument("--timeout", type=int, default=180)

    p_cmp = sub.add_parser("compress", help="Audited force-compress for one running shared-group bot")
    p_cmp.add_argument("bot_id")
    p_cmp.add_argument("--host", default=DEFAULT_HOST)
    p_cmp.add_argument("--config", default=DEFAULT_CONFIG)
    p_cmp.add_argument("--reason", default="operator-requested force-compress")
    p_cmp.add_argument("--no-partial", action="store_true")
    p_cmp.add_argument("--timeout", type=int, default=180)

    p_hlth = sub.add_parser("health", help="Inspect production API, Agent, Workers, and QQ bot health")
    p_hlth.add_argument("--host", default=DEFAULT_HOST)
    p_hlth.add_argument("--config", default=DEFAULT_CONFIG)

    args = parser.parse_args(argv)
    if args.command == "release":
        return cmd_release(args)
    if args.command == "compress":
        return cmd_compress(args)
    if args.command == "health":
        return cmd_health(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
