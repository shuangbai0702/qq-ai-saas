import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm} from 'node:fs/promises';
import path from 'node:path';
import {openDatabase} from '../packages/database/index.js';
import {AutonomyCoordinator} from '../apps/node-agent/src/autonomous.js';
import {AutonomyConfigSchema,TaskHandoffSchema} from '../packages/contracts/autonomous.js';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';

async function fixture(){
 const root=await mkdtemp(path.resolve('.local/activity-test-')),db=await openDatabase(root);
 await db.query("INSERT INTO tenants(id,name) VALUES('t','t')");
 await db.query("INSERT INTO bots(id,tenant_id,name,protocol,desired_state,health) VALUES('b','t','b','mock','running',$1)",[JSON.stringify({sampledAt:new Date().toISOString(),protocol:{online:true}})]);
 await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) SELECT id,revision,'{}' FROM bots");
 return {db,close:async()=>{await db.close();await rm(root,{recursive:true,force:true})}};
}

test('a separate Node process resumes DSH-queued activations exactly once from the original database',async()=>{
 const root=await mkdtemp(path.resolve('.local/activation-process-'));
 const run=async(phase:string)=>{
  const result=await promisify(execFile)(process.execPath,['--import','tsx','tests/helpers/autonomous-wake-child.ts',root,phase],{timeout:30000});
  return JSON.parse(result.stdout.trim().split('\n').at(-1)!);
 };
 try{const queued=await run('queue'),resumed=await run('consume');assert.notEqual(queued.pid,resumed.pid);assert.equal(queued.calls,0);assert.equal(resumed.calls,2)}
 finally{await rm(root,{recursive:true,force:true})}
});
test('activity uses one durable wake, native budget and logical cycle without a fake goal; rest survives restart',async()=>{
 const f=await fixture();let n=0;const c=new AutonomyCoordinator(f.db,async(_b,op,body:any)=>{
  if(op==='tool')return body.operation==='completion'?null:{pending:[],effects:[]};
  if(op==='policy'||op==='snapshot')return{};
  assert.equal(op,'execute');n++;assert.equal(body.action.autonomousMoment,true);assert.equal(body.action.goalId,undefined);
  assert.deepEqual(body.work.budget,{modelCalls:2,toolCalls:3,tokens:9000,seconds:90,externalActions:0});
  return{status:'completed',summary:'休息',effects:[],evidence:[],unfinished:[],restSeconds:601,usage:{tokens:300,modelCalls:2,toolCalls:1}};
 });
 try{
  await c.repo.configure('t','b',1,{mode:'active',activityModelCalls:2,activityToolCalls:3,activityTokenBudget:9000,activityExternalActions:0});
  await c.tick();await c.active?.task;assert.equal(n,0,'ordinary config wake cannot impersonate timed activity');
  for(let i=0;i<3;i++)await c.repo.scheduleActivity({tenant_id:'t',bot_id:'b',epoch:2,config:AutonomyConfigSchema.parse({mode:'active'})});
  assert.equal((await f.db.query("SELECT count(*)::int n FROM autonomy_wakes WHERE reason='activity'"))[0].n,1);
  await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second' WHERE reason='activity'");
  await c.tick();await c.active?.task;assert.equal(n,1);
  const view=await c.repo.view('t','b');assert.equal(view.goals.length,0);assert.equal(view.cycles.filter(c=>c.work_expires_at).length,1);assert.equal(view.cycles[0].usage.modelCalls,2);assert.equal(view.cycles[0].state,'completed');
  const [wake]=await f.db.query("SELECT extract(epoch FROM due_at-now()) AS wait FROM autonomy_wakes WHERE reason='activity'");assert.ok(Number(wake.wait)>590&&Number(wake.wait)<=601);
  const restarted=new AutonomyCoordinator(f.db,async()=>{throw Error('must not wake early')});await restarted.tick();assert.equal(restarted.active,undefined);await restarted.stop();
  const parent=view.cycles.find(c=>c.work_expires_at).id;
  const source={id:'c871187b-951f-44d0-a119-06351a5fbd03',tenantId:'t',botId:'b',generation:1,revision:1,epoch:2,eventId:parent,scope:'self',senderId:'0',at:Date.now(),objective:'后续研究',delaySeconds:300,kind:'research',origin:'model',parentActionId:parent};
  const bot=(await c.repo.policies())[0];source.generation=bot.generation;source.revision=bot.revision;
  const accepted=await c.repo.acceptHandoff(bot,source);assert.equal(accepted.status,'accepted',JSON.stringify(accepted));
  assert.equal((await c.repo.acceptHandoff(bot,source)).status,'accepted','idempotent retry');
  assert.equal((await c.repo.acceptHandoff(bot,{...source,id:'d871187b-951f-44d0-a119-06351a5fbd03',parentActionId:'e871187b-951f-44d0-a119-06351a5fbd03',eventId:'e871187b-951f-44d0-a119-06351a5fbd03'})).status,'rejected','forged parent');
 }finally{await c.stop();await f.close()}
});
test('busy activity retains its durable activation instead of skipping to the next interval',async()=>{
 const f=await fixture();const c=new AutonomyCoordinator(f.db,async(_b,op)=>{if(op==='snapshot')return{foregroundBusy:true};if(op==='policy')return{};throw Error('no execution')});
 try{await c.repo.configure('t','b',1,{mode:'active'});await c.tick();await c.active?.task;
 await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second' WHERE reason='activity'");await c.tick();await c.active?.task;
 assert.equal((await f.db.query('SELECT count(*)::int n FROM autonomy_cycles WHERE work_expires_at IS NOT NULL'))[0].n,0);
 const rows=await f.db.query("SELECT reason,extract(epoch FROM due_at-now()) wait FROM autonomy_wakes");assert.equal(rows.length,1);assert.equal(rows[0].reason,'activity');assert.ok(Number(rows[0].wait)>0&&Number(rows[0].wait)<=15);
 }finally{await c.stop();await f.close()}
});
test('interval cannot be less than five minutes and internal provenance is strict',()=>{
 assert.equal(AutonomyConfigSchema.safeParse({activityIntervalMinutes:4}).success,false);
 assert.equal(TaskHandoffSchema.safeParse({scope:'self',senderId:'0'}).success,false);
});

