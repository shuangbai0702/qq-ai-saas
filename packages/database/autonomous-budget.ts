import type {Sql} from './index.js';
import {runtimeStatus} from '../shared/runtime-status.js';

/** Lock the original cycle before updating any model/tool/external reservation. */
export async function lockBudgetCycle(db:Sql,bot:any,workId:string,epoch:number){
 const params=[workId,bot.id??bot.bot_id,bot.tenant_id,epoch];
 await db.query('SELECT id FROM autonomy_cycles WHERE id=$1 AND bot_id=$2 AND tenant_id=$3 AND epoch=$4 FOR UPDATE',params);
 const [cycle]=await db.query(`SELECT c.*,c.state AS action_status,c.work_expires_at AS expires_at,s.epoch AS current_epoch,s.config AS current_config,b.generation AS current_generation,b.revision AS current_revision,b.health,b.desired_state,b.deleted_at
 FROM autonomy_cycles c JOIN autonomy_settings s ON s.bot_id=c.bot_id AND s.tenant_id=c.tenant_id JOIN bots b ON b.id=c.bot_id AND b.tenant_id=c.tenant_id
 WHERE c.id=$1 AND c.bot_id=$2 AND c.tenant_id=$3 AND c.epoch=$4`,params);
 return cycle;
}
export function currentCycle(cycle:any,write=false){
 return !!cycle&&cycle.current_epoch===cycle.epoch&&cycle.current_config.mode==='active'&&(!write||(cycle.current_config.rollout??'live')==='live')&&cycle.current_generation===cycle.generation&&cycle.current_revision===cycle.config_revision&&runtimeStatus(cycle).online;
}
export function activeCycle(cycle:any,write=false){
 return currentCycle(cycle,write)&&!cycle.finished_at&&cycle.action_status==='acting'&&+new Date(cycle.expires_at)>Date.now();
}
