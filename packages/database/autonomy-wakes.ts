import type {Sql} from './index.js';

type WakeRequest={
 tenantId:string;botId:string;epoch:number;reason:string;scope?:string;
 seconds?:number;notBefore?:number;replace?:boolean;
};

export async function refreshNextWake(tx:Sql,tenant:string,bot:string){
 await tx.query(`UPDATE autonomy_settings s SET next_wake_at=(SELECT min(due_at) FROM autonomy_wakes w
  WHERE w.bot_id=s.bot_id AND w.tenant_id=s.tenant_id AND w.epoch=s.epoch)
  WHERE s.bot_id=$1 AND s.tenant_id=$2`,[bot,tenant]);
}

// One timer per source. Observing an existing timer never brings it forward.
// Only an explicit scheduling decision can replace a pending deadline.
export async function scheduleWake(tx:Sql,request:WakeRequest){
 const {tenantId,botId,epoch,reason,scope='',seconds=0,notBefore=0,replace=false}=request;
 const key=reason+':'+scope;
 const [row]=await tx.query(`INSERT INTO autonomy_wakes(bot_id,tenant_id,dedupe_key,epoch,due_at,reason,scope)
  SELECT bot_id,tenant_id,$4,epoch,GREATEST(to_timestamp($8/1000.0),now()+$5*interval '1 second'),$6,$7
  FROM autonomy_settings s WHERE bot_id=$1 AND tenant_id=$2 AND epoch=$3 AND config->>'mode'='active'
   AND NOT EXISTS(SELECT 1 FROM autonomy_cycles c WHERE $6='operator-wake' AND c.bot_id=s.bot_id
    AND c.tenant_id=s.tenant_id AND c.epoch=s.epoch AND c.decision->>'activationWakeConsumed'=$4)
  FOR UPDATE OF s
  ON CONFLICT(bot_id,dedupe_key) DO UPDATE SET epoch=excluded.epoch,due_at=CASE
   WHEN $9 OR (autonomy_wakes.epoch<>excluded.epoch AND $6<>'handoff-due') THEN excluded.due_at
   ELSE GREATEST(autonomy_wakes.due_at,to_timestamp($8/1000.0)) END
  WHERE $9 OR autonomy_wakes.epoch<>excluded.epoch OR $6='handoff-due'
  RETURNING ceil(extract(epoch FROM due_at)*1000)::float8 AS due`,
  [botId,tenantId,epoch,key,Math.max(0,seconds),reason,scope,notBefore,replace]);
 if(row)await refreshNextWake(tx,tenantId,botId);
 return row?.due as number|undefined;
}

// A pending receipt observed by the executor and its delayed retry are the
// same source. Scanning the queue must not bypass an outstanding retry.
export function scheduleCompletion(db:Sql,source:{tenantId:string;botId:string;epoch:number;jobId:string},retry=false){
 const {jobId,...owner}=source;
 return db.transaction(tx=>scheduleWake(tx,{...owner,reason:'tool-completed',scope:jobId,seconds:retry?30:0,replace:retry}));
}
