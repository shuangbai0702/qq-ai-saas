import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,readFile} from 'node:fs/promises';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {openDatabase} from '../packages/database/index.js';
import {AutonomyRepository} from '../packages/database/autonomous.js';
import {qqExternalBudget} from '../packages/database/external-action-budget.js';
import {MAX_CURRENT_GOALS,defaultAutonomyConfig,AutonomyConfigSchema,ActionIntentSchema} from '../packages/contracts/autonomous.js';

async function fixture(){
 const db=await openDatabase(await mkdtemp(path.resolve('.local/autonomous-state-')));
 for(const tenant of ['ta','tb'])await db.query('INSERT INTO tenants(id,name) VALUES($1,$1)',[tenant]);
 for(const[id,tenant]of[['a','ta'],['b','tb']])await db.query("INSERT INTO bots(id,tenant_id,name,protocol,desired_state,health) VALUES($1,$2,$1,'mock','running',$3)",[id,tenant,JSON.stringify({sampledAt:new Date().toISOString(),protocol:{online:true}})]);
 await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) SELECT id,revision,'{}' FROM bots");
 const repo=new AutonomyRepository(db);return{db,repo};
}
/** An accepted handoff goal: goalId doubles as the handoff id. */
async function handoffGoal(db:any,bot:string,tenant:string,goalId:string,notBeforeOffsetMs=-1000,scope='private:23456789'){
 await db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,progress,success_condition,source) VALUES($1,$2,$3,'contact_request','active','accepted task','real chat submitted through the authorized foreground tool','',$4,$5)",
  [goalId,bot,tenant,'deliver the accepted task result',JSON.stringify({eventId:'true-event',scope,senderId:'23456789',owner:false,handoffId:goalId,notBefore:Date.now()+notBeforeOffsetMs})]);
 await db.query('UPDATE autonomy_settings SET goal_revision=goal_revision+1 WHERE bot_id=$1 AND tenant_id=$2',[bot,tenant]);
}

test('message intents require a complete scope instead of an ambiguous QQ number',()=>{
 for(const target of ['2324509593','','private:123','private:12345678/other','group:bad'])assert.equal(ActionIntentSchema.safeParse({kind:'message',target,objective:'authorized contact'}).success,false);
 for(const target of ['private:2324509593','group:1234'])assert.equal(ActionIntentSchema.parse({kind:'message',target,objective:'authorized contact'}).target,target);
 assert.equal(ActionIntentSchema.parse({kind:'research',objective:'read actual context'}).target,'');
});
test('autonomy defaults remain passive; invalid budgets and permissions are rejected',()=>{
 assert.equal(defaultAutonomyConfig.mode,'passive');assert.equal(defaultAutonomyConfig.rollout,'live');
 assert.equal(defaultAutonomyConfig.minSleepSeconds,300);
 assert.equal(defaultAutonomyConfig.cycleModelCalls,24);assert.equal(defaultAutonomyConfig.cycleToolCalls,32);assert.equal(defaultAutonomyConfig.cycleTokenBudget,1000000);assert.equal(defaultAutonomyConfig.activityTokenBudget,1000000);
 assert.equal(defaultAutonomyConfig.fatigueEnabled,true);assert.equal(defaultAutonomyConfig.fatigueWindowMinutes,60);
 assert.throws(()=>AutonomyConfigSchema.parse({fatigueWindowMinutes:0}));
 assert.equal(AutonomyConfigSchema.safeParse({groupAllowlist:['12345']}).success,false,'a second group whitelist must not return');
 assert.throws(()=>AutonomyConfigSchema.parse({cycleTokenBudget:20000,dailyTokenBudget:10000}));
 assert.equal(defaultAutonomyConfig.dailyTokenBudget,0);assert.equal(AutonomyConfigSchema.parse({dailyTokenBudget:0}).dailyTokenBudget,0);assert.throws(()=>AutonomyConfigSchema.parse({dailyTokenBudget:1}));
 assert.throws(()=>AutonomyConfigSchema.parse({minSleepSeconds:5000,maxSleepSeconds:900}));
 assert.throws(()=>AutonomyConfigSchema.parse({capabilities:['shell']}));
 assert.equal(AutonomyConfigSchema.safeParse({capabilities:[]}).success,false,'outer configuration must not contain tool permission switches');
});

