import type {Sql} from './index.js';
import type {RuntimeCall} from '../shared/runtime-client.js';
import {lockBudgetCycle,activeCycle} from './autonomous-budget.js';
import {delegatedWork,currentDelegatedWork,type DelegationLease} from './delegated-work.js';

const conflict=(message:string)=>Object.assign(new Error(message),{statusCode:409});
export function toolRequestTotals(budget:any,source?:'main'|'dsh'){
 return Object.values(budget?.toolRequests||{}).filter((r:any)=>!source||r.source===source).length;
}
/** All tool invocations share the original cycle budget, including late DSH work. */
export async function cycleToolBudget(db:Sql,bot:any,v:{workId:string;epoch:number;requestId:string;delegation?:DelegationLease},call?:RuntimeCall){
 const proof=v.delegation?await delegatedWork(db,bot,v.delegation,call):undefined;
 return db.transaction(async tx=>{
  const cycle=await lockBudgetCycle(tx,bot,v.workId,v.epoch);
  if(!cycle||!v.delegation&&!activeCycle(cycle))throw conflict('tool_budget_owner_expired');
  if(v.delegation&&!currentDelegatedWork(proof,v.delegation,cycle))throw conflict('tool_budget_delegation_expired');
  const requests={...(cycle.budget.toolRequests||{})};
  // Retried transport never grants permission to invoke the tool a second time.
  if(requests[v.requestId])throw conflict('tool_request_already_reserved');
  const limit=cycle.budget.cycleToolCalls;
  if(!Number.isSafeInteger(limit)||limit<0||toolRequestTotals(cycle.budget)>=limit)throw conflict('tool_call_budget');
  requests[v.requestId]={source:v.delegation?'dsh':'main',delegation:v.delegation??null};
  await tx.query('UPDATE autonomy_cycles SET budget=$2 WHERE id=$1',[cycle.id,JSON.stringify({...cycle.budget,toolRequests:requests})]);
  if(cycle.finished_at){
   await tx.query("UPDATE autonomy_cycles SET usage=jsonb_set(usage,'{toolCalls}',to_jsonb(COALESCE((usage->>'toolCalls')::int,0)+1)) WHERE id=$1",[cycle.id]);
   await tx.query('UPDATE autonomy_daily_usage SET tool_calls=tool_calls+1 WHERE bot_id=$1 AND tenant_id=$2 AND day=$3',[cycle.bot_id,cycle.tenant_id,cycle.budget.day]);
  }
  return{used:toolRequestTotals({toolRequests:requests})};
 });
}