test('activity preserves IPC failure and conservative ceiling instead of reporting budget exhaustion',async()=>{
 const f=await fixture();let calls=0;
 const c=new AutonomyCoordinator(f.db,async(_b,op,body:any)=>{
  if(op==='tool')return body.operation==='completion'?null:{pending:[],effects:[]};
  if(op==='execute'){calls++;throw Error('autonomous_ipc_409')}
  if(op==='receipt')return null;
  return{};
 });
 try{
  await c.repo.configure('t','b',1,{mode:'active',cycleTokenBudget:9000,activityTokenBudget:9000,cycleModelCalls:2,activityModelCalls:2});
  await c.tick();await c.active?.task;
  await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second' WHERE reason='activity'");
  await c.tick();await c.active?.task;
  const view=await c.repo.view('t','b'),cycle=view.cycles.find((x:any)=>x.reason==='autonomous_ipc_409');
  assert.equal(calls,1);assert.ok(cycle,JSON.stringify(view.cycles));
  assert.equal(cycle.fault.class,'protocol');assert.equal(cycle.fault.phase,'activity_execute');
  assert.equal(cycle.usage.tokens,9000);assert.equal(cycle.usage.modelCalls,2);assert.equal(cycle.usage.conservative,true);
  assert.equal(cycle.usage.charges[0].estimateReason,'execution_outcome_unknown');
  assert.equal((await c.repo.unconfirmed('t','b'))[0].id,cycle.id);
 }finally{await c.stop();await f.close()}
});


