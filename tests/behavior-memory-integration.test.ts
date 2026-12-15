import {assertPythonSuite} from './helpers/python-suite.js';
import test from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import path from 'node:path';
test('production memory policy ownership, platform fallback, ambient isolation and output cleaning',{timeout:30000},async()=>{
 const python=path.resolve(`references/astrbot/.venv/${process.platform==='win32'?'Scripts/python.exe':'bin/python'}`);
 const output=await new Promise<string>((resolve,reject)=>execFile(python,['tests/behavior_memory_integration_test.py','-v'],{windowsHide:true},(error,stdout,stderr)=>error?reject(new Error(stdout+stderr)):resolve(stdout+stderr)));
 assertPythonSuite(output,24,'test_debounce_and_native_queue_are_not_idle');
});
