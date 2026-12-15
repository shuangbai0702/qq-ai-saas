import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm} from 'node:fs/promises';
import path from 'node:path';
import {openDatabase} from '../packages/database/index.js';
import {AutonomyCoordinator} from '../apps/node-agent/src/autonomous.js';
import {ActionIntentSchema} from '../packages/contracts/autonomous.js';

async function fixture(){
 const root=await mkdtemp(path.resolve('.local/d1-evidence-'));
 const db=await openDatabase(root).catch(async error=>{await rm(root,{recursive:true,force:true});throw error});
 const close=db.close.bind(db);db.close=async()=>{try{await close()}finally{await rm(root,{recursive:true,force:true})}};
 await db.query("INSERT INTO tenants(id,name) VALUES('tenant','tenant')");
 await db.query("INSERT INTO bots(id,tenant_id,name,protocol,desired_state,health) VALUES('bot','tenant','bot','mock','running',$1)",[JSON.stringify({sampledAt:new Date().toISOString(),protocol:{online:true}})]);
 await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) VALUES('bot',1,'{\"proactive\":true,\"behavior\":{\"ownerUin\":\"12345678\"}}')");
 return db;
}
const usage={modelCalls:1,toolCalls:0,tokens:400};
const EVENT={scope:'group:963105233',senderId:'12345678',owner:true,eventId:'real-source',directed:true,phase:'foreground_result',text:'群里让我查一下',result:{status:'sent'}};

test('D1 schema accepts at most eight evidence refs and nothing else',()=>{
 const parsed=ActionIntentSchema.parse({kind:'research',objective:'read',evidenceRefs:['event:a','event:b']});
 assert.deepEqual(parsed.evidenceRefs,['event:a','event:b']);
 assert.equal(ActionIntentSchema.safeParse({kind:'research',objective:'read',evidenceRefs:Array.from({length:9},(_,i)=>'e'+i)}).success,false);
 assert.equal(ActionIntentSchema.safeParse({kind:'research',objective:'read',sourceScope:'group:1'}).success,false,'the model cannot write authoritative source fields');
});

test('accepted Goal source remains queryable and is not projected as a new sender authority on wake',async()=>{
 const db=await fixture();let executions=0;
 const goalId='bf1086cd-91c4-40ec-8e42-75d80ae70a9d';
 const coordinator=new AutonomyCoordinator(db,async(_bot,op,body:any)=>{
  if(op==='policy'||op==='snapshot')return{};
  if(op==='execute'){executions++;
   assert.equal(body.action.sourceScope,undefined);
   assert.equal(body.action.evidenceSources,undefined);
   assert.equal(body.action.requestSource,undefined);
   assert.equal(body.action.goalId,undefined);
   assert.equal(body.action.autonomousMoment,true);
   assert.equal(body.work.principal,'autonomous-service');
   return{status:'completed',summary:'actual read',effects:[],evidence:[],unfinished:[],usage}}
  if(op==='tool'&&body.operation==='effects')return{effects:[]};
  if(op==='tool'&&body.operation==='pending')return{pending:[]};
  throw Error(op);
 });
 try{
  await coordinator.repo.configure('tenant','bot',1,{mode:'active',rollout:'live'});
  await coordinator.repo.event({tenant_id:'tenant',bot_id:'bot',epoch:2},Date.now(),EVENT,15);
  await db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,progress,success_condition,source) VALUES($1,'bot','tenant','owner_request','active','follow the group request','accepted handoff','',$2,$3)",
   [goalId,'read for the source group',JSON.stringify({eventId:'real-source',scope:'group:963105233',senderId:'12345678',owner:true,handoffId:goalId,notBefore:Date.now()-1000})]);
  await coordinator.repo.wake('tenant','bot',2,'handoff-due',0,goalId);
  await coordinator.tick();await coordinator.active?.task;assert.equal(executions,1);
  const [goal]=await db.query('SELECT * FROM autonomy_goals WHERE id=$1',[goalId]);
  assert.equal(goal.source.eventId,'real-source');assert.equal(goal.source.scope,'group:963105233');
  assert.equal(goal.source.senderId,'12345678');assert.equal(goal.status,'active');
  const view=await coordinator.repo.view('tenant','bot');
  assert.equal(view.cycles[0].reason,'activity_completed');
  assert.equal(JSON.stringify(await db.query('SELECT decision FROM autonomy_cycles')).includes('evidenceSources'),false);
 }finally{await coordinator.stop();await db.close()}
});

