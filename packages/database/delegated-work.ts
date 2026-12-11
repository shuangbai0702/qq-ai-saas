import type {Sql} from './index.js';
import {runtimeClient,type RuntimeCall} from '../shared/runtime-client.js';
import {currentCycle} from './autonomous-budget.js';

export type DelegationLease={id:string;owner:string};
/** Execution proof only. The cycle/configuration remains the permissions and budget authority. */
export async function delegatedWork(db:Sql,bot:any,lease:DelegationLease,call?:RuntimeCall){
 const [meta]=await db.query('SELECT id AS bot_id,tenant_id,generation,revision FROM bots WHERE id=$1 AND tenant_id=$2',[bot.id??bot.bot_id,bot.tenant_id]);
 if(!meta)throw Object.assign(Error('delegated_work_owner_missing'),{statusCode:409});
 return (call??runtimeClient(db))(meta,'tool',{operation:'get',data:{id:lease.id}});
}
export function ownsDelegatedWork(job:any,lease:DelegationLease,owner:{bot_id:string;tenant_id:string;id:string;epoch:number;generation:number;config_revision:number}){
 return !!job&&job.id===lease.id&&job.operation==='dsh_delegate'&&job.work_id===owner.id&&job.bot_id===owner.bot_id&&job.tenant_id===owner.tenant_id&&job.authority==='autonomous'&&job.mode_epoch===owner.epoch&&job.generation===owner.generation&&job.config_revision===owner.config_revision&&job.lease_owner===lease.owner&&job.state==='claimed'&&!job.cancel_requested&&+new Date(job.lease_until)>Date.now();
}
export function currentDelegatedWork(job:any,lease:DelegationLease,cycle:any,write=false){
 return currentCycle(cycle,write)&&ownsDelegatedWork(job,lease,cycle);
}