test('due activations carry exact references without replaying payloads and retain unresolved responsibility',async()=>{
 const f=await fixture();let n=0;
 const c=new AutonomyCoordinator(f.db,async(_b,op,body:any)=>{
  if(op==='tool')return body.operation==='completion'?null:{pending:[],effects:[]};
  if(op==='policy'||op==='snapshot')return{};
  if(op==='execute'){
   n++;assert.equal(body.action.autonomousMoment,true);assert.equal(body.action.activationTrigger,'handoff-due');
   assert.equal(body.action.goalId,undefined);assert.equal(body.action.target,'');assert.equal(body.action.goalSnapshot,undefined);
   const goalId=n===2?'00000000-0000-4000-8000-000000000002':'00000000-0000-4000-8000-000000000001';
   assert.deepEqual({...body.action.dueGoal,notBefore:0},{id:goalId,revision:1,status:'active',notBefore:0});
   assert.ok(!JSON.stringify(body).includes('PRIVATE_GOAL_PAYLOAD'));
   if(n>1){
    const result=await c.repo.updateGoal({id:'b',tenant_id:'t',generation:body.work.generation,revision:body.work.revision},{scope:'self',senderId:'0',work:{id:body.work.id,epoch:body.work.epoch}},
     {goalId,expectedRevision:1,changes:{status:n===2?'paused':'completed'}});
    assert.equal(result.status,'updated');
   }
   return{status:'completed',effects:[],evidence:[],unfinished:[],usage:{modelCalls:1,toolCalls:0,tokens:200}};
  }throw Error(op);
 });
 try{
  await c.repo.configure('t','b',1,{mode:'active',activityEnabled:false});
  const bot=(await c.repo.policies())[0];
  for(const id of ['00000000-0000-4000-8000-000000000001','00000000-0000-4000-8000-000000000002'])
   await f.db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,success_condition,source) VALUES($1,'b','t','owner_request','active','PRIVATE_GOAL_PAYLOAD','why','condition',$2)",[id,JSON.stringify({handoffId:id,scope:'private:12345678',senderId:'12345678',owner:true,notBefore:Date.now()-1000})]);
  const before=await f.db.query('SELECT * FROM autonomy_goals ORDER BY id');
  for(const goal of before)await c.repo.wake('t','b',bot.epoch,'handoff-due',0,goal.id);
  c.repo.readGoals=async()=>{throw Error('No automatic Goal snapshot')};
  for(const method of ['experience','dueHandoffs','planHandoff'])assert.equal(method in c.repo,false,'retired history/Goal dispatch entry must not remain callable');
  await c.tick();await c.active?.task;assert.equal(n,1);
  assert.deepEqual(await f.db.query('SELECT * FROM autonomy_goals ORDER BY id'),before);
  const rows=await f.db.query("SELECT decision FROM autonomy_cycles WHERE work_expires_at IS NOT NULL");assert.deepEqual(rows,[{decision:{reason:'autonomous_moment',receiptPending:false}}]);
  const [remaining]=await f.db.query("SELECT extract(epoch FROM due_at-now()) AS wait FROM autonomy_wakes WHERE scope=$1",[before[0].id]);assert.ok(Number(remaining.wait)>=299&&Number(remaining.wait)<=900);
  await c.tick();await c.active?.task;assert.equal(n,2,'another due activation is not postponed by the first goal');
  assert.equal((await f.db.query("SELECT count(*)::int n FROM autonomy_wakes WHERE reason='handoff-due'"))[0].n,1,'unresolved first goal keeps its original wake; model-paused goal stops');
  await c.tick();await c.active?.task;assert.equal(n,2,'no immediate polling loop');
  await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second' WHERE reason='handoff-due'");
  await c.tick();await c.active?.task;assert.equal(n,3);
  assert.equal((await f.db.query("SELECT count(*)::int n FROM autonomy_wakes WHERE reason='handoff-due'"))[0].n,0);
 }finally{await c.stop();await f.close()}
});