test('shared-policy migration preserves goals and receipts, replaces old default sleep and fences old permits once',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});
  await repo.configure('tb','b',1,{minSleepSeconds:1800});
  await repo.applied('ta','a',2);
  await handoffGoal(db,'a','ta','e4b9b7a1-8c32-4d56-a789-012345678901');
  await db.query("UPDATE autonomy_settings SET config=config||'{\"groupAllowlist\":[],\"minSleepSeconds\":900}'::jsonb WHERE bot_id='a'");
  await db.query("UPDATE autonomy_settings SET config=config||'{\"groupAllowlist\":[\"98765\"]}'::jsonb WHERE bot_id='b'");
  await repo.wake('ta','a',2,'old-sleep',3600);
  const oldUsage=await db.query('SELECT * FROM autonomy_daily_usage ORDER BY bot_id');
  const historic=await readFile(new URL('../packages/database/migrations/006_autonomous_lifecycle.sql',import.meta.url),'utf8');
  await db.query(historic.slice(historic.indexOf('CREATE TABLE autonomy_actions('),historic.indexOf('CREATE TABLE autonomy_wakes(')));
  await db.query("ALTER TABLE autonomy_settings ADD COLUMN IF NOT EXISTS wait JSONB NOT NULL DEFAULT '{}'");
  const sql=await readFile(new URL('../packages/database/migrations/007_shared_autonomous_policy.sql',import.meta.url),'utf8');
  await db.transaction(async tx=>{await tx.query(sql)});
  const a=await repo.view('ta','a'),b=await repo.view('tb','b');
  assert.equal(a.settings.config.minSleepSeconds,600);assert.equal(b.settings.config.minSleepSeconds,1800);
  assert.equal('groupAllowlist' in a.settings.config,false);assert.equal('groupAllowlist' in b.settings.config,false);
  assert.equal(a.settings.epoch,3);assert.equal(b.settings.epoch,3);assert.equal(a.settings.state,'ready');assert.equal(b.settings.state,'disabled');
  assert.equal(a.goals[0].title,'accepted task');assert.equal(a.goals[0].status,'active');
  assert.equal(await repo.renew({bot_id:'a',tenant_id:'ta',epoch:2,owner:'old',generation:0,revision:0}),false,'old work retained its permit');
  const wakes=await db.query('SELECT * FROM autonomy_wakes');assert.equal(wakes.length,1);assert.equal(wakes[0].reason,'shared-policy-updated');assert.equal(wakes[0].epoch,3);
  await db.transaction(async tx=>{await tx.query(sql)});
  assert.equal((await repo.view('ta','a')).settings.epoch,3,'replaying the migration changed ownership again');
  assert.equal((await db.query('SELECT * FROM autonomy_wakes')).length,1);
 }finally{await db.close()}
});

test('claim retains due activation until completion; future deadlines and other owners survive',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const bot=(await repo.policies()).find(b=>b.bot_id==='a')!;
  await repo.wake('ta','a',2,'real-event',600,'group:12345');
  await repo.wake('ta','a',2,'handoff-due',120,'future-goal');
  await repo.wake('ta','a',2,'operator-check',400,'private:23456789');
  await repo.wake('ta','a',2,'handoff-due',0,'due-goal');
  const claim=await repo.claim('new-cycle');assert.ok(claim);
  let wakes=await db.query("SELECT reason,scope FROM autonomy_wakes WHERE bot_id='a'");
  assert.equal(wakes.some(w=>w.reason==='handoff-due'&&w.scope==='due-goal'),true,'claim must not consume an activation before execution');
  assert.ok(wakes.some(w=>w.reason==='handoff-due'&&w.scope==='future-goal'),'future handoff deadlines keep their wake');
  assert.ok(wakes.some(w=>w.reason==='real-event'&&w.scope==='group:12345'));
  assert.ok(wakes.some(w=>w.reason==='operator-check'));
  // No autonomous-time wake exists anywhere: the platform never polls.
  assert.equal(wakes.some(w=>w.reason==='autonomous-time'),false);
  const view=await repo.view('ta','a');assert.ok(new Date(view.settings.next_wake_at).getTime()<=Date.now()+130000,'next_wake_at points at the nearest future deadline');
  const zero={tokens:0,modelCalls:0,toolCalls:0,externalActions:0};
  claim.consumeWake=claim.wakes.find((w:any)=>w.reason==='handoff-due'&&w.scope==='due-goal').dedupe_key;
  await repo.finish(claim,zero,'no_due_work');
  wakes=await db.query('SELECT reason,scope,due_at FROM autonomy_wakes WHERE bot_id=$1',['a']);
  assert.equal(wakes.length,3,'a terminal cycle arms no new wake');
 }finally{await db.close()}
});

