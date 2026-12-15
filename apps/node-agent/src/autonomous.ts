import {scheduleCompletion} from '../../../packages/database/autonomy-wakes.js';
import {BilibiliTools} from '../../../packages/database/bilibili-tools.js';
import type {RuntimeCall} from '../../../packages/shared/runtime-client.js';
import {externalCount} from '../../../packages/database/external-action-budget.js';
import {randomUUID} from 'node:crypto';
import type {Sql} from '../../../packages/database/index.js';
import {AutonomyRepository,AutonomyConflict} from '../../../packages/database/autonomous.js';
import {AutonomyConfigSchema,type InternalWork} from '../../../packages/contracts/autonomous.js';
import {runtimeStatus} from '../../../packages/shared/runtime-status.js';

/** Usage reconciliation classes. A charge records where its numbers came
 * from: an actual reported usage, an estimate the inner runtime returned, or
 * an unknown request whose reserved ceiling was applied instead of zero.
 * Repeated results for the same request never charge twice. */
export type UsageCharge={requestId:string;kind:string;source:'actual'|'estimated'|'unknown';estimateReason?:'execution_outcome_unknown'|'missing_model_usage'|'invalid_model_usage';tokens:number;modelCalls:number;toolCalls:number;externalActions:number;reported:{tokens:boolean;modelCalls:boolean;toolCalls:boolean}};
type Usage={tokens:number;modelCalls:number;toolCalls:number;externalActions:number;conservative?:boolean;charges?:UsageCharge[]};
const emptyUsage=():Usage=>({tokens:0,modelCalls:0,toolCalls:0,externalActions:0});
const notStarted=(objective:string)=>({status:'canceled',stopReason:'not_started',summary:'目标资料读取或执行前准备失败，尚未派发；保留原任务责任供合法重试',effects:[],evidence:[],unfinished:[objective],continuationAccepted:false,usage:emptyUsage()});
function online(bot:any){return runtimeStatus(bot).online}
function cycleTokens(claim:any):number{return claim.tokenLimit??claim.config.cycleTokenBudget}

export type FaultClass='auth'|'rate_limit'|'protocol'|'network'|'contract'|'identity'|'decision'|'unknown';
/** Deterministic failure classes stay separated so one broken account never
 * reads as model idleness; fault details stay with their cycle ledger. */
export function classifyFault(error:unknown):{reason:string;faultClass:FaultClass}{
 const issues=(error as any)?.issues;
 if(Array.isArray(issues))return{reason:'decision_contract:'+issues.slice(0,4).map((issue:any)=>issue.path.join('.')+':'+issue.code).join(','),faultClass:'decision'};
 if(error instanceof AutonomyConflict)return{reason:'decision_conflict',faultClass:'decision'};
 const message=String((error as any)?.message||error);
 const ipc=/^autonomous_ipc_(\d{3})$/.exec(message);
 if(ipc){const status=Number(ipc[1]);return{reason:message,faultClass:status===401||status===403?'auth':status===429?'rate_limit':'protocol'}}
 if(message==='missing_model_usage'||message==='invalid_model_usage')return{reason:message,faultClass:'contract'};
 if(message==='runtime_identity_changed')return{reason:message,faultClass:'identity'};
 if(/TimeoutError|AbortError/i.test(String((error as any)?.name||''))||/timeout|fetch failed|ECONN|ENOTFOUND|EAI_AGAIN|socket hang up|network/i.test(message))return{reason:'runtime_network_failed',faultClass:'network'};
 return{reason:'runtime_or_decision_failed',faultClass:'unknown'};
}

/** A spoken sentence is task content, not an authoritative transport result.
 * Project old and current records consistently without rewriting the ledger.
 */
