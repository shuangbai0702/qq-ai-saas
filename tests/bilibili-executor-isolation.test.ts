import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {mkdtemp,mkdir,readFile,rm,stat} from 'node:fs/promises';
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

test('deadlocked analyze job is aborted and force-released after deadline grace without blocking next jobs',async t=>{
 const root=await mkdtemp(path.resolve('.local/bilibili-media-watchdog-'));
 const executor=new BilibiliExecutor({query:async()=>[]} as any,root,Buffer.alloc(32,1));
 executor.mediaAbortGraceMs=40;executor.mediaReleaseGraceMs=40;executor.stopGraceMs=60;
 (executor as any).mediaCheckAt=Date.now();(executor as any).mediaStatus={ready:true};
 executor.mediaReady=true;(executor as any).lastBridge=Date.now();(executor as any).lastAccount=Date.now();
 t.after(async()=>{await executor.stop();await rm(root,{recursive:true,force:true})});
 const orphanDir=path.join(root,'media-tasks','job-stuck123');
 await mkdir(orphanDir,{recursive:true});
 const logs:string[]=[];
 t.mock.method(console,'error',(...args:unknown[])=>{logs.push(args.join(' '))});
 let settleHung!:()=>void,aborted=false,secondCompleted=false;
 const queue=[
  {id:'job-hung',bot_id:'bot-1',operation:'analyze',deadline_at:new Date(Date.now()+40).toISOString()},
  {id:'job-next',bot_id:'bot-2',operation:'analyze',deadline_at:new Date(Date.now()+5000).toISOString()},
 ];
 (executor.repo as any).claim=async(_owner:string,excludeMedia=false)=>{
  if(excludeMedia)return null;
  return queue.shift()??null;
 };
 executor.execute=async(job:any,signal:AbortSignal,hooks?:any)=>{
  if(job.id==='job-hung'){
   hooks?.onWorkspaceDir?.(orphanDir);
   hooks?.onStage?.('video_range_close');
   signal.addEventListener('abort',()=>{aborted=true},{once:true});
   await new Promise<void>(resolve=>{settleHung=resolve});
   return;
  }
  hooks?.onStage?.('model_request');
  await new Promise(r=>setTimeout(r,20));
  secondCompleted=true;
 };

 // 1. Claim the deadlocked job
 await executor.run(new AbortController().signal);
 assert.ok(executor.mediaBusy,'mediaBusy should be occupied while job is running');
 assert.equal(executor.mediaActive?.stage,'video_range_close');

 // 2. Wait past deadline(40ms) + abortGrace(40ms) + releaseGrace(40ms)
 const deadline=Date.now()+2000;
 while(Boolean(executor.mediaBusy)&&Date.now()<deadline)await new Promise(r=>setTimeout(r,15));
 assert.equal(aborted,true,'watchdog must abort hung job after deadline grace');
 assert.equal(executor.mediaBusy,undefined,'watchdog must force-release global media slot');
 assert.ok(logs.some(l=>l.includes('媒体任务死锁超时，强制释放全局媒体槽位')&&l.includes('video_range_close')));
 await new Promise(r=>setTimeout(r,30));
 await assert.rejects(stat(orphanDir),{code:'ENOENT'},'orphan workspace directory must be cleaned up');

 // 3. Next analyze job can now be claimed and run normally; late settlement of old hung promise must not clobber it
 await executor.run(new AbortController().signal);
 assert.ok(executor.mediaBusy);
 settleHung();
 await executor.mediaBusy;
 assert.equal(secondCompleted,true,'subsequent analyze job must complete normally');
 assert.equal(executor.mediaBusy,undefined);
});

test('executor.stop() does not hang forever on a deadlocked mediaBusy promise',async t=>{
 const root=await mkdtemp(path.resolve('.local/bilibili-media-stop-'));
 const executor=new BilibiliExecutor({query:async()=>[]} as any,root,Buffer.alloc(32,1));
 executor.stopGraceMs=60;
 (executor as any).mediaCheckAt=Date.now();(executor as any).mediaStatus={ready:true};
 executor.mediaReady=true;(executor as any).lastBridge=Date.now();(executor as any).lastAccount=Date.now();
 t.after(()=>rm(root,{recursive:true,force:true}));
 const logs:string[]=[];
 t.mock.method(console,'error',(...args:unknown[])=>{logs.push(args.join(' '))});
 (executor.repo as any).claim=async()=>({id:'job-stop-hung',bot_id:'bot-1',operation:'analyze',deadline_at:new Date(Date.now()+60000).toISOString()});
 executor.execute=async(_job:any,_signal:AbortSignal,hooks?:any)=>{
  hooks?.onStage?.('video_range_close');
  await new Promise(()=>{});
 };
 await executor.run(new AbortController().signal);
 const started=Date.now();
 await executor.stop();
 assert.ok(Date.now()-started<1500,'stop() must exit after stopGraceMs instead of hanging forever');
 assert.equal(executor.mediaBusy,undefined);
 assert.ok(logs.some(l=>l.includes('停止执行器时媒体任务未在宽限期内退出')&&l.includes('video_range_close')));
});