test('remaining daily tokens form a bounded reservation without changing config or undercharging a crash',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active',cycleTokenBudget:6000,dailyTokenBudget:10000});await repo.applied('ta','a',2);
  await db.query("INSERT INTO autonomy_daily_usage(bot_id,tenant_id,day,used_tokens) VALUES('a','ta',(now() AT TIME ZONE 'Asia/Shanghai')::date,5000)");
  const claims=await Promise.all([repo.claim('one'),repo.claim('two')]);assert.equal(claims.filter(Boolean).length,1);
  const claim=claims.find(Boolean)!;assert.equal(claim.tokenLimit,5000);assert.equal(claim.config.cycleTokenBudget,6000);
  let view=await repo.view('ta','a');assert.equal(view.settings.config.cycleTokenBudget,6000);assert.equal(view.usage.reserved_tokens,5000);
  const[cycle]=await db.query('SELECT budget FROM autonomy_cycles WHERE id=$1',[claim.cycleId]);assert.equal(cycle.budget.cycleTokenBudget,5000);assert.equal(cycle.budget.configuredCycleTokenBudget,6000);
  await repo.finish(claim,{tokens:400,modelCalls:1,toolCalls:0,externalActions:0},'handoff_executed');
  view=await repo.view('ta','a');assert.equal(view.usage.used_tokens,5400);assert.equal(view.usage.reserved_tokens,0);
  await repo.wake('ta','a',2,'next',0);const next=await repo.claim('three');assert.equal(next.tokenLimit,4600);
  await db.query("UPDATE autonomy_settings SET lease_until=now()-interval '1 second' WHERE bot_id='a'");
  assert.equal(await repo.claim('after-crash'),null);
  view=await repo.view('ta','a');assert.equal(view.usage.used_tokens,10000);assert.equal(view.usage.reserved_tokens,0);assert.equal(view.settings.state,'budget_wait');
  assert.ok(new Date(view.settings.next_wake_at).getTime()>Date.now());assert.equal((await db.query("SELECT count(*)::int AS n FROM autonomy_wakes WHERE bot_id='a' AND reason='budget-reset'"))[0].n,1,'crash with no pending wake lost next-day recovery');
 }finally{await db.close()}
});

test('foreground handoff registers one persistent goal and due wake; forged identity is rejected and registration never dispatches',async()=>{
 const{db,repo}=await fixture();try{
  await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) SELECT id,revision,$1 FROM bots ON CONFLICT(bot_id,revision) DO UPDATE SET config=excluded.config",[JSON.stringify({behavior:{ownerUin:'12345678'}})]);
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const bot=(await repo.policies()).find(b=>b.bot_id==='a')!;
  const request={id:randomUUID(),tenantId:'ta',botId:'a',epoch:2,generation:bot.generation,revision:bot.revision,eventId:'true-event',scope:'private:23456789',senderId:'23456789',at:Date.now(),objective:'read actual state later and report if permitted',delaySeconds:300};
  assert.equal((await repo.acceptHandoff(bot,{...request,tenantId:'tb'})).status,'rejected');
  assert.equal((await repo.acceptHandoff(bot,{...request,scope:'private:12345678'})).status,'rejected');
  const accepted=await repo.acceptHandoff(bot,request);assert.equal(accepted.status,'accepted');
  assert.deepEqual(await new AutonomyRepository(db).acceptHandoff(bot,request),accepted,'lost acknowledgement created another goal');
  assert.equal((await repo.acceptHandoff(bot,{...request,objective:'replace accepted request'})).status,'rejected');
  let view=await repo.view('ta','a');assert.equal(view.goals.length,1);assert.equal(view.goals[0].origin,'contact_request');assert.equal(view.goals[0].source.owner,false);assert.equal(view.goals[0].source.senderId,'23456789');
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a' AND reason='handoff-due'")).length,1);
  const claim=await repo.claim('handoff-worker');assert.ok(claim);
  assert.ok(view.goals[0].source.notBefore>Date.now());
  assert.equal((await db.query('SELECT count(*)::int AS n FROM autonomy_cycles WHERE work_expires_at IS NOT NULL'))[0].n,0,'registration creates a Goal and wake, never an execution');
  await repo.finish(claim,{tokens:0,modelCalls:0,toolCalls:0,externalActions:0},'no_due_work');
  view=await repo.view('ta','a');assert.ok(new Date(view.settings.next_wake_at).getTime()<Date.now()+301000,'the earlier handoff due wake keeps its own schedule');
  await repo.configure('ta','a',2,{mode:'passive'});assert.equal((await repo.acceptHandoff(bot,{...request,id:randomUUID()})).status,'rejected');
  assert.equal((await repo.view('tb','b')).goals.length,0);
 }finally{await db.close()}
});

