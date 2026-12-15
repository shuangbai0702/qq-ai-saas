import {refreshNextWake,scheduleWake} from './autonomy-wakes.js';
import {externalCount} from './external-action-budget.js';
import {modelRequestTotals} from './model-request-budget.js';
import {toolRequestTotals} from './tool-request-budget.js';
import {createHash,randomUUID} from 'node:crypto';
import type {Sql} from './index.js';
import {runtimeOnlineSql} from '../shared/runtime-status.js';
import {MAX_CURRENT_GOALS,AutonomyConfigSchema,defaultAutonomyConfig,TaskHandoffSchema,AutonomousGoalAudienceSchema,AutonomousGoalUpdateSchema,type AutonomousGoalAudience,type WorkReceiptKind} from '../contracts/autonomous.js';

const daySql="to_char(now() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD')";
// Match the existing 90-second health lifetime at every durable work boundary.
// A missing timestamp or a far-future report is not evidence of an online QQ.
const onlineSql=runtimeOnlineSql();
// Keep due_at authoritative. Provider recovery can immediately admit a due
// wake. An accepted handoff gets its first attempt even during an outage.
const waitsForModel=`(w.reason='activity' OR (w.reason='handoff-due' AND
 (w.scope='' OR EXISTS (SELECT 1 FROM autonomy_cycles prior
  WHERE prior.bot_id=w.bot_id AND prior.tenant_id=w.tenant_id AND prior.started_at>=w.created_at
    AND prior.budget->>'activationWake'=w.dedupe_key AND prior.finished_at IS NOT NULL
    AND jsonb_typeof(prior.usage->'modelCalls')='number' AND prior.usage->'modelCalls'>'0'::jsonb))))`;