export function taskResultFacts(kind:string,result:any,limit=350){
 if(!result)return null;
 const effects=Array.isArray(result.effects)?result.effects:[];
 const confirmed=effects.filter((e:any)=>e.status==='confirmed').length,unknown=effects.filter((e:any)=>e.status==='unknown').length;
 const summary=kind==='message'?`协议投递：确认${confirmed}，不明${unknown}；状态${result.status}。是否完成任务需核对消息内容。`:String(result.summary||'');
 const response=kind==='message'?String(result.response??(confirmed?result.summary||'':'' )).slice(0,limit):undefined;
 const reason=kind==='message'&&!effects.length?String(result.summary||'').slice(0,200):undefined;
 return{summary:summary.slice(0,limit),response,reason,stopReason:String(result.stopReason||'').slice(0,120),effects,contextScope:result.contextScope};
}

/** One shared scheduler. PostgreSQL owns clocks and work; Python owns execution.
 * Only coalesced service wakes activate the main AI; Goal semantics never
 * select an execution plan or dispatch a message from this scheduler. */
export class AutonomyCoordinator {
 readonly tools:BilibiliTools;readonly repo:AutonomyRepository;readonly owner='autonomy-'+randomUUID();
 timer?:NodeJS.Timeout;heartbeatTimer?:NodeJS.Timeout;heartbeatTask?:Promise<void>;closed=false;busy=false;active?:{claim:any;actionId?:string;feedbackVersion?:number;task:Promise<void>};
 private policyCursor=0;
 private policySerial=0;
 private events=new Map<string,number>();private sampled=new Map<string,{at:number;revision:number;generation:number;retryAt:number}>();
 constructor(public db:Sql,private call:RuntimeCall){this.repo=new AutonomyRepository(db,call);this.tools=new BilibiliTools(db,call)}
 start(){if(this.timer||this.closed)return;this.timer=setInterval(()=>void this.tick().catch(()=>{}),5000);this.timer.unref();this.heartbeatTimer=setInterval(()=>void this.heartbeat(),4000);this.heartbeatTimer.unref();void this.tick().catch(()=>{})}
 async heartbeat(){
  if(this.closed||this.heartbeatTask||!this.active)return;
  const active=this.active;
  const task=(async()=>{if(await this.repo.renew(active.claim)&&this.active===active&&!this.closed)await this.call(active.claim,'policy',await this.policy(active.claim,active.claim.cycleId,active.actionId),2000)})().catch(()=>{});
  this.heartbeatTask=task;try{await task}finally{if(this.heartbeatTask===task)this.heartbeatTask=undefined}
 }
 async stop(){this.closed=true;if(this.timer)clearInterval(this.timer);if(this.heartbeatTimer)clearInterval(this.heartbeatTimer);this.timer=undefined;this.heartbeatTimer=undefined;await this.heartbeatTask;while(this.busy)await new Promise(resolve=>setTimeout(resolve,10));const active=this.active;if(active){await this.call(active.claim,'cancel',{},2000).catch(()=>{});await active.task.catch(()=>{})}}
 private async policy(bot:any,cycleId='',actionId=''){
  const issuedAt=this.policySerial=Math.max(Date.now(),this.policySerial+1);
  return{tenantId:bot.tenant_id,botId:bot.bot_id,epoch:bot.epoch,generation:bot.generation,revision:bot.revision,config:AutonomyConfigSchema.parse(bot.config),observedThrough:Number(bot.observation?.at||0),latestFeedback:bot.observation?.latestFeedback||(bot.observation?.phase==='foreground_result'?bot.observation:undefined),issuedAt,until:Date.now()+14000,cycleId,actionId};
 }
 private async freshSnapshot(bot:any){
  const snapshot=await this.call(bot,'snapshot',{},3000);
  await this.repo.reconcileCancellations(bot,Array.isArray(snapshot.canceledHandoffs)?snapshot.canceledHandoffs:[]);
  const terminalTasks=await this.repo.reconcileAgreements(bot,Array.isArray(snapshot.agreementStates)?snapshot.agreementStates:[]);
  if(terminalTasks.length)await this.call(bot,'agreement_tasks',{epoch:bot.epoch,states:terminalTasks},2000);
  for(const request of (Array.isArray(snapshot.pendingHandoffs)?snapshot.pendingHandoffs:[]).slice(0,16)){
   const receipt=await this.repo.acceptHandoff(bot,request);
   await this.call(bot,'handoff_ack',{epoch:bot.epoch,id:request.id,receipt},2000);
  }
  await this.repo.latestFeedback(bot,snapshot.foregroundFeedback||(snapshot.event?.phase==='foreground_result'?snapshot.event:null));
  const at=Number(snapshot.event?.at||0);
  if(at>(this.events.get(bot.bot_id)||0)){
   await this.repo.event(bot,at,snapshot.event,Number(snapshot.nextEventCheckSeconds||bot.config.minSleepSeconds));
   this.events.set(bot.bot_id,at);
  }
  return snapshot;
 }
 async tick(){
  if(this.closed||this.busy)return;this.busy=true;
  try{
   await this.repo.suspendOffline();
   const all=await this.repo.policies();
   const owner=all.find(bot=>bot.bot_id===this.active?.claim.bot_id);
   const others=all.filter(bot=>bot!==owner);
   const policies=owner?[owner]:[];
   for(let n=0;n<Math.min(8,others.length);n++)policies.push(others[(this.policyCursor+n)%others.length]);
   if(others.length)this.policyCursor=(this.policyCursor+8)%others.length;
   // Slow/offline members do not monopolize renewal or discovery of due work.
   // A single process-wide heartbeat renews in-flight work independently.
   await Promise.all(policies.map(async bot=>{
    if(this.closed)return;
    if(!online(bot)){if(bot.config.mode==='passive')await this.repo.applied(bot.tenant_id,bot.bot_id,bot.epoch);return}
    const owned=this.active?.claim.bot_id===bot.bot_id?this.active:undefined;
    const current=owned&&owned.claim.epoch===bot.epoch&&owned.claim.generation===bot.generation&&owned.claim.revision===bot.revision&&online(bot)&&await this.repo.renew(owned.claim);
    try{
     const installed=await this.call(bot,'policy',await this.policy(bot,current?owned.claim.cycleId:'',current?owned.actionId:''),2000);
     await this.repo.applied(bot.tenant_id,bot.bot_id,bot.epoch);
     const sampled=this.sampled.get(bot.bot_id),revisionChanged=sampled?.revision!==bot.revision||sampled?.generation!==bot.generation;
     const retryAt=installed?.modelRetrySeconds>0?Date.now()+installed.modelRetrySeconds*1000:0;
     if(sampled&&!revisionChanged&&!installed?.pendingHandoffs&&Date.now()-sampled.at<30000){sampled.retryAt=retryAt;return}
     // A config revision may re-enable model-origin work whose disabled wake
     // was already consumed. Reuse discovery sampling, not a new polling loop.
     if(revisionChanged&&bot.config.mode==='active')await this.repo.rearmHandoffs(bot.tenant_id,bot.bot_id,bot.epoch);
     this.sampled.set(bot.bot_id,{at:Date.now(),revision:bot.revision,generation:bot.generation,retryAt});
     for(const pending of await this.repo.unconfirmed(bot.tenant_id,bot.bot_id)){
      const receipt=await this.call(bot,'receipt',{id:pending.id},4000).catch(()=>null);
      if(receipt?.result&&receipt.result.status!=='unknown'){
       if(receipt.result.continuationAccepted===true){
        const [cycle]=await this.db.query('SELECT decision FROM autonomy_cycles WHERE id=$1 AND bot_id=$2 AND tenant_id=$3',[pending.id,bot.bot_id,bot.tenant_id]);
        if(cycle?.decision?.continuation)await this.settleToolContinuation({...bot,cycleId:pending.id},{continuation:cycle.decision.continuation},'done');
       }
       await this.repo.feedback({...bot,cycleId:pending.cycle_id},pending.id,receipt.result);
       if((receipt.result.effects||[]).some((effect:any)=>effect.status==='unknown'))await this.repo.receiptChecked(bot,pending);
      }
      else if(receipt&&receipt.active===false&&pending.kind==='research'&&!(receipt.effects||[]).length)await this.repo.feedback({...bot,cycleId:pending.cycle_id},pending.id,{...pending.result,status:'blocked',summary:'只读任务已不在执行；没有对外副作用，结束等待并重新评估。',stopReason:'read_execution_interrupted',effects:[],unfinished:[pending.objective]});
      else await this.repo.receiptChecked(bot,pending);
     }
     // Querying an existing receipt grants no new effect. Keep settling old
     // actions after a mode switch, without waking a model or restarting QQ.
     if(bot.config.mode!=='active')return;
     await this.freshSnapshot(bot);
     await this.repo.scheduleActivity(bot);
    }catch{
     // No fresh permit means no effects, even if a model call is still running.
     if(bot.config.mode==='passive'&&!online(bot))await this.repo.applied(bot.tenant_id,bot.bot_id,bot.epoch);
    }
   }));
   if(this.active||this.closed)return;
   // A tick samples at most eight other members. Keep the last heartbeat
   // hint for members outside this batch; a new generation never inherits it.
   const cooling=all.filter(bot=>{
    const sample=this.sampled.get(bot.bot_id);
    return sample&&sample.generation===bot.generation&&sample.revision===bot.revision&&sample.retryAt>Date.now();
   }).map(bot=>bot.bot_id);
   const claim=await this.repo.claim(this.owner,cooling);if(!claim)return;
   const active={claim,actionId:undefined as string|undefined,task:Promise.resolve()};this.active=active;
   active.task=this.cycle(active).catch(async()=>{
    // Unreturned model usage is deliberately charged at the reserved ceiling.
    // Due handoff work keeps a wake so a later cycle can rediscover it.
    claim.retrySeconds=30;
    await this.repo.finish(claim,{tokens:cycleTokens(claim),modelCalls:claim.config.cycleModelCalls,toolCalls:0,externalActions:0},'runtime_unavailable').catch(()=>{});
   }).finally(()=>{if(this.active===active)this.active=undefined});
  }finally{this.busy=false}
 }
 private async settleToolContinuation(claim:any,action:any,status:'done'|'unknown'|'pending'){
  const {id,owner}=action.continuation;
  await this.tools.acknowledgeCompletion(claim,id,owner,status,claim.cycleId);
  if(status==='pending')await scheduleCompletion(this.db,{tenantId:claim.tenant_id,botId:claim.bot_id,epoch:claim.epoch,jobId:id},true);
 }
 private deadline(claim:any,usage:Usage){
  // A finite identity horizon covers all remaining bounded steps. Runtime
  // inactivity is checked between actual model/tool results, not cycle age.
  const steps=Math.max(1,claim.config.cycleModelCalls-usage.modelCalls+claim.config.cycleToolCalls-usage.toolCalls+1);
  return Date.now()+claim.config.cycleSeconds*1000*steps;
 }
 private work(active:{claim:any;feedbackVersion?:number},usage:Usage,id:string,deadline:number):InternalWork{
  const c=active.claim;return{id,tenantId:c.tenant_id,botId:c.bot_id,epoch:c.epoch,generation:c.generation,revision:c.revision,cycleId:c.cycleId,principal:'autonomous-service',feedbackVersion:active.feedbackVersion||0,expiresAt:deadline,
   budget:{modelCalls:Math.max(0,c.config.cycleModelCalls-usage.modelCalls),toolCalls:Math.max(0,c.config.cycleToolCalls-usage.toolCalls),tokens:Math.max(0,cycleTokens(c)-usage.tokens),seconds:c.config.cycleSeconds,externalActions:Math.max(0,c.config.cycleExternalActions-usage.externalActions)}};
 }
 private charge(usage:Usage,requestId:string,kind:string,result:any){
  // Idempotent per request: a repeated result (retry racing a receipt, a
  // re-delivered feedback) must not bill the same consumption twice.
  if(usage.charges?.some(c=>c.requestId===requestId&&c.kind===kind))return;
  const record=(source:UsageCharge['source'],values:Omit<UsageCharge,'requestId'|'kind'|'source'>)=>{
   usage.charges=[...(usage.charges||[]),{requestId,kind,source,...values}].slice(-64)};
  const raw=result?.usage;
  const reported=(name:string)=>Boolean(raw&&Number.isSafeInteger(raw[name])&&raw[name]>=0);
  if(!raw){
   record('unknown',{tokens:0,modelCalls:0,toolCalls:0,externalActions:0,reported:{tokens:false,modelCalls:false,toolCalls:false}});
   throw new Error('missing_model_usage');
  }
  for(const name of ['tokens','modelCalls','toolCalls'] as const){const value=raw[name];if(!Number.isSafeInteger(value)||value<0)throw new Error('invalid_model_usage')}
  const effects=(result.effects||[]).filter((e:any)=>e.status==='confirmed'||e.status==='unknown');
  // Versioned results preserve historical physical accounting. A new chat
  // action owns its OutputPlan; every bubble still has a separate receipt.
  const externalActions=result.actionUnitVersion===2?new Set(effects.map((e:any)=>e.logicalActionId||e.id)).size:effects.length;
  for(const name of ['tokens','modelCalls','toolCalls'] as const)usage[name]+=raw[name];
  usage.externalActions+=externalActions;
  const source:UsageCharge['source']=raw.estimated?'estimated':'actual';
  if(source==='estimated')usage.conservative=true;
  const estimateReason=source==='estimated'&&['execution_outcome_unknown','missing_model_usage','invalid_model_usage'].includes(raw.estimateReason)?raw.estimateReason:undefined;
  record(source,{...(estimateReason?{estimateReason}:{}),tokens:raw.tokens,modelCalls:raw.modelCalls,toolCalls:raw.toolCalls,externalActions,reported:{tokens:reported('tokens'),modelCalls:reported('modelCalls'),toolCalls:reported('toolCalls')}});
 }
 /** Wake only; existing transport owners still settle in-flight receipts and budgets. */
 private async cycle(active:{claim:any;actionId?:string;feedbackVersion?:number}){
  const c=active.claim,config=c.config,tokenBudget=cycleTokens(c),usage=emptyUsage();let deadline=this.deadline(c,usage);
  let reason='no_due_work',sleep=0,feedback:any=null,faultContext:any=undefined;
  try{
   step: if(!this.closed){
    if(!await this.repo.renew(c)){reason='ownership_changed';break step}
    deadline=this.deadline(c,usage);
    active.actionId=undefined;await this.call(c,'policy',await this.policy(c,c.cycleId),2000);
    const fresh=await this.freshSnapshot(c);
    if(fresh.foregroundBusy){reason='foreground_work_busy';sleep=15;break step}
    active.feedbackVersion=Number(fresh.feedbackVersion||0);
    const completed=await this.tools.completion(c,'autonomous',c.epoch,c.cycleId);
    let continuation:any;
    try{continuation=await this.repo.planToolContinuation(c,usage,completed)}
    catch(error){if(completed)await this.tools.acknowledgeCompletion(c,completed.id,completed.owner,'pending',c.cycleId);throw error}
    if(completed&&!continuation)await this.tools.acknowledgeCompletion(c,completed.id,completed.owner,'pending',c.cycleId);
    if(continuation){
     if(!await this.repo.markExecuting(c,continuation.id,deadline)){await this.settleToolContinuation(c,continuation,'pending');reason='continuation_invalidated';break step}
     active.actionId=continuation.id;
     const work=this.work(active,usage,continuation.id,deadline);
     let result:any,executeStarted=false;
     try{
      await this.call(c,'policy',await this.policy(c,c.cycleId,continuation.id),2000);
      executeStarted=true;result=await this.call(c,'execute',{work,action:{...continuation}},Math.max(1000,deadline-Date.now()+2000));
      if(typeof result.continuationAccepted!=='boolean')result={...result,status:'unknown',summary:'续接缺少主Journal接收确认；保留原回执供核对，不重复派发'};
      await this.settleToolContinuation(c,continuation,result.continuationAccepted===true?'done':result.continuationAccepted===false?'pending':'unknown');
     }catch{
      if(!executeStarted){
       result=notStarted(continuation.objective);
       await this.settleToolContinuation(c,continuation,'pending');
      }else{
      await this.call(c,'cancel',{},2000).catch(()=>{});
      const receipt=await this.call(c,'receipt',{id:continuation.id},2000).catch(()=>null);
      // A durable original receipt may settle the race. An absent receipt does
      // not prove no model ran; retain unknown instead of replaying the effect.
      result=receipt?.result||{status:'unknown',summary:'异步结果续接回执未知；保留原结果和责任，不重复派发',effects:receipt?.effects||[],evidence:[],unfinished:[continuation.objective],usage:{tokens:work.budget.tokens,modelCalls:work.budget.modelCalls,toolCalls:work.budget.toolCalls,estimated:true}};
      if(typeof result.continuationAccepted!=='boolean')result={...result,status:'unknown'};
      await this.settleToolContinuation(c,continuation,receipt?.result&&result.continuationAccepted===true?'done':receipt?.result&&result.continuationAccepted===false?'pending':'unknown');
      }
     }
     if(!result.usage||['tokens','modelCalls','toolCalls'].some(name=>!Number.isSafeInteger(result.usage[name])||result.usage[name]<0))result={...result,usage:{tokens:work.budget.tokens,modelCalls:work.budget.modelCalls,toolCalls:work.budget.toolCalls,estimated:true}};
     this.charge(usage,continuation.id,'execute',result);usage.externalActions=await externalCount(this.db,c.cycleId);await this.repo.feedback(c,continuation.id,result);
     reason='tool_continuation_'+result.status;break step;
    }
    if(fresh.proactiveEnabled===false){reason='autonomy_disabled';sleep=300;break step}
    // Recheck after claiming. A real chat may have failed since the policy
    // heartbeat. Tool receipts, operator wakes and first reminders stay live.
    const triggers=c.wakes.filter((w:any)=>(w.reason==='activity'&&config.activityEnabled)||w.reason==='handoff-due'||w.reason==='operator-wake');
    const trigger=triggers.find((w:any)=>!(fresh.modelRetrySeconds>0&&w.waits_for_model));
    if(!trigger&&triggers.length){reason='model_backoff';sleep=15;break step}
    if(trigger&&usage.modelCalls===0){
      c.activationWake=trigger;
      const action=await this.repo.planActivity(c,usage);
      if(!action){reason='goal_wake_obsolete';c.consumeWake=trigger.dedupe_key;break step}
      const work=this.work(active,usage,action.id,deadline);
      work.budget.modelCalls=Math.min(work.budget.modelCalls,config.activityModelCalls);
      work.budget.toolCalls=Math.min(work.budget.toolCalls,config.activityToolCalls);
      work.budget.tokens=Math.min(work.budget.tokens,config.activityTokenBudget);
      work.budget.externalActions=Math.min(work.budget.externalActions,config.activityExternalActions);
      let executeStarted=false;
      try{
       await this.call(c,'policy',await this.policy(c,c.cycleId,action.id),2000);
       // A cancellation or reschedule may have committed while policy was in flight.
       // Claim the exact timer immediately before dispatch, with no intervening await.
       if(!await this.repo.markExecuting(c,action.id,deadline)){
        await this.repo.cancelPlanned(c,action.id,'自主时刻身份或排期变化');
        reason='action_invalidated';break step;
       }
       active.actionId=action.id;
       executeStarted=true;feedback=await this.call(c,'execute',{work,action:{...action,activationTrigger:trigger.reason,autonomousMoment:true,outerDecision:{at:new Date().toISOString(),reason:'autonomous_moment',cycleId:c.cycleId}}},Math.max(1000,deadline-Date.now()+2000))}
      catch(error){
       const fault=classifyFault(error);
       faultContext={class:fault.faultClass,reason:fault.reason,phase:'activity_execute',operation:(error as any)?.runtimeOperation,configRevision:c.revision,epoch:c.epoch,generation:c.generation,at:Date.now()};
       if(!executeStarted)feedback=notStarted(action.objective);
       else{
       await this.call(c,'cancel',{},2000).catch(()=>{});
       const receipt=await this.call(c,'receipt',{id:action.id},2000).catch(()=>null);
       feedback=receipt?.result||{status:'unknown',summary:'自主活动结果未知；保留回执，不重复派发',effects:receipt?.effects||[],evidence:[],unfinished:[],usage:{tokens:work.budget.tokens,modelCalls:work.budget.modelCalls,toolCalls:work.budget.toolCalls,estimated:true,estimateReason:'execution_outcome_unknown'}};
       }
      }
      if(!feedback.usage||['tokens','modelCalls','toolCalls'].some(name=>!Number.isSafeInteger(feedback.usage[name])||feedback.usage[name]<0)){
       const usageReason=feedback.usage?'invalid_model_usage':'missing_model_usage';
       faultContext??={class:'contract',reason:usageReason,phase:'activity_execute',configRevision:c.revision,epoch:c.epoch,generation:c.generation,at:Date.now()};
       feedback={...feedback,usage:{tokens:work.budget.tokens,modelCalls:work.budget.modelCalls,toolCalls:work.budget.toolCalls,estimated:true,estimateReason:usageReason}};
      }
      // The returned model usage is authoritative even if receipt enrichment fails.
      this.charge(usage,action.id,'execute',feedback);
      try{feedback=await this.repo.withExternalEffects(c,action.id,feedback)}
      catch(error){feedback={...feedback,status:'unknown',stopReason:'effect_reconciliation_pending'};faultContext??={...classifyFault(error),phase:'effect_reconciliation',operation:(error as any)?.runtimeOperation,at:Date.now()}}
      usage.externalActions=await externalCount(this.db,c.cycleId);await this.repo.feedback(c,action.id,feedback);
      reason=faultContext?.reason||(feedback.status==='completed'?'activity_completed':feedback.status==='canceled'?'activity_canceled':'activity_'+feedback.status);
      sleep=feedback.stopReason==='not_started'||feedback.continuationAccepted===false?30:config.activityIntervalMinutes*60;
    }
   }
   // An unknown execution may reserve the full ceiling. That accounting is
   // not evidence that budget exhaustion caused the execution failure.
   if(!faultContext&&(usage.modelCalls>=config.cycleModelCalls||usage.tokens>=tokenBudget)){reason='budget_exhausted';sleep=15}
  }catch(error){
   // Unknown model work was charged at its IPC boundary. A rejected decision
   // with returned usage must retain the known cost, not invent a full bill.
   const fault=classifyFault(error);
   reason=fault.reason;
   // A failed request is an explicit error backoff, never a model rest choice.
   sleep=30;
   faultContext={class:fault.faultClass,operation:(error as any)?.runtimeOperation,configRevision:c.revision,epoch:c.epoch,generation:c.generation,at:Date.now()};
  }finally{
   // Unfinished due goals retain their task wake. Timed activity owns exactly
   // one separate wake, never a backlog or a fast retry/model polling loop.
   if(c.activationWake&&active.actionId&&feedback?.continuationAccepted!==false&&feedback?.stopReason!=='not_started')c.consumeWake=c.activationWake.dedupe_key;
   c.retrySeconds=Math.max(15,sleep||15);
   if(c.consumeWake){
    if(Number.isSafeInteger(feedback?.restSeconds))c.nextActivitySeconds=feedback.restSeconds;
    else if(c.activationWake?.reason==='activity')c.nextActivitySeconds=sleep||config.activityIntervalMinutes*60;
   }
   await this.repo.finish(c,usage,reason,faultContext);
   // Withdraw the short effect permit before releasing the global slot. A
   // failed withdrawal still expires after at most fourteen seconds.
   const [latest]=await this.db.query('SELECT s.*,b.generation,b.revision FROM autonomy_settings s JOIN bots b ON b.id=s.bot_id WHERE s.bot_id=$1 AND s.tenant_id=$2',[c.bot_id,c.tenant_id]);
   if(latest)await this.call(latest,'policy',await this.policy(latest),2000).catch(()=>{});
  }
 }
}