test('proactive disables model-origin registration while user reminder provenance stays independent',async()=>{
 const{db,repo}=await fixture();try{
  await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) SELECT id,revision,$1 FROM bots ON CONFLICT(bot_id,revision) DO UPDATE SET config=excluded.config",[JSON.stringify({proactive:false,behavior:{ownerUin:'12345678'}})]);
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const bot=(await repo.policies()).find(b=>b.bot_id==='a')!;
  const request={id:randomUUID(),tenantId:'ta',botId:'a',epoch:2,generation:bot.generation,revision:bot.revision,eventId:'true-event',scope:'private:23456789',senderId:'23456789',at:Date.now()-1000,objective:'read accepted evidence',delaySeconds:0,kind:'research',origin:'model'};
  assert.deepEqual(await repo.acceptHandoff(bot,request),{status:'rejected',reason:'proactive_disabled'});
  assert.equal((await repo.view('ta','a')).goals.length,0);
  await db.query("UPDATE bot_config_revisions SET config=jsonb_set(config,'{proactive}','true') WHERE bot_id='a'");
  const accepted=await repo.acceptHandoff(bot,request);assert.equal(accepted.status,'accepted');
  const reminder={...request,id:randomUUID(),origin:undefined,kind:'message',objective:'the user asked for this reminder'};
  await db.query("UPDATE bot_config_revisions SET config=jsonb_set(config,'{proactive}','false') WHERE bot_id='a'");
  assert.deepEqual(await repo.acceptHandoff(bot,request),accepted,'existing accepted acknowledgement remains idempotent after disabling');
  assert.equal((await repo.acceptHandoff(bot,reminder)).status,'accepted','user-source reminders do not inherit proactive permission');
  const claim=await repo.claim('proactive-switch');assert.ok(claim);
  const goals=(await repo.view('ta','a')).goals;
  assert.equal(goals.find(g=>g.id===request.id)!.status,'active');
  const activity=await repo.planActivity(claim,{});assert.ok(activity);
  assert.equal(activity.target,'');assert.equal(activity.kind,'research');
  assert.equal(goals.find(g=>g.id===reminder.id)!.source.origin,undefined,'user Goal provenance is preserved rather than becoming a fixed send target');
  assert.equal((await repo.view('tb','b')).goals.length,0);
 }finally{await db.close()}
});
test('tenant ownership, epoch CAS, wake coalescing and durable pause retain goals',async()=>{
 const{db,repo}=await fixture();try{
  await assert.rejects(repo.view('tb','a'));
  const state=await repo.ensure('ta','a');assert.equal(state.epoch,1);
  await repo.configure('ta','a',1,{mode:'active'});await assert.rejects(repo.configure('ta','a',1,{mode:'passive'}));
  await repo.wake('ta','a',2,'incoming',60,'group:12345');await repo.wake('ta','a',2,'incoming',90,'group:12345');
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a' AND dedupe_key='incoming:group:12345'")).length,1);
  await db.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason) VALUES('goal-a','a','ta','model','active','ongoing','evidence')");
  await repo.configure('ta','a',2,{mode:'passive'});
  assert.equal((await db.query("SELECT status FROM autonomy_goals WHERE bot_id='a'"))[0].status,'paused_mode');
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a'")).length,0);
  assert.equal((await repo.view('ta','a')).goals.length,1);
 }finally{await db.close()}
});
test('two claimers reserve one cycle; mode and offline fences revoke its lease',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const claims=await Promise.all([repo.claim('node-1'),repo.claim('node-2')]);
  assert.equal(claims.filter(Boolean).length,1);const c=claims.find(Boolean)!;
  assert.equal((await repo.view('ta','a')).usage.reserved_tokens,c.config.cycleTokenBudget);
  assert.equal(await repo.renew(c),true);
  await db.query("UPDATE bots SET desired_state='offline' WHERE id='a'");await repo.suspendOffline();
  assert.equal(await repo.renew(c),false);assert.equal((await repo.view('ta','a')).settings.state,'suspended_offline');
  assert.equal(await repo.claim('node-2'),null);
  assert.equal((await db.query("SELECT desired_state FROM bots WHERE id='a'"))[0].desired_state,'offline');
 }finally{await db.close()}
});