test('foreground work defers unique activations through coordinator restart and admits each once',async()=>{
 const f=await fixture();let foreground=true,requests=0;
 const call=async(_b:any,op:string,body:any)=>{
  if(op==='snapshot')return{foregroundBusy:foreground,proactiveEnabled:true};
  if(op==='policy')return{};
  if(op==='tool')return body.operation==='completion'?null:{pending:[],effects:[]};
  if(op==='execute'){requests++;return{status:'completed',continuationAccepted:true,effects:[],usage:{modelCalls:1,toolCalls:0,tokens:25}}}
  throw Error(op);
 };
 let c=new AutonomyCoordinator(f.db,call);
 try{
  await c.repo.configure('t','b',1,{mode:'active',activityEnabled:false});
  const bot=(await c.repo.policies())[0];
  for(const scope of ['first','first','second'])await c.repo.wake('t','b',bot.epoch,'operator-wake',0,scope);
  await c.tick();await c.active?.task;assert.equal(requests,0);
  assert.deepEqual((await f.db.query("SELECT scope FROM autonomy_wakes WHERE reason='operator-wake' ORDER BY created_at,dedupe_key")).map(x=>x.scope),['first','second']);
  await c.stop();c=new AutonomyCoordinator(f.db,call);foreground=false;
  for(let i=1;i<=2;i++){
   await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second'");
   await c.tick();await c.active?.task;assert.equal(requests,i);
  }
  await c.tick();await c.active?.task;assert.equal(requests,2);
  await c.repo.wake('t','b',bot.epoch,'operator-wake',0,'first');
  await c.tick();await c.active?.task;assert.equal(requests,2,'redelivery after consumption must not start another model request');
 }finally{await c.stop();await f.close()}
});

test('proactive off keeps a real activation queued without blocking existing social settings',async()=>{
 const f=await fixture();const c=new AutonomyCoordinator(f.db,async(_b,op,body:any)=>{
  if(op==='tool'&&body.operation==='completion')return null;
  if(op==='snapshot')return{proactiveEnabled:false};if(op==='policy')return{};throw Error('no new model or tool execution');
 });
 try{
  await c.repo.configure('t','b',1,{mode:'active'});await c.tick();await c.active?.task;
  const bot=(await c.repo.policies())[0];await c.repo.wake('t','b',bot.epoch,'operator-wake',0,'preserved');
  await c.tick();await c.active?.task;
  assert.equal((await f.db.query('SELECT count(*)::int n FROM autonomy_cycles WHERE work_expires_at IS NOT NULL'))[0].n,0);
  assert.equal((await f.db.query("SELECT count(*)::int n FROM autonomy_wakes WHERE scope='preserved'"))[0].n,1);
 }finally{await c.stop();await f.close()}
});

test('busy due wake keeps its original durable identity without starting a model or dispatch',async()=>{
 const f=await fixture();const c=new AutonomyCoordinator(f.db,async(_b,op)=>{if(op==='snapshot')return{foregroundBusy:true};if(op==='policy')return{};throw Error('no execution')});
 try{
  await c.repo.configure('t','b',1,{mode:'active',activityEnabled:false});
  const bot=(await c.repo.policies())[0];await c.repo.wake('t','b',bot.epoch,'handoff-due',0,'exact-goal');
  await c.tick();await c.active?.task;
  assert.equal((await f.db.query('SELECT count(*)::int n FROM autonomy_cycles WHERE work_expires_at IS NOT NULL'))[0].n,0);
  const wakes=await f.db.query("SELECT reason,scope,extract(epoch FROM due_at-now()) AS wait FROM autonomy_wakes WHERE reason='handoff-due'");
  assert.equal(wakes.length,1);assert.equal(wakes[0].scope,'exact-goal');assert.ok(Number(wakes[0].wait)>0);
 }finally{await c.stop();await f.close()}
});