interface PendingReceipt {
 id:string;
 epoch:number;
 started_at:Date;
 kind:WorkReceiptKind;
 continuation?:{id:string;owner:string}|null;
 receipt_check?:{attempts:number;nextAt:number};
}
export class AutonomyConflict extends Error {}
/** No chat, tool bodies or model prose: those belong to the main Journal. */
export function observationMetadata(value:any){
 const result=value.result&&typeof value.result==='object'?value.result:{};
 return{at:value.at,eventId:String(value.eventId||'').slice(0,100),scope:String(value.scope||'').slice(0,100),senderId:String(value.senderId||'').slice(0,20),owner:value.owner===true,directed:value.directed===true,phase:value.phase==='foreground_result'?'foreground_result':'incoming',
  ...(value.result&&typeof value.result==='object'?{result:Object.fromEntries(['status','confirmedMessages','protocolAttempts','protocolConfirmed'].filter(key=>Object.hasOwn(result,key)).map(key=>[key,result[key]]))}:{})};
}
export class AutonomyRepository {
 constructor(public db:Sql){}
 /** Complete current responsibility, with original intent and result evidence intact. */
 async goalAudience(bot:any,value:unknown,tx=this.db){
  const audience=AutonomousGoalAudienceSchema.parse(value);
  const [current]=await tx.query('SELECT b.generation,b.revision,c.config FROM bots b JOIN bot_config_revisions c ON c.bot_id=b.id AND c.revision=b.revision WHERE b.id=$1 AND b.tenant_id=$2 AND b.deleted_at IS NULL',[bot.id,bot.tenant_id]);
  if(!current||current.generation!==bot.generation||current.revision!==bot.revision)throw new AutonomyConflict('goal_identity_changed');
  const owner=!!current.config?.behavior?.ownerUin&&String(current.config.behavior.ownerUin)===audience.senderId;
  let action:any;
  if(audience.work){
   [action]=await tx.query("SELECT c.id,c.decision AS cycle_decision,c.decision->'continuation'->>'goalId' AS goal_id FROM autonomy_cycles c JOIN autonomy_settings s ON s.bot_id=c.bot_id AND s.tenant_id=c.tenant_id AND s.epoch=c.epoch WHERE c.id=$1 AND c.bot_id=$2 AND c.tenant_id=$3 AND c.epoch=$4 AND c.state='acting' AND c.finished_at IS NULL AND c.work_expires_at>now() AND s.config->>'mode'='active' AND s.lease_until>now() AND s.lease_owner=c.owner AND c.generation=$5 AND c.config_revision=$6",[audience.work.id,bot.id,bot.tenant_id,audience.work.epoch,bot.generation,bot.revision]);
   if(!action)throw new AutonomyConflict('goal_work_expired');
  }
  if(audience.scope==='self'&&(!action||audience.senderId!=='0'))throw new AutonomyConflict('goal_internal_identity_required');
  if(!action&&audience.scope.startsWith('private:')&&audience.scope!=='private:'+audience.senderId)throw new AutonomyConflict('goal_scope_mismatch');
  return{...audience,owner,action};
 }
 private goalVisible(goal:any,audience:AutonomousGoalAudience&{owner:boolean;action?:any}){
  return audience.scope==='self'||goal.source?.scope===audience.scope&&(!!audience.action||audience.owner||goal.source?.senderId===audience.senderId)||!!audience.action&&goal.origin==='model'&&(!goal.source?.scope||goal.source.scope==='self');
 }
 async readGoals(bot:any,value:unknown,tx=this.db){
  const audience=await this.goalAudience(bot,value,tx);
  // Goal cognition has one owner. Execution recovery and effect receipts keep
  // their existing lifecycle; reading goals must not replay those histories.
  const current=await tx.query(`SELECT g.*,ceil(extract(epoch FROM w.due_at)*1000)::float8 AS "nextReviewAt"
   FROM autonomy_goals g LEFT JOIN autonomy_wakes w ON w.bot_id=g.bot_id AND w.tenant_id=g.tenant_id
    AND w.dedupe_key='handoff-due:'||g.id AND g.status='active'
   WHERE g.bot_id=$1 AND g.tenant_id=$2 AND g.status NOT IN ('completed','abandoned','canceled')
   ORDER BY g.created_at,g.id`,[bot.id,bot.tenant_id]);
  return{goals:current.filter(g=>this.goalVisible(g,audience)),complete:true};
 }
 async updateGoal(bot:any,value:unknown,change:unknown){
  const update=AutonomousGoalUpdateSchema.parse(change);
  return this.db.transaction(async tx=>{
   // Same lock order as handoff/configure; all permission and CAS checks use fresh rows.
   const [settings]=await tx.query('SELECT bot_id,epoch,config FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 FOR UPDATE',[bot.id,bot.tenant_id]);
   const audience=await this.goalAudience(bot,value,tx);
   const [goal]=await tx.query('SELECT * FROM autonomy_goals WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 FOR UPDATE',[update.goalId,bot.id,bot.tenant_id]);
   if(!goal||!this.goalVisible(goal,audience))return{status:'rejected',reason:'goal_not_authorized'};
   if(audience.action&&audience.action.cycle_decision?.reason!=='autonomous_moment'&&goal.origin!=='model'&&audience.action?.goal_id!==goal.id)return{status:'rejected',reason:'goal_source_authority_required',goal};
   if(goal.revision!==update.expectedRevision)return{status:'conflict',reason:'goal_revision_changed',goal};
   if(['completed','abandoned','canceled'].includes(goal.status))return{status:'rejected',reason:'goal_terminal',goal};
   if(update.changes.status&&['paused_user','paused_mode'].includes(goal.status))return{status:'rejected',reason:'goal_control_pause_requires_existing_control',goal};
   const delay=update.changes.reviewAfterSeconds;
   if(delay!==undefined){
    if(!settings)return{status:'rejected',reason:'active_handoff_required'};
    const config=AutonomyConfigSchema.parse(settings.config);
    if(config.mode!=='active'||(update.changes.status??goal.status)!=='active'||goal.source?.handoffId!==goal.id)
     return{status:'rejected',reason:'active_handoff_required'};
    if(delay<config.minSleepSeconds||delay>config.maxSleepSeconds)
     return{status:'rejected',reason:'review_interval_out_of_range',minimum:config.minSleepSeconds,maximum:config.maxSleepSeconds};
   }
   // Goal is the model's current intent, not a second execution ledger.
   // Closing a Goal never deletes or confirms the original Work/receipts.
   const originalGoal=goal.source?.originalGoal||{title:goal.title,reason:goal.reason,successCondition:goal.success_condition,source:goal.source};
   const source={...goal.source,originalGoal,...(update.changes.nextIntention!==undefined?{nextIntention:update.changes.nextIntention}:{})};
   const [updated]=await tx.query('UPDATE autonomy_goals SET title=COALESCE($7,title),reason=COALESCE($8,reason),success_condition=COALESCE($9,success_condition),source=$10,status=COALESCE($5,status),progress=COALESCE($6,progress),revision=revision+1,updated_at=now() WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND revision=$4 RETURNING *',[goal.id,bot.id,bot.tenant_id,update.expectedRevision,update.changes.status??null,update.changes.progress??null,update.changes.title??null,update.changes.reason??null,update.changes.successCondition??null,JSON.stringify(source)]);
   if(!updated)return{status:'conflict',reason:'goal_revision_changed'};
   await tx.query('UPDATE autonomy_settings SET goal_revision=goal_revision+1 WHERE bot_id=$1 AND tenant_id=$2',[bot.id,bot.tenant_id]);
   await tx.query("INSERT INTO audit_events(tenant_id,event,bot_id,detail) VALUES($1,'autonomous.goal.updated',$2,$3)",[bot.tenant_id,bot.id,JSON.stringify({goalId:goal.id,previousRevision:goal.revision,revision:updated.revision,fields:Object.keys(update.changes),scope:audience.scope,senderId:audience.senderId,workId:audience.action?.id})]);
   // A progress edit is not a new trigger. Only an explicit review or
   // resumption may replace a live schedule, never the original commitment.
   let nextReviewAt:number|undefined;
   if(settings&&updated.source?.handoffId===updated.id){
    if(updated.status!=='active')await this.dropGoalWake(tx,bot.tenant_id,bot.id,updated.id);
    else if(delay!==undefined||goal.status!=='active')
     nextReviewAt=await this.scheduleGoal(tx,bot.tenant_id,bot.id,settings.epoch,updated,delay);
   }
   return{status:'updated',goal:updated,nextReviewAt};
  });
 }
 async controlGoal(tenantId:string,botId:string,actorId:string,body:{id:string;expectedEpoch:number;expectedRevision:number;operation:'pause'|'resume'|'abandon'}){
  return this.db.transaction(async tx=>{
   const [s]=await tx.query('SELECT * FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 FOR UPDATE',[botId,tenantId]);
   if(!s||s.epoch!==body.expectedEpoch)throw new AutonomyConflict('自主状态已变化，请刷新');
   const [existing]=await tx.query('SELECT id,status,revision FROM autonomy_goals WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 FOR UPDATE',[body.id,botId,tenantId]);
   if(!existing||existing.revision!==body.expectedRevision)throw new AutonomyConflict('目标已更新，请刷新');
   if(['completed','abandoned','canceled'].includes(existing.status))throw new AutonomyConflict('目标已终结，不可再修改或恢复');
   const status=body.operation==='pause'?'paused_user':body.operation==='abandon'?'abandoned':s.config.mode==='active'?'active':'paused_mode';
   if(body.operation==='resume'){
    const [{count}]=await tx.query("SELECT count(*)::int AS count FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 AND status NOT IN ('completed','abandoned','canceled') AND id<>$3",[botId,tenantId,body.id]);
    if(count>=MAX_CURRENT_GOALS)throw new AutonomyConflict('当前目标已达3个上限，请先完成或结束其他目标');
   }
   const rows=await tx.query("UPDATE autonomy_goals SET status=$4,revision=revision+1,updated_at=now() WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND revision=$5 AND status NOT IN ('completed','abandoned','canceled') RETURNING id,revision",[body.id,botId,tenantId,status,body.expectedRevision]);
   if(!rows.length)throw new AutonomyConflict('目标已更新，请刷新');
   const nextState=s.config.mode==='active'?'ready':'disabled';
   await tx.query('UPDATE autonomy_settings SET epoch=epoch+1,goal_revision=goal_revision+1,state=$3,next_wake_at=CASE WHEN $3=\'disabled\' THEN NULL ELSE next_wake_at END,lease_owner=NULL,lease_until=NULL,updated_at=now() WHERE bot_id=$1 AND tenant_id=$2',[botId,tenantId,nextState]);
   await this.resetWakes(tx,tenantId,botId,s.epoch+1,s.config,'goal');
   await tx.query("INSERT INTO audit_events(tenant_id,event,bot_id,detail) VALUES($1,'autonomous.goal.controlled',$2,$3)",[tenantId,botId,JSON.stringify({actorId,goalId:body.id,operation:body.operation,previousStatus:existing.status,status,previousRevision:existing.revision,revision:rows[0].revision})]);
   if(s.config.mode==='active'){
    await this.rearmHandoffs(tenantId,botId,s.epoch+1,tx);
    await this.wake(tenantId,botId,s.epoch+1,'goal-edited',0,'',tx);
   }
   return{ok:true,pendingRuntime:true};
  });
 }
 async ensure(tenantId:string,botId:string,tx=this.db){
  await tx.query("INSERT INTO autonomy_settings(bot_id,tenant_id,config) SELECT b.id,b.tenant_id,CASE WHEN r.config->>'proactive'='true' THEN jsonb_set($3::jsonb,'{mode}','\"active\"'::jsonb) ELSE $3::jsonb END FROM bots b JOIN bot_config_revisions r ON r.bot_id=b.id AND r.revision=b.revision WHERE b.id=$1 AND b.tenant_id=$2 AND b.deleted_at IS NULL ON CONFLICT(bot_id) DO NOTHING",[botId,tenantId,JSON.stringify(defaultAutonomyConfig)]);
  const [s]=await tx.query('SELECT * FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2',[botId,tenantId]);
  if(!s)throw new AutonomyConflict('机器人不可用');return s;
 }
 async enableProactive(tenantId:string,botId:string,tx=this.db){
  await this.ensure(tenantId,botId,tx);
  // The UI's proactive toggle enables the existing execution lifecycle. It
  // does not replace its epoch or drop any pending wake/receipt responsibility.
  const [s]=await tx.query("UPDATE autonomy_settings SET config=jsonb_set(config,'{mode}','\"active\"'::jsonb),state=CASE WHEN config->>'mode'='passive' THEN 'ready' ELSE state END,updated_at=now() WHERE bot_id=$1 AND tenant_id=$2 RETURNING epoch",[botId,tenantId]);
  await this.wake(tenantId,botId,s.epoch,'mode-enabled',0,'',tx);
 }
 async view(tenantId:string,botId:string){
  const settings=await this.ensure(tenantId,botId);
  const goals=await this.db.query("SELECT * FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 ORDER BY CASE WHEN status IN ('active','paused','paused_user','paused_mode') THEN 0 ELSE 1 END,updated_at DESC LIMIT 40",[botId,tenantId]);
  const cycles=await this.db.query("SELECT id,epoch,state,usage,reason,decision->>'reason' AS decision_reason,decision->'fault' AS fault,work_expires_at,started_at,finished_at FROM autonomy_cycles WHERE bot_id=$1 AND tenant_id=$2 ORDER BY started_at DESC LIMIT 15",[botId,tenantId]);
  const usage=await this.db.query(`SELECT * FROM autonomy_daily_usage WHERE bot_id=$1 AND tenant_id=$2 AND day=${daySql}`,[botId,tenantId]);
  return{settings,goals,cycles,usage:usage[0]||null};
 }
 async configure(tenantId:string,botId:string,expectedEpoch:number,value:unknown,audit?:{actorId:string;reason:string}){
  const config=AutonomyConfigSchema.parse(value);
  return this.db.transaction(async tx=>{
   await this.ensure(tenantId,botId,tx);
   const [s]=await tx.query('SELECT * FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 FOR UPDATE',[botId,tenantId]);
   if(s.epoch!==expectedEpoch)throw new AutonomyConflict('自主配置已更新，请刷新');
   const epoch=s.epoch+1;
   await tx.query("UPDATE autonomy_settings SET epoch=$3,config=$4,state=$5,lease_owner=NULL,lease_until=NULL,next_wake_at=NULL,last_error=NULL,updated_at=now() WHERE bot_id=$1 AND tenant_id=$2",[botId,tenantId,epoch,JSON.stringify(config),config.mode==='active'?'ready':'disabled']);
   await this.resetWakes(tx,tenantId,botId,epoch,config,'settings');
   await tx.query("UPDATE autonomy_goals SET status=$3,revision=revision+1,updated_at=now() WHERE bot_id=$1 AND tenant_id=$2 AND status=$4",[botId,tenantId,config.mode==='active'?'active':'paused_mode',config.mode==='active'?'paused_mode':'active']);
   if(config.mode==='active'){
    await this.rearmHandoffs(tenantId,botId,epoch,tx);
    await this.wake(tenantId,botId,epoch,'mode-enabled',0,'',tx);
   }
   if(audit)await tx.query("INSERT INTO audit_events(tenant_id,event,bot_id,detail) VALUES($1,'admin.autonomous.paused',$2,$3)",[tenantId,botId,JSON.stringify({actorId:audit.actorId,reason:audit.reason,previousEpoch:s.epoch,epoch})]);
   return{epoch,config,state:config.mode==='active'?'ready':'disabled',pendingRuntime:true};
  });
 }
 async wake(tenantId:string,botId:string,epoch:number,reason:string,seconds=0,scope='',tx?:Sql){
  const request={tenantId,botId,epoch,reason,seconds,scope};
  return tx?scheduleWake(tx,request):this.db.transaction(t=>scheduleWake(t,request));
 }
 private async dropGoalWake(tx:Sql,tenant:string,bot:string,id:string){
  await tx.query("DELETE FROM autonomy_wakes WHERE bot_id=$1 AND tenant_id=$2 AND reason='handoff-due' AND scope=$3",[bot,tenant,id]);
  await refreshNextWake(tx,tenant,bot);
 }
 private async resetWakes(tx:Sql,tenant:string,bot:string,epoch:number,config:typeof defaultAutonomyConfig,change:'goal'|'settings'){
  // Carry only live timers. Editing one Goal cannot reset the model's
  // independent rest choice. Changing activity settings starts a new cadence.
  if(config.mode==='active')await tx.query(`UPDATE autonomy_wakes w SET epoch=$3
   WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3-1 AND (
    ($4 AND reason='activity') OR (reason='handoff-due' AND EXISTS(SELECT 1 FROM autonomy_goals g
     WHERE g.bot_id=w.bot_id AND g.tenant_id=w.tenant_id AND g.id=w.scope AND g.status='active' AND g.source->>'handoffId'=g.id)))`,
   [bot,tenant,epoch,change==='goal'&&config.activityEnabled]);
  await tx.query('DELETE FROM autonomy_wakes WHERE bot_id=$1 AND tenant_id=$2 AND epoch<>$3',[bot,tenant,epoch]);
 }
 private async scheduleGoal(tx:Sql,tenant:string,bot:string,epoch:number,goal:{id:string;source:{notBefore?:number}},delay?:number){
  const due=await scheduleWake(tx,{tenantId:tenant,botId:bot,epoch,reason:'handoff-due',scope:goal.id,
   notBefore:Number(goal.source.notBefore)||0,seconds:delay,replace:delay!==undefined});
  if(due===undefined)throw new AutonomyConflict('goal_schedule_changed');
  return due;
 }
 async rearmHandoffs(tenantId:string,botId:string,epoch:number,tx?:Sql):Promise<void>{
  if(!tx)return this.db.transaction(t=>this.rearmHandoffs(tenantId,botId,epoch,t));
  const [current]=await tx.query("SELECT epoch FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND config->>'mode'='active' FOR UPDATE",[botId,tenantId,epoch]);
  if(!current)return;
  const goals=await tx.query("SELECT id,source FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 AND status='active' AND source->>'handoffId'=id",[botId,tenantId]);
  for(const goal of goals)await this.scheduleGoal(tx,tenantId,botId,epoch,goal);
 }
 async idlePolicy(tenantId:string,botId:string){
  const [policy]=await this.db.query(`SELECT s.*,b.generation,b.revision FROM autonomy_settings s
   JOIN bots b ON b.id=s.bot_id AND b.tenant_id=s.tenant_id
   WHERE s.bot_id=$1 AND s.tenant_id=$2 AND b.deleted_at IS NULL AND s.lease_owner IS NULL`,[botId,tenantId]);
  return policy;
 }
 async policies(){return this.db.query("SELECT s.*,b.generation,b.revision,b.desired_state,b.health,b.runtime_mode,b.group_id FROM autonomy_settings s JOIN bots b ON b.id=s.bot_id AND b.tenant_id=s.tenant_id WHERE b.deleted_at IS NULL AND (s.config->>'mode'='active' OR s.runtime_epoch<>s.epoch OR EXISTS(SELECT 1 FROM autonomy_cycles c WHERE c.bot_id=s.bot_id AND c.tenant_id=s.tenant_id AND (c.work_expires_at IS NOT NULL AND (c.reason='lease_expired' OR c.decision->>'receiptPending'='true')))) ORDER BY s.bot_id")}
 async acceptHandoff(bot:any,value:unknown){
  const parsed=TaskHandoffSchema.safeParse(value);
  if(!parsed.success)return{status:'rejected',reason:'invalid_handoff'};
  const r=parsed.data;
  if(r.origin==='model'&&r.kind!=='research'&&!r.parentActionId)return{status:'rejected',reason:'model_handoff_read_only'};
  const fingerprint=createHash('sha256').update(JSON.stringify(r)).digest('hex');
  if(r.botId!==bot.bot_id||r.tenantId!==bot.tenant_id||r.epoch!==bot.epoch||r.generation!==bot.generation||r.revision!==bot.revision)return{status:'rejected',reason:'handoff_identity_changed'};
  if(!r.parentActionId&&r.scope.startsWith('private:')&&r.scope!=='private:'+r.senderId)return{status:'rejected',reason:'handoff_scope_mismatch'};
  if(r.at>Date.now()+60000||r.at<Date.now()-604800000)return{status:'rejected',reason:'handoff_expired'};
  return this.db.transaction(async tx=>{
   const [s]=await tx.query("SELECT s.*,b.generation,b.revision,b.desired_state,b.health,c.config AS bot_config FROM autonomy_settings s JOIN bots b ON b.id=s.bot_id AND b.tenant_id=s.tenant_id JOIN bot_config_revisions c ON c.bot_id=b.id AND c.revision=b.revision WHERE s.bot_id=$1 AND s.tenant_id=$2 AND b.deleted_at IS NULL FOR UPDATE OF s",[r.botId,r.tenantId]);
   if(!s||s.epoch!==r.epoch||s.generation!==r.generation||s.revision!==r.revision||s.config.mode!=='active')return{status:'rejected',reason:'handoff_identity_changed'};
   const [existing]=await tx.query('SELECT source FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 AND id=$3',[r.botId,r.tenantId,r.id]);
   if(existing)return existing.source?.handoffId===r.id&&existing.source?.handoffFingerprint===fingerprint?{status:'accepted',goalId:r.id,notBefore:existing.source.notBefore}:{status:'rejected',reason:'handoff_identity_conflict'};
   // Mode authorizes the durable task executor; proactive only authorizes
   // model-created work. User-accepted reminders keep their separate source.
   let depth=0;
   if(r.parentActionId){
    const [parent]=await tx.query("SELECT c.id,g.source AS goal_source FROM autonomy_cycles c LEFT JOIN autonomy_goals g ON g.id=c.decision->'continuation'->>'goalId' AND g.bot_id=c.bot_id AND g.tenant_id=c.tenant_id WHERE c.id=$1 AND c.bot_id=$2 AND c.tenant_id=$3 AND c.epoch=$4 AND c.generation=$5 AND c.config_revision=$6 AND (c.state='acting' AND c.finished_at IS NULL AND c.work_expires_at>now() OR c.state='completed')",[r.parentActionId,r.botId,r.tenantId,r.epoch,r.generation,r.revision]);
    if(!parent)return{status:'rejected',reason:'parent_action_not_owned_or_settled'};
    if((await tx.query("SELECT id FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 AND source->>'parentActionId'=$3 LIMIT 1",[r.botId,r.tenantId,r.parentActionId])).length)return{status:'rejected',reason:'parent_continuation_already_registered'};
    depth=Number(parent.goal_source?.continuationDepth||0)+1;
    if(depth>8)return{status:'rejected',reason:'continuation_depth_limit'};
    if(r.delaySeconds<300)return{status:'rejected',reason:'continuation_interval_minimum'};
   }else if(r.origin==='model'&&s.bot_config.proactive!==true)return{status:'rejected',reason:'proactive_disabled'};
   const [{count}]=await tx.query("SELECT count(*)::int AS count FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 AND status NOT IN ('completed','abandoned','canceled')",[r.botId,r.tenantId]);
   if(count>=MAX_CURRENT_GOALS)return{status:'rejected',reason:'active_goal_limit'};
   const owner=Boolean(s.bot_config.behavior?.ownerUin&&String(s.bot_config.behavior.ownerUin)===r.senderId);
   const notBefore=r.at+r.delaySeconds*1000;
   const source={eventId:r.eventId,scope:r.scope,senderId:r.senderId,owner:r.origin==='model'?false:owner,handoffId:r.id,handoffFingerprint:fingerprint,notBefore,kind:r.kind||'message',...(r.origin?{origin:r.origin}:{}),...(r.parentActionId?{parentActionId:r.parentActionId,continuationDepth:depth}:{}),...(r.agreement?{agreement:r.agreement}:{})};
   await tx.query("INSERT INTO autonomy_goals(id,bot_id,tenant_id,origin,status,title,reason,progress,success_condition,source) VALUES($1,$2,$3,$4,'active',$5,$6,'',$7,$8)",[r.id,r.botId,r.tenantId,r.origin==='model'?'model':owner?'owner_request':'contact_request',r.objective.slice(0,160),'内层通过授权工具登记，由现有任务账本到期执行',r.objective,JSON.stringify(source)]);
   await tx.query('UPDATE autonomy_settings SET goal_revision=goal_revision+1,updated_at=now() WHERE bot_id=$1 AND tenant_id=$2',[r.botId,r.tenantId]);
   await this.wake(r.tenantId,r.botId,r.epoch,'handoff-received',0,'',tx);
   await this.scheduleGoal(tx,r.tenantId,r.botId,r.epoch,{id:r.id,source});
   return{status:'accepted',goalId:r.id,notBefore};
  });
 }
 async event(bot:any,at:number,event:any,seconds:number){
  if(!Number.isFinite(at)||at<=0||at>Date.now()+60000)return;
  await this.db.transaction(async tx=>{
   // This one bounded observation is lifecycle progress, not a second history
   // store. Source identity comes from the authenticated member, never an LLM.
   const observation=observationMetadata({...event,at});
   await tx.query("UPDATE autonomy_settings SET last_event_at=$4,observation=$5::jsonb||jsonb_build_object('latestFeedback',observation->'latestFeedback') WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND (last_event_at IS NULL OR last_event_at<$4)",[bot.bot_id,bot.tenant_id,bot.epoch,new Date(at),JSON.stringify(observation)]);
  });
 }
 private async invalidateHandoff(bot:any,id:string,match:{agreementId:string}|{scope:string;senderId:string;eventId:string}){
  await this.db.transaction(async tx=>{
   const [current]=await tx.query('SELECT epoch FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 FOR UPDATE',[bot.bot_id,bot.tenant_id]);
   if(!current||bot.epoch!==undefined&&bot.epoch!==current.epoch)return;
   const binding='agreementId' in match?{agreement:{id:match.agreementId}}:{scope:match.scope,senderId:match.senderId,eventId:match.eventId};
   const changed=await tx.query(`UPDATE autonomy_goals SET status='abandoned',revision=revision+1,updated_at=now()
    WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND status IN ('active','paused_mode','paused','paused_user')
    AND source->>'handoffId'=$1 AND source @> $4::jsonb RETURNING id`,[id,bot.bot_id,bot.tenant_id,JSON.stringify(binding)]);
   if(changed.length){
    await tx.query('UPDATE autonomy_settings SET goal_revision=goal_revision+1 WHERE bot_id=$1 AND tenant_id=$2',[bot.bot_id,bot.tenant_id]);
    await this.dropGoalWake(tx,bot.tenant_id,bot.bot_id,id);
   }
  });
 }
 async reconcileCancellations(bot:any,requests:any[]){
  for(const r of requests.slice(0,128)){
   if(typeof r?.id!=='string'||r.botId!==bot.bot_id||r.tenantId!==bot.tenant_id||typeof r.scope!=='string'||typeof r.senderId!=='string'||typeof r.eventId!=='string')continue;
   // Authenticated worker projection, bound to the original request source.
   // Do not alter action results or erase unknown external-effect evidence.
   await this.invalidateHandoff(bot,r.id,{scope:r.scope,senderId:r.senderId,eventId:r.eventId});
  }
 }
 async reconcileAgreements(bot:any,states:any[]){
  for(const state of states.slice(0,128)){
   if(typeof state?.handoffId!=='string'||typeof state.id!=='string'||!Number.isSafeInteger(state.revision))continue;
   // Invalidation only. Never replay an action, erase its receipts, or mark
   // business completion from a state projection alone.
   if(state.status==='accepted'&&state.revision===state.taskRevision)continue;
   if(state.status==='fulfilled')continue;
   await this.invalidateHandoff(bot,state.handoffId,{agreementId:state.id});
  }
  // Query only this member's open bound slots, never a growing Goal history.
  // These are terminal evidence for later semantic review, not fulfillment.
  const open=states.slice(0,128).filter(state=>['proposed','accepted','uncertain'].includes(state?.status)&&typeof state.handoffId==='string'&&typeof state.id==='string'&&Number.isSafeInteger(state.taskRevision)&&state.taskRevision>0);
  if(!open.length)return [];
  const rows=await this.db.query("SELECT id,status,revision,source->'agreement' AS agreement FROM autonomy_goals WHERE bot_id=$1 AND tenant_id=$2 AND id=ANY($3::text[]) AND status IN ('completed','abandoned','canceled') AND source->>'handoffId'=id",[bot.bot_id,bot.tenant_id,open.map(state=>state.handoffId)]);
  return rows.flatMap(row=>{
   const state=open.find(state=>state.handoffId===row.id&&state.id===row.agreement?.id&&state.taskRevision===row.agreement?.revision);
   return state&&!(state.taskStatus===row.status&&state.goalRevision>=row.revision)?[{id:state.id,handoffId:row.id,taskRevision:state.taskRevision,goalRevision:row.revision,status:row.status}]:[];
  });
 }
 async latestFeedback(bot:any,value:any){
  const at=Number(value?.at||0);
  if(!Number.isFinite(at)||at<=0||at>Date.now()+60000||value?.phase!=='foreground_result'||!value.result||typeof value.result!=='object')return;
  // One bounded result slot, independent of ambient-event coalescing. It is
  // execution state, not another chat history or model-generated memory.
  const feedback=observationMetadata(value);
  await this.db.query("UPDATE autonomy_settings SET observation=jsonb_set(observation,'{latestFeedback}',$4::jsonb,true) WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND COALESCE((observation->'latestFeedback'->>'at')::double precision,0)<$5",[bot.bot_id,bot.tenant_id,bot.epoch,JSON.stringify(feedback),at]);
 }
 async applied(tenantId:string,botId:string,epoch:number){await this.db.query('UPDATE autonomy_settings SET runtime_epoch=$3 WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3',[botId,tenantId,epoch])}
 async suspendOffline(){
  await this.db.transaction(async tx=>{
   await tx.query(`UPDATE autonomy_settings s SET state='suspended_offline',lease_owner=NULL,lease_until=NULL WHERE s.config->>'mode'='active' AND s.state<>'suspended_offline' AND EXISTS(SELECT 1 FROM bots b WHERE b.id=s.bot_id AND b.tenant_id=s.tenant_id AND NOT COALESCE((${onlineSql}),false))`);
   const resumed=await tx.query(`UPDATE autonomy_settings s SET state='ready' WHERE s.state='suspended_offline' AND s.config->>'mode'='active' AND EXISTS(SELECT 1 FROM bots b WHERE b.id=s.bot_id AND b.tenant_id=s.tenant_id AND ${onlineSql}) RETURNING s.bot_id,s.tenant_id,s.epoch`);
   // The interrupted cycle may already have ended without an owned lease,
   // leaving no wake at all. Commit readiness and one merged wake together.
   // This resumes cognition only; it never creates a QQ runtime.
   for(const s of resumed)await this.wake(s.tenant_id,s.bot_id,s.epoch,'online-resumed',0,'',tx);
  });
 }
 async claim(owner:string,cooling:string[]=[]){
  return this.db.transaction(async tx=>{
   const [s]=await tx.query(`SELECT s.*,b.generation,b.revision,b.runtime_mode FROM autonomy_settings s JOIN bots b ON b.id=s.bot_id AND b.tenant_id=s.tenant_id JOIN (SELECT member.tenant_id,max((SELECT c.started_at FROM autonomy_cycles c WHERE c.bot_id=member.bot_id AND c.tenant_id=member.tenant_id ORDER BY c.started_at DESC LIMIT 1)) AS last_turn FROM autonomy_settings member WHERE member.config->>'mode'='active' GROUP BY member.tenant_id) fair ON fair.tenant_id=s.tenant_id WHERE s.config->>'mode'='active' AND s.runtime_epoch=s.epoch AND ${onlineSql} AND (s.lease_until IS NULL OR s.lease_until<now()) AND (EXISTS(SELECT 1 FROM autonomy_wakes w WHERE w.bot_id=s.bot_id AND w.tenant_id=s.tenant_id AND w.epoch=s.epoch AND w.due_at<=now() AND (NOT (w.bot_id=ANY($1::text[])) OR NOT ${waitsForModel})) OR EXISTS(SELECT 1 FROM autonomy_cycles c WHERE c.bot_id=s.bot_id AND c.tenant_id=s.tenant_id AND c.finished_at IS NULL)) ORDER BY fair.last_turn NULLS FIRST,s.next_wake_at NULLS FIRST,s.bot_id LIMIT 1 FOR UPDATE OF s SKIP LOCKED`,[cooling]);
   if(!s)return null;
   const config=AutonomyConfigSchema.parse(s.config);
   await this.recover(s,tx);
   await tx.query(`INSERT INTO autonomy_daily_usage(bot_id,tenant_id,day) VALUES($1,$2,${daySql}) ON CONFLICT DO NOTHING`,[s.bot_id,s.tenant_id]);
   const [balance]=await tx.query(`SELECT used_tokens,reserved_tokens FROM autonomy_daily_usage WHERE bot_id=$1 AND tenant_id=$2 AND day=${daySql} FOR UPDATE`,[s.bot_id,s.tenant_id]);
   // A smaller remaining day balance is usable with a smaller Work budget.
   // Keep the configured ceiling unchanged, and reserve the entire effective
   // ceiling before any model request. Below the minimum cycle size, wait.
   const tokenLimit=config.dailyTokenBudget===0?config.cycleTokenBudget:Math.min(config.cycleTokenBudget,config.dailyTokenBudget-balance.used_tokens-balance.reserved_tokens);
   const [usage]=tokenLimit>=4000?await tx.query(`UPDATE autonomy_daily_usage SET reserved_tokens=reserved_tokens+$3 WHERE bot_id=$1 AND tenant_id=$2 AND day=${daySql} AND ($4=0 OR used_tokens+reserved_tokens+$3<=$4) RETURNING day`,[s.bot_id,s.tenant_id,tokenLimit,config.dailyTokenBudget]):[];
   if(!usage){
    await this.waitForDailyBudget(tx,s,'今日自主模型预算已预留或用完');return null;
   }
   const id=randomUUID();
   const wakes=await tx.query(`SELECT dedupe_key,reason,scope,due_at::text AS scheduled,${waitsForModel} AS waits_for_model FROM autonomy_wakes w WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND due_at<=now() ORDER BY created_at,due_at,dedupe_key`,[s.bot_id,s.tenant_id,s.epoch]);
   // Claim the existing cycle lease, not the activation itself. A busy DSH,
   // crash before execution or duplicate delivery must retain the same wake.
   await tx.query("INSERT INTO autonomy_cycles(id,bot_id,tenant_id,epoch,generation,config_revision,owner,state,budget) VALUES($1,$2,$3,$4,$5,$6,$7,'thinking',$8)",[id,s.bot_id,s.tenant_id,s.epoch,s.generation,s.revision,owner,JSON.stringify({...config,cycleTokenBudget:tokenLimit,configuredCycleTokenBudget:config.cycleTokenBudget,day:usage.day})]);
   await tx.query("UPDATE autonomy_settings SET lease_owner=$3,lease_until=now()+interval '30 seconds',state='thinking',next_wake_at=(SELECT min(due_at) FROM autonomy_wakes WHERE bot_id=$1),updated_at=now() WHERE bot_id=$1 AND tenant_id=$2",[s.bot_id,s.tenant_id,owner]);
   return{...s,config,tokenLimit,cycleId:id,owner,day:usage.day,wakes};
  });
 }
 private async recover(s:any,tx:Sql){
  const lost=await tx.query("SELECT * FROM autonomy_cycles WHERE bot_id=$1 AND tenant_id=$2 AND finished_at IS NULL FOR UPDATE",[s.bot_id,s.tenant_id]);
  for(const cycle of lost){
   if(cycle.state==='acting'&&cycle.budget.activationWake){
    const [wake]=await tx.query('SELECT dedupe_key,reason,scope,due_at::text AS scheduled FROM autonomy_wakes WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND dedupe_key=$4 AND due_at<=now() AND ($5::timestamptz IS NULL OR due_at=$5)',[s.bot_id,s.tenant_id,cycle.epoch,cycle.budget.activationWake,cycle.budget.activationDue??null]);
    if(wake)await this.settleActivationWake({...s,cycleId:cycle.id,epoch:cycle.epoch},wake,300,tx);
   }
   const reserved=cycle.budget.cycleTokenBudget,externalActions=await externalCount(tx,cycle.id),requests=modelRequestTotals(cycle.budget),toolCalls=toolRequestTotals(cycle.budget);
   // No returned usage after a crash is charged conservatively, not refunded.
   await tx.query('UPDATE autonomy_daily_usage SET reserved_tokens=GREATEST(0,reserved_tokens-$3),used_tokens=used_tokens+$3,external_actions=external_actions+$5,model_calls=model_calls+$6,tool_calls=tool_calls+$7 WHERE bot_id=$1 AND tenant_id=$2 AND day=$4',[s.bot_id,s.tenant_id,reserved,cycle.budget.day,externalActions,requests.modelCalls,toolCalls]);
   await tx.query("UPDATE autonomy_cycles SET state='interrupted',reason='lease_expired',finished_at=now(),usage=usage||$2::jsonb WHERE id=$1",[cycle.id,JSON.stringify({externalActions,tokens:reserved,modelCalls:requests.modelCalls,toolCalls})]);
  }
 }
 async renew(claim:any){
  const rows=await this.db.query(`UPDATE autonomy_settings s SET lease_until=now()+interval '30 seconds' WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND lease_owner=$4 AND lease_until>now() AND config->>'mode'='active' AND EXISTS(SELECT 1 FROM bots b WHERE b.id=s.bot_id AND b.tenant_id=s.tenant_id AND b.generation=$5 AND b.revision=$6 AND ${onlineSql}) RETURNING epoch`,[claim.bot_id,claim.tenant_id,claim.epoch,claim.owner,claim.generation,claim.revision]);
  return rows.length===1;
 }
 async scheduleActivity(bot:any,seconds?:number,tx?:Sql):Promise<void>{
  const config=AutonomyConfigSchema.parse(bot.config);
  if(config.mode!=='active'||!config.activityEnabled)return;
  const delay=Math.max(config.minSleepSeconds,Math.min(config.maxSleepSeconds,seconds??config.activityIntervalMinutes*60));
  if(!tx)return this.db.transaction(t=>this.scheduleActivity(bot,seconds,t));
  await scheduleWake(tx,{tenantId:bot.tenant_id,botId:bot.bot_id,epoch:bot.epoch,
   reason:'activity',seconds:delay,replace:seconds!==undefined});
 }
 async planActivity(claim:any,usage:any){
  return this.db.transaction(async tx=>{
   const [s]=await tx.query("SELECT * FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND lease_owner=$4 AND lease_until>now() FOR UPDATE",[claim.bot_id,claim.tenant_id,claim.epoch,claim.owner]);
   if(!s||!AutonomyConfigSchema.parse(s.config).activityEnabled&&!claim.wakes?.some((w:any)=>['handoff-due','operator-wake'].includes(w.reason)))throw new AutonomyConflict();
   let dueGoal:any;
   const wake=claim.activationWake;
   if(wake?.reason==='handoff-due'){
    const [goal]=await tx.query("SELECT id,revision,status,source FROM autonomy_goals WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND status='active' AND source->>'handoffId'=id",[wake.scope,claim.bot_id,claim.tenant_id]);
    if(!goal){
     await this.dropGoalWake(tx,claim.tenant_id,claim.bot_id,wake.scope);
     return null;
    }
    if(Number(goal.source.notBefore)>Date.now()){
     await this.scheduleGoal(tx,claim.tenant_id,claim.bot_id,claim.epoch,goal);
     return null;
    }
    dueGoal={id:goal.id,revision:goal.revision,status:goal.status,notBefore:Number(goal.source.notBefore||0)};
   }
   if(wake)await tx.query("UPDATE autonomy_cycles SET budget=budget||$2::jsonb WHERE id=$1",[claim.cycleId,JSON.stringify({activationWake:wake.dedupe_key,activationDue:wake.scheduled})]);
   const [cycle]=await tx.query("UPDATE autonomy_cycles SET decision=jsonb_build_object('reason','autonomous_moment'),usage=$4,state='planned',work_expires_at=now()+($5*interval '1 second') WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND state='thinking' AND finished_at IS NULL RETURNING id",[claim.cycleId,claim.bot_id,claim.tenant_id,JSON.stringify(usage),claim.config.cycleSeconds]);
   if(!cycle)throw new AutonomyConflict();
   return{id:cycle.id,kind:'research',target:'',objective:'根据当前真实状态自主选择行动或休息',...(dueGoal?{dueGoal}:{})};
  });
 }
 async planToolContinuation(claim:any,usage:any,job:any){
  if(!job)return null;
  return this.db.transaction(async tx=>{
   const [settings]=await tx.query("SELECT * FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND lease_owner=$4 AND lease_until>now() FOR UPDATE",[claim.bot_id,claim.tenant_id,claim.epoch,claim.owner]);
   if(!settings)return null;
   if(job.bot_id!==claim.bot_id||job.tenant_id!==claim.tenant_id||job.authority!=='autonomous'||job.mode_epoch!==claim.epoch||job.generation!==claim.generation||job.config_revision!==claim.revision||job.completion_state!=='claimed'||job.completion_owner!==job.owner)throw new AutonomyConflict('tool_completion_identity_changed');
   const [parent]=await tx.query('SELECT decision FROM autonomy_cycles WHERE id=$1 AND bot_id=$2 AND tenant_id=$3',[job.work_id,claim.bot_id,claim.tenant_id]);
   if(!parent)throw new AutonomyConflict('tool_parent_missing');
   const id=claim.cycleId,owner=job.owner,goalId=parent.decision?.continuation?.goalId;
   const objective=job.operation==='dsh_delegate'?'接收已完成的DSH委托结果':job.continuation?.objective||'理解原工具任务的真实结果，自主决定下一步';
   const delegated=job.continuation?.dsh;
   if(delegated&&(!/^fishbot-[a-f0-9]{64}$/.test(delegated.sessionId)||typeof delegated.delegationId!=='string'||!delegated.delegationId||delegated.delegationId.length>256))throw new AutonomyConflict('tool_dsh_session_identity_invalid');
   // Backend routing only: the original Session locates execution history,
   // while this newly admitted cycle remains the permission/budget owner.
   const continuation={id:job.id,owner,parentActionId:job.work_id,goalId,result:job.result,scope:job.origin_scope||'self',originEvent:job.origin_event,objective,...(job.operation==='dsh_delegate'?{dshResult:{delegationId:job.step_id,goal:job.input?.goal??'',journalScope:job.journal_scope}}:{}),...(delegated?{dsh:{sessionId:delegated.sessionId,delegationId:delegated.delegationId}}:{})};
   const action={id,kind:'research',target:'',goalId,objective,continuation,continuationOfMoment:parent.decision?.reason==='autonomous_moment',requestSource:{scope:job.origin_scope||'self',senderId:job.sender_id||'0',origin:'model'}};
   const [cycle]=await tx.query("UPDATE autonomy_cycles SET decision=$2,state='planned',usage=$3,work_expires_at=now()+($4*interval '1 second') WHERE id=$1 AND bot_id=$5 AND tenant_id=$6 AND state='thinking' AND finished_at IS NULL RETURNING id",[id,JSON.stringify({reason:parent.decision?.reason==='autonomous_moment'?'autonomous_moment':'tool_continuation',continuation:{id:job.id,owner,parentWorkId:job.work_id,goalId}}),JSON.stringify(usage),claim.config.cycleSeconds,claim.bot_id,claim.tenant_id]);
   if(!cycle)throw new AutonomyConflict();
   return action;
  });
 }
 async markExecuting(claim:any,id:string,expiresAt=Date.now()+claim.config.cycleSeconds*1000){
  if(id!==claim.cycleId||!Number.isSafeInteger(expiresAt)||expiresAt<=Date.now())return false;
  const wake=claim.activationWake;
  const changed=await this.db.query(`UPDATE autonomy_cycles c SET state='acting',work_expires_at=$6
   WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND epoch=$4 AND state='planned' AND finished_at IS NULL AND work_expires_at>now()
   AND EXISTS(SELECT 1 FROM autonomy_settings s WHERE s.bot_id=c.bot_id AND s.tenant_id=c.tenant_id
    AND s.epoch=c.epoch AND s.lease_owner=$5 AND s.lease_until>now() AND s.config->>'mode'='active')
   AND ($7::text IS NULL OR EXISTS(SELECT 1 FROM autonomy_wakes w WHERE w.tenant_id=c.tenant_id AND w.bot_id=c.bot_id
    AND w.epoch=c.epoch AND w.dedupe_key=$7 AND w.due_at=$8::timestamptz AND w.due_at<=now())) RETURNING id`,
   [id,claim.bot_id,claim.tenant_id,claim.epoch,claim.owner,new Date(expiresAt),wake?.dedupe_key??null,wake?.scheduled??null]);
  return changed.length===1;
 }
 async cancelBeforeDispatch(claim:any,id:string){
  if(id!==claim.cycleId)return;
  // Only the claiming coordinator knows that it never called execute.
  await this.db.query(`UPDATE autonomy_cycles SET state='canceled',work_expires_at=NULL
   WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND epoch=$4 AND owner=$5
   AND state IN ('planned','acting') AND finished_at IS NULL`,[id,claim.bot_id,claim.tenant_id,claim.epoch,claim.owner]);
 }
 async feedback(claim:any,id:string,result:any){
  // Execution content and protocol receipts stay in the original Work. Only
  // acknowledge the original completion lease and resolve recovery scheduling.
  if(id!==claim.cycleId)return;
  const uncertain=result.status==='unknown'||(result.effects||[]).some((e:any)=>e.status==='unknown');
  // Publish the flag and terminal reason atomically. A delayed uncertain
  // sample must not reopen an already resolved, finished Work.
  await this.db.query(`UPDATE autonomy_cycles SET
   decision=(coalesce(decision,'{}'::jsonb)||jsonb_build_object('receiptPending',$4::boolean))
     - CASE WHEN $4 THEN ARRAY[]::text[] ELSE ARRAY['receiptCheck'] END,
   reason=CASE WHEN NOT $4 AND finished_at IS NOT NULL AND reason IN ('lease_expired','activity_unknown','tool_continuation_unknown')
     THEN 'receipt_resolved' ELSE reason END
   WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND (finished_at IS NULL OR reason='lease_expired' OR decision->>'receiptPending'='true')`,
   [id,claim.bot_id,claim.tenant_id,uncertain]);
  return !uncertain;
 }
 async unconfirmed(tenantId:string,botId:string,view:'due'|'admin'='due'){
  return this.db.query<PendingReceipt>(`SELECT id,epoch,started_at,decision->'receiptCheck' AS receipt_check,
    CASE WHEN NOT $3 AND decision->'continuation' IS NOT NULL THEN decision->'continuation' END AS continuation,
    CASE WHEN decision->'continuation' IS NOT NULL THEN 'tool_continuation'
         WHEN decision->>'reason'='autonomous_moment' THEN 'activity' ELSE 'work' END AS kind
   FROM autonomy_cycles WHERE bot_id=$1 AND tenant_id=$2 AND finished_at IS NOT NULL AND work_expires_at IS NOT NULL
    AND (reason='lease_expired' OR decision->>'receiptPending'='true')
    AND ($3 OR coalesce((decision->'receiptCheck'->>'nextAt')::double precision,0)<=extract(epoch FROM now()))
   ORDER BY started_at,id LIMIT 2`,[botId,tenantId,view==='admin']);
 }
 async receiptChecked(bot:any,pending:PendingReceipt){
  const attempts=Math.min(10,Number(pending.receipt_check?.attempts||0)+1);
  await this.db.query("UPDATE autonomy_cycles SET decision=jsonb_set(coalesce(decision,'{}'),'{receiptCheck}',$4::jsonb,true) WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND finished_at IS NOT NULL AND work_expires_at IS NOT NULL AND (reason='lease_expired' OR decision->>'receiptPending'='true')",[pending.id,bot.bot_id,bot.tenant_id,JSON.stringify({attempts,nextAt:Date.now()/1000+Math.min(300,30*2**Math.min(4,attempts-1))})]);
 }
 private async waitForDailyBudget(tx:Sql,bot:any,message:string){
  const [reset]=await tx.query("SELECT ((date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai')+interval '1 day') AT TIME ZONE 'Asia/Shanghai') AS deadline");
  await tx.query("UPDATE autonomy_wakes SET due_at=$4 WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND due_at<=now()",[bot.bot_id,bot.tenant_id,bot.epoch,reset.deadline]);
  // A crash or a request rejected before dispatch may have consumed its wake.
  await scheduleWake(tx,{tenantId:bot.tenant_id,botId:bot.bot_id,epoch:bot.epoch,reason:'budget-reset',notBefore:+new Date(reset.deadline),replace:true});
  await tx.query("UPDATE autonomy_settings SET state='budget_wait',last_error=$4 WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3",[bot.bot_id,bot.tenant_id,bot.epoch,message]);
 }
 private async settleActivationWake(claim:any,wake:any,seconds:number,tx:Sql){
  // The model owns Goal disposition. Completing an activation is not proof
  // of fulfilling its accepted task. Keep the same wake, with bounded backoff;
  // never synthesize a send, a completed Goal or another history authority.
  if(wake.reason==='handoff-due'&&wake.scope){
   const [goal]=await tx.query("SELECT source FROM autonomy_goals WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND status='active' AND source->>'handoffId'=id FOR UPDATE",[wake.scope,claim.bot_id,claim.tenant_id]);
   if(goal){
    // Only the no-decision fallback uses a short backoff. A model-selected
    // review has a different due_at, so this CAS cannot shorten it.
    const config=AutonomyConfigSchema.parse(claim.config);
    const due=Math.max(Number(goal.source?.notBefore)||0,Date.now()+Math.max(config.minSleepSeconds,Math.min(900,config.maxSleepSeconds,seconds))*1000);
    await tx.query('UPDATE autonomy_wakes SET due_at=to_timestamp($5/1000.0) WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND dedupe_key=$4 AND due_at=$6::timestamptz',[claim.bot_id,claim.tenant_id,claim.epoch,wake.dedupe_key,due,wake.scheduled]);
    return;
   }
  }
  await tx.query("UPDATE autonomy_cycles SET decision=coalesce(decision,'{}'::jsonb)||jsonb_build_object('activationWakeConsumed',$2::text) WHERE id=$1",[claim.cycleId,wake.dedupe_key]);
  await tx.query('DELETE FROM autonomy_wakes WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND dedupe_key=$4',[claim.bot_id,claim.tenant_id,claim.epoch,wake.dedupe_key]);
 }
 async finish(claim:any,usage:{tokens:number;modelCalls:number;toolCalls:number;externalActions:number;charges?:unknown[]},reason:string,fault?:Record<string,unknown>){
  await this.db.transaction(async tx=>{
   // Same settings -> cycle -> Goal lock order as configure/update/recovery.
   await tx.query('SELECT bot_id FROM autonomy_settings WHERE bot_id=$1 AND tenant_id=$2 FOR UPDATE',[claim.bot_id,claim.tenant_id]);
   // The usage JSON keeps its historical totals and now also carries the
   // charge ledger (actual/estimated/unknown per request); the fault context
   // is merged into the cycle decision JSON without changing any schema.
   const [lockedCycle]=await tx.query('SELECT * FROM autonomy_cycles WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 FOR UPDATE',[claim.cycleId,claim.bot_id,claim.tenant_id]);
   if(!lockedCycle||lockedCycle.finished_at)return;
   const mainRequests=modelRequestTotals(lockedCycle.budget,'main'),mediaRequests=modelRequestTotals(lockedCycle.budget,'media'),dshRequests=modelRequestTotals(lockedCycle.budget,'dsh');
   usage={...usage,modelCalls:Math.max(usage.modelCalls,mainRequests.modelCalls),tokens:Math.max(usage.tokens,mainRequests.tokens)};
   usage={...usage,modelCalls:usage.modelCalls+mediaRequests.modelCalls+dshRequests.modelCalls,tokens:usage.tokens+mediaRequests.tokens+dshRequests.tokens,toolCalls:Math.max(usage.toolCalls,toolRequestTotals(lockedCycle.budget,'main'))+toolRequestTotals(lockedCycle.budget,'dsh'),externalActions:await externalCount(tx,claim.cycleId),...{mediaModelCalls:mediaRequests.modelCalls,mediaTokens:mediaRequests.tokens,mediaTokenStatus:Object.values(lockedCycle.budget.modelRequests||{}).some((r:any)=>r.source==='media'&&!['settled','released'].includes(r.status))?'unknown':'actual'}};
   const faultJson=JSON.stringify(fault?{fault:{...fault}}:{});
   const settled=['no_due_work','goal_wake_obsolete','handoff_executed','activity_completed','goal_awaits_model_decision'].includes(reason);
   const done=await tx.query("UPDATE autonomy_cycles SET state=$2,usage=$3,reason=$4,finished_at=now(),decision=COALESCE(decision,'{}'::jsonb)||CASE WHEN work_expires_at IS NOT NULL AND NOT (COALESCE(decision,'{}'::jsonb) ? 'receiptPending') THEN '{\"receiptPending\":true}'::jsonb ELSE '{}'::jsonb END||$5::jsonb WHERE id=$1 AND bot_id=$6 AND tenant_id=$7 AND finished_at IS NULL RETURNING id",[claim.cycleId,settled?'completed':'ended',JSON.stringify(usage),reason,faultJson,claim.bot_id,claim.tenant_id]);
   if(!done.length)return;
   for(const wake of claim.wakes||[]){
    const activation=['activity','handoff-due','operator-wake'].includes(wake.reason);
    if(activation&&claim.consumeWake===wake.dedupe_key)await this.settleActivationWake(claim,wake,claim.retrySeconds??300,tx);
    else if(!activation)await tx.query('DELETE FROM autonomy_wakes WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND dedupe_key=$4 AND due_at=$5::timestamptz',[claim.bot_id,claim.tenant_id,claim.epoch,wake.dedupe_key,wake.scheduled]);
    else if(!claim.consumeWake&&reason!=='model_backoff')await tx.query("UPDATE autonomy_wakes SET due_at=GREATEST(due_at,now()+($5*interval '1 second')) WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND dedupe_key=$4 AND due_at=$6::timestamptz",[claim.bot_id,claim.tenant_id,claim.epoch,wake.dedupe_key,claim.retrySeconds??15,wake.scheduled]);
   }
   // Commit the model's rest choice with the cycle, independently of Goal reviews.
   if(claim.consumeWake&&claim.nextActivitySeconds!==undefined)
    await this.scheduleActivity(claim,claim.nextActivitySeconds,tx);
   await tx.query('UPDATE autonomy_daily_usage SET reserved_tokens=GREATEST(0,reserved_tokens-$3),used_tokens=used_tokens+$4,model_calls=model_calls+$5,tool_calls=tool_calls+$6,external_actions=external_actions+$7 WHERE bot_id=$1 AND tenant_id=$2 AND day=$8',[claim.bot_id,claim.tenant_id,claim.tokenLimit??claim.config.cycleTokenBudget,Math.max(0,usage.tokens),usage.modelCalls,usage.toolCalls,usage.externalActions,claim.day]);
   // Unresolved accepted work retains its original wake. Model changes to a
   // terminal/paused state stop it; ordinary activity keeps its own interval.
   const sleepState=reason==='waiting_receipt'||reason==='handoff_retry_wait'?'waiting_receipt':settled?'sleeping':'backoff';
   await tx.query("UPDATE autonomy_settings SET lease_owner=NULL,lease_until=NULL,state=$5,last_error=$6,next_wake_at=(SELECT min(due_at) FROM autonomy_wakes WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3),updated_at=now() WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND lease_owner=$4 RETURNING epoch",[claim.bot_id,claim.tenant_id,claim.epoch,claim.owner,sleepState,settled?null:reason]);
  });
 }
}