test('a tenant backlog yields the next turn to another due tenant without delaying older local work',async()=>{
 const{db,repo}=await fixture();try{
  await db.query("INSERT INTO bots(id,tenant_id,name,protocol,desired_state,health) SELECT 'a2',tenant_id,'a2',protocol,desired_state,health FROM bots WHERE id='a'");
  await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) SELECT id,revision,'{}' FROM bots WHERE id='a2'");
  for(const [tenant,id] of [['ta','a'],['ta','a2'],['tb','b']]){
   await repo.configure(tenant,id,1,{mode:'active'});await repo.applied(tenant,id,2);
  }
  // A is the oldest unserved tenant and has two older due wakes than B.
  await db.query("UPDATE autonomy_settings SET updated_at=now()-CASE WHEN tenant_id='ta' THEN interval '2 hours' ELSE interval '1 hour' END");
  await db.query("UPDATE autonomy_wakes SET due_at=now()-CASE WHEN bot_id='a' THEN interval '3 hours' WHEN bot_id='a2' THEN interval '2 hours' ELSE interval '1 hour' END");
  await db.query('UPDATE autonomy_settings s SET next_wake_at=(SELECT min(due_at) FROM autonomy_wakes w WHERE w.bot_id=s.bot_id)');
  const first=await repo.claim('one-worker');assert.equal(first.bot_id,'a');
  const zero={tokens:0,modelCalls:0,toolCalls:0,externalActions:0};await repo.finish(first,zero,'no_due_work');
  await repo.wake('tb','b',2,'new-message',0); // Activity must not count as a scheduling turn.
  const second=await repo.claim('one-worker');assert.equal(second.bot_id,'b','one tenant backlog monopolized the global worker');
  await repo.finish(second,zero,'no_due_work');
  const third=await repo.claim('one-worker');assert.equal(third.bot_id,'a2');await repo.finish(third,zero,'no_due_work');
  assert.equal(await repo.claim('one-worker'),null);
 }finally{await db.close()}
});
test('wake dispatch CAS and immutable execution ownership reject stale or foreign updates',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const goalId=randomUUID();await handoffGoal(db,'a','ta',goalId);
  const c=await repo.claim('node-1');assert.ok(c);
  const goals=await repo.view('ta','a');
  const prepared={action:await repo.planActivity(c,{tokens:10})};assert.ok(prepared.action);
  await assert.rejects(repo.planActivity(c,{}),'the same wake cycle cannot own two live executions');
  assert.equal(await repo.markExecuting({...c,tenant_id:'tb'},prepared.action.id),false);
  assert.equal(await repo.markExecuting(c,prepared.action.id),true);assert.equal(await repo.markExecuting(c,prepared.action.id),false);
  await repo.feedback(c,prepared.action.id,{status:'unknown',summary:'connection lost',effects:[{id:prepared.action.id,status:'unknown'}]});
  assert.equal(await repo.markExecuting(c,prepared.action.id),false,'unknown is never blindly resent');
  await repo.finish(c,{tokens:200,modelCalls:2,toolCalls:1,externalActions:0},'waiting_receipt');
  await repo.finish(c,{tokens:200,modelCalls:2,toolCalls:1,externalActions:0},'waiting_receipt');
  const v=await repo.view('ta','a');assert.equal(v.usage.reserved_tokens,0);assert.equal(v.usage.used_tokens,200);assert.equal((await repo.unconfirmed('ta','a'))[0].id,prepared.action.id);
 }finally{await db.close()}
});
test('expired lease recovers pending effects as unknown and conservatively settles tokens',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const goalId=randomUUID();await handoffGoal(db,'a','ta',goalId);
  await repo.wake('ta','a',2,'handoff-due',0,goalId);
  const c=await repo.claim('old-node');
  c.activationWake=c.wakes.find((wake:any)=>wake.reason==='handoff-due');assert.ok(c.activationWake);
  c.consumeWake=c.activationWake.dedupe_key;
  const out={action:await repo.planActivity(c,{})};assert.ok(out.action);await repo.markExecuting(c,out.action.id);
  // A pre-dispatch reservation survives the process crash as unknown cost.
  await qqExternalBudget(db,{id:'a',tenant_id:'ta'},{workId:out.action.id,epoch:c.epoch,logicalActionId:'fixture-effect',phase:'reserve'});
  await db.query("UPDATE autonomy_settings SET lease_until=now()-interval '1 second' WHERE bot_id='a'");
  await repo.wake('ta','a',2,'recovery',0);const restored=await repo.claim('new-node');assert.ok(restored);
  assert.equal((await db.query('SELECT reason FROM autonomy_cycles WHERE id=$1',[out.action.id]))[0].reason,'lease_expired');
  assert.equal((await repo.view('ta','a')).usage.used_tokens,c.config.cycleTokenBudget);
  assert.equal((await repo.view('ta','a')).usage.external_actions,1);
  assert.equal((await db.query('SELECT usage FROM autonomy_cycles WHERE id=$1',[c.cycleId]))[0].usage.externalActions,1);
  assert.equal(await repo.renew(c),false);
  const [wake]=await db.query("SELECT dedupe_key,extract(epoch FROM due_at-now()) AS wait FROM autonomy_wakes WHERE bot_id='a' AND scope=$1",[goalId]);
  assert.equal(wake.dedupe_key,c.activationWake.dedupe_key);assert.ok(Number(wake.wait)>=299&&Number(wake.wait)<=301);
  assert.ok(!restored.wakes.some((item:any)=>item.dedupe_key===wake.dedupe_key),'unresolved Goal is backed off rather than immediately replayed');
  assert.deepEqual(await db.query('SELECT status,revision FROM autonomy_goals WHERE id=$1',[goalId]),[{status:'active',revision:1}]);
  await repo.finish(c,{tokens:0,modelCalls:0,toolCalls:0,externalActions:0},'activity_completed');
  assert.equal((await db.query('SELECT reason FROM autonomy_cycles WHERE id=$1',[c.cycleId]))[0].reason,'lease_expired','late completion cannot overwrite recovery');
  assert.equal((await db.query("SELECT count(*)::int n FROM autonomy_wakes WHERE bot_id='a' AND dedupe_key=$1",[wake.dedupe_key]))[0].n,1,'late completion cannot consume retained responsibility');
 }finally{await db.close()}
});