test('no planning model exists and activation never grants a former sender permission',async()=>{
 const db=await fixture();let executions=0,thinkCalls=0;
 const coordinator=new AutonomyCoordinator(db,async(_bot,op,body:any)=>{
  if(op==='policy'||op==='snapshot')return{};
  if(String(op)==='think'){thinkCalls++;return{status:'completed',usage}}
  if(op==='execute'){executions++;
   assert.equal(body.action.evidenceRefs,undefined,'no model-supplied refs exist in the event-driven dispatch');
   assert.equal(body.action.evidenceSources,undefined);assert.equal(body.action.requestSource,undefined);
   return{status:'completed',summary:'actual read',effects:[],evidence:[],unfinished:[],usage}}
  if(op==='tool'&&body.operation==='effects')return{effects:[]};
  if(op==='tool'&&body.operation==='pending')return{pending:[]};
  throw Error(op);
 });
 try{
  await coordinator.repo.configure('tenant','bot',1,{mode:'active'});
  await coordinator.repo.event({tenant_id:'tenant',bot_id:'bot',epoch:2},Date.now(),EVENT,15);
  await db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,progress,success_condition,source) VALUES('bf2086cd-91c4-40ec-8e42-75d80ae70a9d','bot','tenant','owner_request','active','follow the group request','accepted handoff','','read for the source group',$1)",
   [JSON.stringify({eventId:'real-source',scope:'group:963105233',senderId:'12345678',owner:true,handoffId:'bf2086cd-91c4-40ec-8e42-75d80ae70a9d',notBefore:Date.now()-1000})]);
  await coordinator.repo.wake('tenant','bot',2,'handoff-due',0,'bf2086cd-91c4-40ec-8e42-75d80ae70a9d');
  await coordinator.tick();await coordinator.active?.task;
  assert.equal(executions,1);assert.equal(thinkCalls,0);
  const actions=await db.query("SELECT id FROM autonomy_cycles WHERE work_expires_at IS NOT NULL AND bot_id='bot'");
  assert.equal(actions.length,1,'exactly the platform-dispatched action exists');
 }finally{await coordinator.stop();await db.close()}
});

test('runtime refusal of an expired reply never completes or abandons a Goal',async()=>{
 const db=await fixture();let executions=0;
 const coordinator=new AutonomyCoordinator(db,async(_bot,op,body:any)=>{
  if(op==='policy'||op==='snapshot')return{};
  if(op==='execute'){executions++;return{status:'blocked',summary:'原请求回复许可无效或已使用；不能降级为主动发送重试',effects:[],evidence:[],unfinished:[],usage:{tokens:0,modelCalls:0,toolCalls:0}}}
  if(op==='tool'&&body.operation==='effects')return{effects:[]};
  if(op==='tool'&&body.operation==='pending')return{pending:[]};
  throw Error(op);
 });
 try{
  await coordinator.repo.configure('tenant','bot',1,{mode:'active',rollout:'live'});
  await coordinator.repo.event({tenant_id:'tenant',bot_id:'bot',epoch:2},Date.now()-9*86400000,{...EVENT,eventId:'old-event'},15);
  await db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,progress,success_condition,source) VALUES('bf3086cd-91c4-40ec-8e42-75d80ae70a9d','bot','tenant','owner_request','active','cite stale event','accepted handoff','','read',$1)",
   [JSON.stringify({eventId:'old-event',scope:'group:963105233',senderId:'12345678',owner:true,handoffId:'bf3086cd-91c4-40ec-8e42-75d80ae70a9d',notBefore:Date.now()-9*86400000})]);
  await coordinator.repo.wake('tenant','bot',2,'handoff-due',0,'bf3086cd-91c4-40ec-8e42-75d80ae70a9d');
  await coordinator.tick();await coordinator.active?.task;
  assert.equal(executions,1,'the inner runtime is the authority that refuses the expired window');
  const view=await coordinator.repo.view('tenant','bot');
  assert.equal(view.goals[0].status,'active','an execution refusal cannot decide the semantic goal status');
  assert.equal(view.cycles[0].reason,'activity_blocked');
 }finally{await coordinator.stop();await db.close()}
});