test('model outage retains due activity and retries while admitting first reminders and manual work',async()=>{
 const f=await fixture(),calls:string[]=[];let cooling=true;
 const c=new AutonomyCoordinator(f.db,async(_b,op,body:any)=>{
  if(op==='policy'||op==='snapshot')return{modelRetrySeconds:cooling?1800:0};
  if(op==='tool')return body.operation==='completion'?null:{pending:[],effects:[]};
  assert.equal(op,'execute');calls.push(body.action.activationTrigger);
  return{status:'blocked',effects:[],usage:{modelCalls:1,toolCalls:0,tokens:250}};
 });
 const tick=async()=>{await c.tick();await c.active?.task};
 try{
  await c.repo.configure('t','b',1,{mode:'active'});await tick();
  const bot=(await c.repo.policies())[0],id='00000000-0000-4000-8000-000000000001';
  await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second'");
  await tick();assert.deepEqual(calls,[]);
  await f.db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,success_condition,source) VALUES($1,'b','t','owner_request','active','due','why','condition',$2)",[id,JSON.stringify({handoffId:id,notBefore:Date.now()-1000})]);
  await c.repo.wake('t','b',bot.epoch,'handoff-due',0,id);await tick();
  assert.deepEqual(calls,['handoff-due']);
  await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second'");
  const before=await f.db.query('SELECT * FROM autonomy_wakes ORDER BY dedupe_key');
  await tick();assert.equal(calls.length,1);
  assert.deepEqual(await f.db.query('SELECT * FROM autonomy_wakes ORDER BY dedupe_key'),before);
  await c.repo.wake('t','b',bot.epoch,'operator-wake',0,'manual');await tick();
  assert.deepEqual(calls,['handoff-due','operator-wake']);
  cooling=false;await tick();await tick();
  assert.deepEqual(calls,['handoff-due','operator-wake','activity','handoff-due']);
 }finally{await c.stop();await f.close()}
});

test('old finish cannot undo an explicit review, and canceled or orphaned timers never run a generic activity',async()=>{
 const f=await fixture(),id='00000000-0000-4000-8000-000000000011';
 let called=0,cancelDuringPermit=false;
 const c=new AutonomyCoordinator(f.db,async(_b,op,body:any)=>{
  if(op==='tool')return body.operation==='completion'?null:{pending:[],effects:[]};
  if(op==='policy'&&body.actionId&&cancelDuringPermit){
   await c.repo.reconcileCancellations({tenant_id:'t',bot_id:'b',epoch:body.epoch},[{id,botId:'b',tenantId:'t',scope:'private:12345678',senderId:'12345678',eventId:'original'}]);
  }
  if(op==='policy'||op==='snapshot')return{};
  assert.equal(op,'execute');called++;
  const edit=await c.repo.updateGoal({id:'b',tenant_id:'t',generation:body.work.generation,revision:body.work.revision},
   {scope:'self',senderId:'0',work:{id:body.work.id,epoch:body.work.epoch}},
   {goalId:id,expectedRevision:1,changes:{reviewAfterSeconds:5400}});
  assert.equal(edit.status,'updated');
  return{status:'completed',restSeconds:7200,effects:[],usage:{tokens:10,modelCalls:1,toolCalls:1}};
 });
 const tick=async()=>{await c.tick();await c.active?.task};
 try{
  await c.repo.configure('t','b',1,{mode:'active',activityEnabled:true});
  const bot=(await c.repo.policies())[0];
  const source={scope:'private:12345678',senderId:'12345678',eventId:'original',handoffId:id,notBefore:Date.now()-5000};
  await f.db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,success_condition,source) VALUES($1,'b','t','owner_request','active','due','why','condition',$2)",[id,JSON.stringify(source)]);
  await c.repo.rearmHandoffs('t','b',bot.epoch);await tick();
  const [wake]=await f.db.query("SELECT extract(epoch FROM due_at-now()) AS wait FROM autonomy_wakes WHERE scope=$1",[id]);
  assert.ok(Number(wake.wait)>5300);assert.equal(called,1);
  const [activity]=await f.db.query("SELECT extract(epoch FROM due_at-now()) AS wait FROM autonomy_wakes WHERE reason='activity'");
  assert.ok(Number(activity.wait)>7100,'rest and Goal review keep independent deadlines');
  cancelDuringPermit=true;
  await f.db.query("UPDATE autonomy_wakes SET due_at=now()-interval '1 second' WHERE scope=$1",[id]);
  await tick();assert.equal(called,1,'canceled before dispatch');
  const timers=()=>f.db.query("SELECT * FROM autonomy_wakes WHERE scope=$1",[id]);
  assert.deepEqual(await timers(),[]);
  await c.repo.wake('t','b',bot.epoch,'handoff-due',0,id);await tick();
  assert.deepEqual(await timers(),[]);assert.equal(called,1);
 }finally{await c.stop();await f.close()}
});