test('fresh self wakes do not replay partial or uncertain prior deliveries',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active',rollout:'live'});await repo.applied('ta','a',2);
  const first=await repo.claim('delivery-owner');assert.ok(first);
  const goalOne=randomUUID(),goalTwo=randomUUID();
  await handoffGoal(db,'a','ta',goalOne);await handoffGoal(db,'a','ta',goalTwo,3600000);
  const view=await repo.view('ta','a');
  const out={action:await repo.planActivity(first,{})};assert.ok(out.action);assert.equal(await repo.markExecuting(first,out.action.id),true);
  await repo.feedback(first,out.action.id,{status:'partial',summary:'one confirmed bubble; remaining output canceled before dispatch',effects:[{id:out.action.id+':0',status:'confirmed',receipt:'actual-first-receipt'}]});
  await repo.finish(first,{tokens:100,modelCalls:1,toolCalls:0,externalActions:1},'handoff_executed');
  // A settled partial no longer blocks the target; a distinct uncertain one does.
  await db.query("UPDATE autonomy_goals SET source=jsonb_set(source,'{notBefore}',to_jsonb((extract(epoch from now())*1000)::bigint)) WHERE id=$1",[goalTwo]);
  await repo.wake('ta','a',2,'fixture',0);
  const second=await repo.claim('delivery-owner-2');assert.ok(second);
  const view2=await repo.view('ta','a');
  const next={action:await repo.planActivity(second,{})};assert.ok(next.action);
  assert.equal(await repo.markExecuting(second,next.action.id),true,'a settled partial was treated as a permanently unknown send');
  await repo.feedback(second,next.action.id,{status:'partial',summary:'one confirmed and one uncertain effect',effects:[{id:next.action.id+':0',status:'confirmed',receipt:'actual-next-receipt'},{id:next.action.id+':1',status:'unknown'}]});
  await repo.finish(second,{tokens:100,modelCalls:1,toolCalls:0,externalActions:2},'waiting_receipt');
  await db.query("UPDATE autonomy_goals SET source=jsonb_set(source,'{notBefore}',to_jsonb((extract(epoch from now())*1000)::bigint)) WHERE id=$1",[goalOne]);
  await repo.wake('ta','a',2,'fixture',0);
  const third=await repo.claim('delivery-owner-3');assert.ok(third);
  const view3=await repo.view('ta','a');
  const blocked={action:await repo.planActivity(third,{})};assert.ok(blocked.action);
  assert.equal(await repo.markExecuting(third,blocked.action.id),true,'a fresh self wake is not a replay of the uncertain send; step recovery keeps its original identity');
  assert.equal(await repo.markExecuting(first,out.action.id),false,'settled actions must never be replayed');
  assert.deepEqual((await repo.unconfirmed('ta','a')).map((a:any)=>a.id),[next.action.id]);
 }finally{await db.close()}
});

test('expired, missing or far-future health cannot renew work or resume an offline autonomous state',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);const claim=await repo.claim('fresh-health');assert.ok(claim);
  for(const health of [{sampledAt:new Date(Date.now()-120000).toISOString(),protocol:{online:true}},{sampledAt:new Date(Date.now()+600000).toISOString(),protocol:{online:true}},{protocol:{online:true}}]){
   await db.query("UPDATE bots SET health=$1 WHERE id='a'",[JSON.stringify(health)]);
   assert.equal(await repo.renew(claim),false,'stale online flags renewed the effect permit');
   await repo.suspendOffline();assert.equal((await repo.view('ta','a')).settings.state,'suspended_offline');assert.equal(await repo.claim('stale-claim'),null);
  }
  await db.query("UPDATE bots SET health=$1 WHERE id='a'",[JSON.stringify({sampledAt:new Date().toISOString(),protocol:{online:true}})]);await repo.suspendOffline();
  assert.equal((await repo.view('ta','a')).settings.state,'ready');assert.equal((await db.query('SELECT * FROM commands')).length,0);
 }finally{await db.close()}
});

