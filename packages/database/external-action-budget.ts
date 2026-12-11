import type {Sql} from './index.js';
import {lockBudgetCycle,activeCycle} from './autonomous-budget.js';
import {runtimeClient} from '../shared/runtime-client.js';
import type {RuntimeCall} from '../shared/runtime-client.js';
import {delegatedWork,currentDelegatedWork,type DelegationLease} from './delegated-work.js';

const conflict=(message:string)=>Object.assign(new Error(message),{statusCode:409});
// QQ reservations belong to the original cycle budget, alongside model usage.
// Every platform locks that cycle before changing a reservation or settlement.
export async function externalCount(db:Sql,cycleId:string){
 const [r]=await db.query(`SELECT count(*) AS total FROM autonomy_cycles c CROSS JOIN LATERAL jsonb_each(COALESCE(c.budget->'qqExternalRequests','{}'::jsonb)) work CROSS JOIN LATERAL jsonb_each(work.value) e WHERE c.id=$1 AND e.value->>'status'<>'released'`,[cycleId]);
 return Number(r.total);
}
export async function checkExternalCapacity(db:Sql,cycle:any){
 const used=await externalCount(db,cycle.id),limit=cycle.budget.cycleExternalActions;
 if(!Number.isSafeInteger(limit)||limit<0||used>=limit)throw conflict('external_action_budget');
}
export async function settleCycleExternal(db:Sql,cycle:any){
 const count=await externalCount(db,cycle.id);
 // Late authoritative receipts update the original cycle/day, even after the
 // cycle owner stopped. Reserved/unknown effects always remain charged.
 if(cycle.finished_at){
  const delta=count-Number(cycle.usage?.externalActions||0);
  await db.query("UPDATE autonomy_cycles SET usage=jsonb_set(usage,'{externalActions}',$2::jsonb) WHERE id=$1",[cycle.id,JSON.stringify(count)]);
  if(delta)await db.query('UPDATE autonomy_daily_usage SET external_actions=external_actions+$3 WHERE bot_id=$1 AND tenant_id=$2 AND day=$4',[cycle.bot_id,cycle.tenant_id,delta,cycle.budget.day]);
 }
 return count;
}
type ExternalBudget={workId:string;epoch:number;logicalActionId:string;phase:'reserve'|'confirmed'|'unknown'|'released';delegation?:DelegationLease};
export async function qqExternalBudget(db:Sql,bot:any,v:ExternalBudget){
 const proof=v.phase==='reserve'&&v.delegation?await delegatedWork(db,bot,v.delegation):undefined;
 return db.transaction(tx=>qqExternalBudgetInTransaction(tx,bot,v,proof));
}
export async function qqExternalBudgetInTransaction(tx:Sql,bot:any,v:ExternalBudget,proof?:any){
  const cycle=await lockBudgetCycle(tx,bot,v.workId,v.epoch);
  if(v.phase==='reserve'&&cycle?.current_config?.rollout==='shadow')throw conflict('shadow禁止真实外部写入');
  if(!cycle||v.phase==='reserve'&&!v.delegation&&!activeCycle(cycle,true))throw conflict('自主外部动作工作已失效');
  if(v.phase==='reserve'&&v.delegation&&!currentDelegatedWork(proof,v.delegation,cycle,true))throw conflict('自主委托授权已失效');
  const requests={...(cycle.budget.qqExternalRequests||{})};
  const effects={...(requests[v.workId]||{})},old=effects[v.logicalActionId];
  if(v.phase==='reserve'){
   if(old&&old.status!=='released')return{reserved:true,status:old.status};
   await checkExternalCapacity(tx,cycle);
  }else if(!old)throw conflict('外部动作没有预留');
  // A protocol uncertainty/confirmation is irrevocable. Rejected platform
  // replies are still dispatched; only a proven pre-dispatch stop releases.
  const status=old&&['unknown','confirmed'].includes(old.status)?(v.phase==='confirmed'?'confirmed':old.status):v.phase==='reserve'?'reserved':v.phase;
  effects[v.logicalActionId]={status};
  requests[v.workId]=effects;
  await tx.query('UPDATE autonomy_cycles SET budget=$2 WHERE id=$1',[cycle.id,JSON.stringify({...cycle.budget,qqExternalRequests:requests})]);
  return{reserved:status!=='released',status,used:await settleCycleExternal(tx,cycle)};
}
export async function biliWorkEffects(db:Sql,bot:string,tenant:string,workId:string,call=runtimeClient(db) as RuntimeCall){
 const [current]=await db.query('SELECT id AS bot_id,tenant_id,generation,revision FROM bots WHERE id=$1 AND tenant_id=$2 AND deleted_at IS NULL',[bot,tenant]);
 if(!current)throw conflict('外部回执机器人不存在');
 return(await call(current,'tool',{operation:'effects',data:{workId}})).effects;
}
