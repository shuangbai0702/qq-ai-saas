import test from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import path from 'node:path';

test('pipeline stage ownership, restart outcomes and deferred group expiry',{timeout:45000},async()=>{
 const python=path.resolve(`references/astrbot/.venv/${process.platform==='win32'?'Scripts/python.exe':'bin/python'}`);
 for(const [file,count] of [['bot_pipeline_test.py',17],['scope_input_custody_test.py',7],['summary_material_refresh_test.py',1],['deferred_group_test.py',6],['foreground_capacity_test.py',3]] as const){
  const result=await promisify(execFile)(python,['-B',`tests/${file}`],{windowsHide:true,timeout:15000,maxBuffer:1024*1024});
  assert.match(result.stderr,new RegExp(`Ran ${count} ${count===1?'test':'tests'}\\b`));assert.match(result.stderr,/\bOK\b/);
 }
});