test('login recovery atomically restores one wake after an offline cycle ends, without restarting QQ or passive work',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);const claim=await repo.claim('before-offline');assert.ok(claim);
  const goalId=randomUUID();await handoffGoal(db,'a','ta',goalId,3600000);
  await db.query("UPDATE bots SET desired_state='offline' WHERE id='a'");await repo.suspendOffline();await repo.finish(claim,{tokens:200,modelCalls:1,toolCalls:0,externalActions:0},'ownership_changed');
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a'")).length,0);
  await db.query("UPDATE bots SET desired_state='running',health=$1 WHERE id='a'",[JSON.stringify({protocol:{online:true},sampledAt:new Date().toISOString()})]);
  const wake=repo.wake.bind(repo);repo.wake=async()=>{throw new Error('controlled wake persistence failure')};
  await assert.rejects(repo.suspendOffline(),/controlled wake persistence failure/);assert.equal((await repo.view('ta','a')).settings.state,'suspended_offline','ready committed before its wake');repo.wake=wake;
  await Promise.all([repo.suspendOffline(),new AutonomyRepository(db).suspendOffline()]);
  const view=await repo.view('ta','a'),wakes=await db.query("SELECT reason,epoch FROM autonomy_wakes WHERE bot_id='a'");
  assert.equal(view.settings.state,'ready');assert.equal(view.goals.length,1);assert.equal(view.goals[0].status,'active');assert.deepEqual(wakes,[{reason:'online-resumed',epoch:2}]);
  const next=await repo.claim('after-login');assert.ok(next,'the future handoff deadline still owns the next wake');assert.equal((await repo.view('ta','a')).usage.used_tokens,200);
  await repo.suspendOffline();assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a'")).length,1,'login wake remains leased until completion');
  await repo.finish(next,{tokens:0,modelCalls:0,toolCalls:0,externalActions:0},'no_due_work');
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a'")).length,0);assert.equal(await repo.claim('duplicate-login'),null);assert.equal((await db.query('SELECT * FROM commands')).length,0);
  await repo.configure('ta','a',2,{mode:'passive'});await db.query("UPDATE bots SET desired_state='offline' WHERE id='a'");await repo.suspendOffline();await db.query("UPDATE bots SET desired_state='running' WHERE id='a'");await repo.suspendOffline();
  const passive=await repo.view('ta','a');assert.equal(passive.settings.state,'disabled');assert.equal(passive.goals[0].status,'paused_mode');assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a'")).length,0);
 }finally{await db.close()}
});

test('goal slots free on settle or abandon so accepted handoffs keep flowing',async()=>{
 const{db,repo}=await fixture();try{
  await db.query("INSERT INTO bot_config_revisions(bot_id,revision,config) SELECT id,revision,$1 FROM bots ON CONFLICT(bot_id,revision) DO UPDATE SET config=excluded.config",[JSON.stringify({behavior:{ownerUin:'12345678'}})]);
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const bot=(await repo.policies()).find(b=>b.bot_id==='a')!;
  const request=(id:string)=>({id,tenantId:'ta',botId:'a',epoch:2,generation:bot.generation,revision:bot.revision,eventId:'true-event',scope:'private:23456789',senderId:'23456789',at:Date.now(),objective:'read actual state later',delaySeconds:0});
  const ids=Array.from({length:MAX_CURRENT_GOALS},()=>randomUUID());
  for(const id of ids)assert.equal((await repo.acceptHandoff(bot,request(id))).status,'accepted');
  assert.equal((await repo.acceptHandoff(bot,request(randomUUID()))).reason,'active_goal_limit');
  const identity={id:'a',tenant_id:'ta',generation:bot.generation,revision:bot.revision};
  const audience={scope:'private:23456789',senderId:'23456789'};
  const goal=(await repo.view('ta','a')).goals.find(g=>g.id===ids[0]);
  const settle=await repo.updateGoal(identity,audience,{goalId:goal.id,expectedRevision:goal.revision,changes:{status:'completed',progress:'delivered the actual result'}});
  assert.equal(settle.status,'updated');
  assert.equal((await repo.acceptHandoff(bot,request(randomUUID()))).status,'accepted','completed goal freed its slot');
  assert.equal((await repo.updateGoal(identity,audience,{goalId:ids[1],expectedRevision:1,changes:{status:'abandoned'}})).status,'updated');
  assert.equal((await repo.updateGoal(identity,audience,{goalId:randomUUID(),expectedRevision:1,changes:{status:'abandoned'}})).reason,'goal_not_authorized');
  assert.equal((await repo.updateGoal(identity,audience,{goalId:goal.id,expectedRevision:settle.goal.revision,changes:{status:'completed'}})).reason,'goal_terminal');
 }finally{await db.close()}
});

test('inner-owned capability migration removes outer grants once and preserves modes, goals and receipts',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active',rollout:'live'});
  await repo.configure('tb','b',1,{mode:'passive'});
  const before=await db.query('SELECT * FROM autonomy_settings ORDER BY bot_id');
  await db.query("UPDATE autonomy_settings SET config=config||'{\"capabilities\":[]}'::jsonb");
  const goals=await db.query('SELECT * FROM autonomy_goals'),usage=await db.query('SELECT * FROM autonomy_daily_usage');
  const historic=await readFile(new URL('../packages/database/migrations/006_autonomous_lifecycle.sql',import.meta.url),'utf8');
  await db.query(historic.slice(historic.indexOf('CREATE TABLE autonomy_actions('),historic.indexOf('CREATE TABLE autonomy_wakes(')));
  await db.query("ALTER TABLE autonomy_settings ADD COLUMN IF NOT EXISTS wait JSONB NOT NULL DEFAULT '{}'");
  const sql=await readFile(new URL('../packages/database/migrations/008_inner_owned_capabilities.sql',import.meta.url),'utf8');
  await db.transaction(async tx=>{await tx.query(sql)});
  const after=await db.query('SELECT * FROM autonomy_settings ORDER BY bot_id');
  for(let i=0;i<after.length;i++){assert.equal('capabilities' in after[i].config,false);assert.equal(after[i].epoch,before[i].epoch+1);assert.deepEqual(after[i].config,before[i].config)}
  assert.deepEqual(await db.query('SELECT * FROM autonomy_goals'),goals);assert.deepEqual(await db.query('SELECT * FROM autonomy_daily_usage'),usage);
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='a'")).length,1);
  assert.equal((await db.query("SELECT * FROM autonomy_wakes WHERE bot_id='b'")).length,0);
  await db.transaction(async tx=>{await tx.query(sql)});assert.deepEqual(await db.query('SELECT * FROM autonomy_settings ORDER BY bot_id'),after,'rerun must not invalidate the next epoch');
 }finally{await db.close()}
});


