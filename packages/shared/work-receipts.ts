import type {RuntimeCall,MemberIdentity} from './runtime-client.js';
import type {WorkEffect,WorkOutcome} from '../contracts/work-receipts.js';

function checkedEffects(value:unknown):WorkEffect[]{
 if(!Array.isArray(value)||value.some(e=>!['confirmed','rejected','unknown'].includes(e?.status)))throw new Error('invalid_work_effects');
 return value;
}

/** Query the same member generation as the original receipt. A missing or
 * invalid tool response is uncertainty, never proof of an empty ledger. */
export async function readToolEffects(call:RuntimeCall,member:MemberIdentity,workId:string){
 const response=await call(member,'tool',{operation:'effects',data:{workId}});
 const effects=checkedEffects(response?.effects);
 const ids=new Set<string>();
 for(const effect of effects){
  if(typeof effect.id!=='string'||!effect.id||ids.has(effect.id)||!['dsh','bilibili'].includes(effect.source??''))throw new Error('invalid_tool_effect');
  ids.add(effect.id);
 }
 return effects;
}

export async function reconcileWorkEffects<T extends WorkOutcome>(call:RuntimeCall,member:MemberIdentity,id:string,result:T){
 const external=await readToolEffects(call,member,id);
 const byId=new Map(external.map(effect=>[effect.id,effect]));
 const effects=checkedEffects(result.effects??[]).map(effect=>{
  const latest=byId.get(effect.id);
  if(!latest||latest.source!==effect.source)return effect;
  byId.delete(effect.id);
  return latest;
 });
 effects.push(...byId.values());
 const uncertain=effects.some(e=>e.status==='unknown');
 const status=uncertain?(effects.some(e=>e.status==='confirmed')?'partial':'unknown'):result.status;
 return {...result,status,effects};
}

/** Recovery and the administrator view both read the original Work. Neither
 * path has an execution permit. A retired Work can still own tool receipts. */
export async function readWorkReceipt(call:RuntimeCall,member:MemberIdentity,id:string,timeoutMs:number){
 const receipt=await call(member,'receipt',{id},timeoutMs);
 const absent=receipt?.exists===false&&receipt.active===false&&Array.isArray(receipt.effects)&&!receipt.effects.length;
 const result:WorkOutcome=receipt?.result??{status:absent?'blocked':'unknown',effects:receipt?.effects??[]};
 if(!['completed','blocked','canceled','partial','unknown','failed','error'].includes(result.status)||!Array.isArray(result.effects))throw new Error('invalid_work_receipt');
 const verified=await reconcileWorkEffects(call,member,id,result);
 // A known dispatch may become final without proving the whole task succeeded.
 // A different child's success can never resolve a missing or unmatched ID.
 const awaitingTool=result.status==='unknown'&&result.effects.some(e=>e.source&&e.status==='unknown');
 if(receipt.active===false&&(absent||awaitingTool)&&verified.effects.length&&verified.effects.every(e=>e.status!=='unknown')){
  verified.status=verified.effects.some(e=>e.status==='confirmed')?'partial':'blocked';
 }
 return verified;
}
