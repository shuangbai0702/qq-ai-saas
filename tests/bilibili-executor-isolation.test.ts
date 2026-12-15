import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {mkdtemp,readFile,rm} from 'node:fs/promises';
import {BilibiliExecutor} from '../apps/node-agent/src/bilibili/executor.js';
import {BilibiliTools} from '../packages/database/bilibili-tools.js';

test('one unreachable Worker does not starve other bridges or the executor queue',async t=>{
 const root=await mkdtemp(path.resolve('.local/bilibili-bridge-isolation-'));
 const bots=['failed','healthy'].map(id=>({id,tenant_id:'tenant',generation:1,revision:1,desired_state:'running',health:{sampledAt:new Date().toISOString(),protocol:{online:true},ai:{ready:true}}}));
 const db={query:async(sql:string)=>sql.includes('FROM bots b')?bots:[]} as any;
 const executor=new BilibiliExecutor(db,root,Buffer.alloc(32,1));
 t.after(async()=>{await executor.stop();await rm(root,{recursive:true,force:true})});
 (executor as any).mediaCheckAt=Date.now();(executor as any).mediaStatus={ready:true};
 let claimed=0,accountTicks=0;const reconciled:string[]=[],logs:string[]=[];
 executor.repo.pending=async(b:any)=>{if(b.id==='failed')throw new TypeError('fetch failed',{cause:Object.assign(new Error('SECRET_CREDENTIAL_DO_NOT_LOG'),{code:'ECONNREFUSED'})});return[]};
 executor.repo.reconcileBudgets=async(b:any)=>{reconciled.push(b.id)};
 executor.repo.claim=async()=>{claimed++;return null};executor.accounts.tick=async()=>{accountTicks++};
 t.mock.method(console,'error',(...args:unknown[])=>{logs.push(args.join(' '))});
 await executor.run(new AbortController().signal);
 assert.deepEqual(reconciled,['healthy']);assert.equal(claimed,1);assert.equal(accountTicks,1);
 const bridge=JSON.parse(await readFile(path.join(root,'bots','healthy','ai','bilibili-bridge.json'),'utf8'));
 assert.equal(bridge.botId,'healthy');assert.equal(bridge.generation,1);
 const unavailable=JSON.parse(await readFile(path.join(root,'bots','failed','ai','bilibili-bridge.json'),'utf8'));
 assert.equal(unavailable.hasCompletions,null);assert.deepEqual(unavailable.operations,bridge.operations);
 assert.equal(logs.length,1);assert.match(logs[0],/ECONNREFUSED/);assert.match(logs[0],/"stage":"pending"/);assert.match(logs[0],/"botId":"failed"/);
 assert.ok(!logs[0].includes('SECRET_CREDENTIAL'));
 await executor.publishBridges();assert.equal(logs.length,1,'unreachable queues back off while declarations remain available');
 bots[0].generation++;
 executor.repo.pending=async()=>[{authority:'foreground',completion_state:'pending'}];
 await executor.publishBridges();
 const recovered=JSON.parse(await readFile(path.join(root,'bots','failed','ai','bilibili-bridge.json'),'utf8'));
 assert.equal(recovered.generation,2);assert.equal(recovered.hasCompletions,true,'new member identity retries immediately');
 bots.splice(0,1);await executor.publishBridges();
 assert.equal((executor as any).snapshots.has('failed'),false);assert.equal((executor as any).queueRetry.has('failed'),false);
});

test('stopping during a pending-queue read does not publish a late bridge',async t=>{
 const root=await mkdtemp(path.resolve('.local/bilibili-bridge-stop-'));
 const bot={id:'late',tenant_id:'tenant',generation:1,revision:1,desired_state:'running',health:{sampledAt:new Date().toISOString(),protocol:{online:true},ai:{ready:true}}};
 const executor=new BilibiliExecutor({query:async(sql:string)=>sql.includes('FROM bots b')?[bot]:[]} as any,root,Buffer.alloc(32,1));
 t.after(async()=>{await executor.stop();await rm(root,{recursive:true,force:true})});
 (executor as any).mediaCheckAt=Date.now();(executor as any).mediaStatus={ready:true};
 let release!:(value:any[])=>void,entered!:()=>void;
 const waiting=new Promise<void>(resolve=>{entered=resolve});
 executor.repo.pending=()=>new Promise(resolve=>{release=resolve;entered()});
 const publishing=executor.publishBridges();await waiting;await executor.stop();release([]);await publishing;
 await assert.rejects(readFile(path.join(root,'bots','late','ai','bilibili-bridge.json')), {code:'ENOENT'});
});

test('invalid runtime queue responses remain errors rather than empty queues',async()=>{
 let response:unknown;
 const repo=new BilibiliTools({query:async()=>[{bot_id:'bot',tenant_id:'tenant',generation:1,revision:1}]} as any,async()=>response);
 repo.settings=async()=>({revision:1,config:{enabled:false}} as any);
 for(const value of [null,{}, {pending:null},{pending:[null]}]){
  response=value;
  await assert.rejects(repo.pending({id:'bot',tenant_id:'tenant'}),{code:'runtime_invalid_response',statusCode:503});
 }
 response={pending:[]};assert.deepEqual(await repo.pending({id:'bot',tenant_id:'tenant'}),[]);
});