test('finalized-cycle executing orphan becomes receipt-only unknown, with tenant and live-cycle fences',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const id=randomUUID();await handoffGoal(db,'a','ta',id);
  const claim=await repo.claim('orphan-owner');assert.ok(claim);
  const action=({action:await repo.planActivity(claim,{})}).action;assert.ok(action);
  assert.equal(await repo.markExecuting(claim,action.id),true);
  assert.equal((await repo.unconfirmed('ta','a')).length,0,'a live execution is not an orphan');
  await repo.finish(claim,{tokens:0,modelCalls:0,toolCalls:0,externalActions:0},'fixture_feedback_lost');
  assert.equal((await repo.unconfirmed('tb','a')).length,0,'wrong tenant cannot recover another action');
  const pending=await repo.unconfirmed('ta','a');assert.deepEqual(pending.map((a:any)=>a.id),[action.id]);
  assert.equal((await db.query('SELECT decision FROM autonomy_cycles WHERE id=$1',[action.id]))[0].decision.receiptPending,true);
  assert.equal(await repo.markExecuting(claim,action.id),false,'receipt recovery must never replay');
  await repo.receiptChecked({bot_id:'a',tenant_id:'ta'},pending[0]);
  assert.equal((await repo.unconfirmed('ta','a')).length,0,'unresolved receipt uses existing backoff');
 }finally{await db.close()}
});


test('chat cancellation projection abandons only its source-bound goal and preserves unknown evidence',async()=>{
 const{db,repo}=await fixture();try{
  await repo.configure('ta','a',1,{mode:'active'});await repo.applied('ta','a',2);
  const id=randomUUID();await handoffGoal(db,'a','ta',id);
  const c=await repo.claim('cancel-owner');const action=({action:await repo.planActivity(c,{})}).action;assert.ok(action);
  await repo.markExecuting(c,action.id);
  await repo.feedback(c,action.id,{status:'unknown',summary:'external ACK unknown',effects:[{id:'original-effect',status:'unknown'}]});
  const request={id,botId:'a',tenantId:'ta',scope:'private:23456789',senderId:'23456789',eventId:'true-event'};
  await repo.reconcileCancellations({bot_id:'a',tenant_id:'tb'},[request]);
  await repo.reconcileCancellations({bot_id:'a',tenant_id:'ta'},[{...request,eventId:'forged-event'}]);
  assert.equal((await repo.view('ta','a')).goals[0].status,'active');
  await repo.reconcileCancellations({bot_id:'a',tenant_id:'ta'},[request]);
  assert.equal((await repo.view('ta','a')).goals[0].status,'abandoned');
  const saved=(await db.query('SELECT decision FROM autonomy_cycles WHERE id=$1',[action.id]))[0];
  assert.equal(saved.decision.receiptPending,true);assert.equal(JSON.stringify(saved).includes('original-effect'),false,'receipt content remains with original Work');
 }finally{await db.close()}
});

test('budget migration upgrades the default pair once without lifting daily or custom budgets',async()=>{
 const {db,repo}=await fixture();
 try{
  const old={mode:'active',cycleTokenBudget:500000,activityTokenBudget:500000};
  await repo.configure('ta','a',1,old);
  await repo.configure('tb','b',1,{...old,dailyTokenBudget:600000});
  const migrate=await readFile('packages/database/migrations/026_autonomy_default_budget.sql','utf8');
  await db.query(migrate);
  const settings=async()=>db.query('SELECT config FROM autonomy_settings ORDER BY bot_id');
  const [a,b]=await settings();
  assert.equal(a.config.cycleTokenBudget,1000000);assert.equal(a.config.activityTokenBudget,1000000);
  assert.equal(b.config.cycleTokenBudget,500000);assert.equal(b.config.dailyTokenBudget,600000);
  await repo.configure('tb','b',2,{...old,activityTokenBudget:40000});
  const before=await settings();await db.query(migrate);assert.deepEqual(await settings(),before);
 }finally{await db.close()}
});
