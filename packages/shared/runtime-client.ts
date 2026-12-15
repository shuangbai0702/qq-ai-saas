import {allowsInFlightBaseRevision} from './web-base-revision.js';
import type {Sql} from '../database/index.js';
import {runtimeIpc} from './runtime-ipc.js';

import type {AutonomyConfig,InternalWork} from '../contracts/autonomous.js';
import type {WorkEffect,WorkOutcome} from '../contracts/work-receipts.js';

export interface MemberIdentity {
 bot_id:string;tenant_id:string;generation:number;revision:number;
}
type Empty=Record<string,never>;
type Fields=Record<string,unknown>;
interface RuntimeSnapshot {
 foregroundBusy:boolean;feedbackVersion?:number;modelRetrySeconds?:number;proactiveEnabled?:boolean;
 canceledHandoffs?:unknown[];agreementStates?:unknown[];pendingHandoffs?:{id:string}[];
 foregroundFeedback?:{result?:{evidence?:Fields[];toolResults?:Fields[]}};event?:{at:number;phase:string};nextEventCheckSeconds?:number;
}
export type ToolOperation='admit'|'advance'|'ack'|'pending'|'list'|'get'|'cancel'|'claim'|'effects'|'budget_receipt'|'receipt'|'completion'|'validate_parent';
type ToolRequest={operation:'effects';data:{workId:string}}|{operation:Exclude<ToolOperation,'effects'>;data:Fields};
interface RuntimeOperations {
 policy:[{tenantId:string;botId:string;generation:number;revision:number;epoch:number;config:AutonomyConfig;
          issuedAt:number;until:number;cycleId:string;actionId:string;observedThrough:number;latestFeedback?:unknown},
         {epoch:number;pendingHandoffs:boolean;modelRetrySeconds:number}];
 snapshot:[Empty,RuntimeSnapshot];
 execute:[{work:InternalWork;action:Fields},WorkOutcome];
 receipt:[{id:string},{exists:boolean;active:boolean;effects:WorkEffect[];result?:WorkOutcome|null}];
 cancel:[Empty,{ok:boolean}];
 handoff_ack:[{epoch:number;id:string;receipt:unknown},unknown];
 agreement_tasks:[{epoch:number;states:unknown[]},{applied:boolean;reason?:string}];
 video_input:[{scope:string;event:string;owner:string;resolve?:boolean},{valid?:boolean;sources?:(string|null)[]}];
 tool:[ToolRequest,Fields|null];
}
type Operation=keyof RuntimeOperations;
export type RuntimeCall=<K extends Operation>(bot:MemberIdentity,operation:K,body:RuntimeOperations[K][0],timeoutMs?:number)=>Promise<RuntimeOperations[K][1]>;


/** Existing authenticated member IPC; model/receipt callers share one route. */
export function runtimeClient(db:Sql):RuntimeCall{
 return async(bot,operation,body,timeoutMs=3000)=>{
  const [current]=await db.query('SELECT runtime_mode,group_id,generation,revision,desired_state FROM bots WHERE id=$1 AND tenant_id=$2 AND deleted_at IS NULL',[bot.bot_id,bot.tenant_id]);
  if(!current||current.generation!==bot.generation)throw new Error('runtime_identity_changed');
  // Incoming preparation may start new inference only for a running Bot.
  // Other operations must still be able to settle an already-issued receipt.
  if(operation==='video_input'&&current.desired_state!=='running')throw new Error('runtime_not_running');
  let payload:unknown=body;
  if(current.revision!==bot.revision){
   if(operation!=='tool'||!await allowsInFlightBaseRevision(db,bot.bot_id,bot.tenant_id,bot.revision,current.revision))throw new Error('runtime_identity_changed');
   payload={...body,requestRevision:bot.revision};
  }
  let port:number,route:string,token:string,groupGeneration:number|undefined;
  if(current.runtime_mode==='shared'){
   const [g]=await db.query('SELECT g.* FROM runtime_groups g JOIN group_members m ON m.group_id=g.id WHERE m.bot_id=$1',[bot.bot_id]);if(!g)throw new Error('runtime_group_missing');
   port=g.health_port;route=`/members/${bot.bot_id}/autonomous/${operation}`;token=g.token;groupGeneration=g.generation;
  }else{
   const [i]=await db.query('SELECT ai_port,token FROM instances WHERE bot_id=$1',[bot.bot_id]);if(!i)throw new Error('runtime_instance_missing');
   port=i.ai_port+1;route=`/autonomous/${operation}`;token=i.token;
  }
  const headers:Record<string,string>={Authorization:'Bearer '+token,'Content-Type':'application/json','X-Member-Generation':String(bot.generation),'X-Member-Revision':String(current.revision)};
  if(groupGeneration!==undefined)headers['X-Group-Generation']=String(groupGeneration);
  try{
   const response=await runtimeIpc(port,route,{method:'POST',headers,body:payload,timeoutMs});
   if(!response.ok)throw new Error('autonomous_ipc_'+response.status);
   const value=await response.json();
   if(operation!=='tool'&&operation!=='handoff_ack'){
    if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('invalid_runtime_response');
    if(operation==='snapshot'&&typeof value.foregroundBusy!=='boolean')throw new Error('invalid_runtime_snapshot');
    if(operation==='policy'&&value.epoch!==(body as RuntimeOperations['policy'][0]).epoch)throw new Error('invalid_runtime_policy');
    if(operation==='execute'&&(!Array.isArray(value.effects)||typeof value.status!=='string'))throw new Error('invalid_runtime_execution');
    if(operation==='receipt'&&(typeof value.exists!=='boolean'||typeof value.active!=='boolean'||!Array.isArray(value.effects)))throw new Error('invalid_runtime_receipt');
    if(operation==='video_input'&&('resolve' in body&&body.resolve?!Array.isArray(value.sources):value.valid!==true))throw new Error('invalid_runtime_video_input');
   }
   return value;
  }catch(error){
   // Preserve the original classification, but identify the failed control
   // operation without retaining request bodies, credentials or destinations.
   if(error instanceof Error)Object.assign(error,{runtimeOperation:operation});
   throw error;
  }
 };
}
