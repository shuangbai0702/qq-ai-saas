"""Read real operation metadata for SDK fixtures, without a second tool list."""
import functools,json,subprocess
from pathlib import Path

@functools.cache
def operation_metadata():
    source="import {biliOperations} from './packages/contracts/bilibili.ts';process.stdout.write(JSON.stringify(Object.fromEntries(Object.entries(biliOperations).map(([name,op])=>[name,{description:op.description,delegation:op.delegation}]))))"
    return json.loads(subprocess.check_output(['node','--import','tsx','--input-type=module','-e',source],cwd=Path(__file__).resolve().parents[1],encoding='utf8'))
