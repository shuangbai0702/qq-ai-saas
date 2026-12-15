import {assertPythonSuite} from './helpers/python-suite.js';
import test from 'node:test';import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';import {promisify} from 'node:util';import path from 'node:path';
test('execution memory transport and actual tool bindings preserve lifecycle and source identity',async()=>{
 const python=path.resolve(`references/astrbot/.venv/${process.platform==='win32'?'Scripts/python.exe':'bin/python'}`);
 const r=await promisify(execFile)(python,['tests/execution_memory_test.py','-v'],{windowsHide:true,timeout:25000});
 assertPythonSuite(r.stderr,6,'test_local_protocol_receipts_share_a_source_without_reconstructing_private_text');
});
