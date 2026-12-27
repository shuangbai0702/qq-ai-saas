"""DSH execution ownership on the existing Pipeline tool rows.

Admission transfers only the accepted task, never the foreground Writer or a
copy of its conversation. Started tasks are not replayed after executor loss.
"""
import hashlib,json,time,uuid
import pipeline_tools as tasks

OPERATION='dsh_delegate'


def admit(db,settings,parent,call_id,inputs,*,self_id,journal_scope,internal=None,budget=None):
    if not isinstance(call_id,str) or not call_id or len(call_id)>256:raise ValueError('dsh_tool_call_identity_required')
    if not str(self_id).isdigit() or settings.get('expectedUin') and str(self_id)!=str(settings['expectedUin']):raise ValueError('dsh_account_mismatch')
    digest=hashlib.sha256(json.dumps(inputs,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    id=tasks.key(settings['botId'],parent['work_id'],call_id)
    with db:
        old=tasks.row(db,id)
        if old:
            r=old['request']
            if not r or r.get('operation')!=OPERATION or r.get('args_digest')!=digest or any(r.get(k)!=v for k,v in parent.items() if k!='origin_scope') or old['scope']!=parent['origin_scope']:
                raise ValueError('dsh_admission_conflict')
            return tasks.view(old)
        tasks.validate_parent(db,settings,parent)
        request={**parent,'operation':OPERATION,'step_id':call_id,'args_digest':digest,'input':inputs,
                 'self_id':str(self_id),'journal_scope':journal_scope,'cancel_requested':False,
                 'internal':internal,'budget':budget,'write':False}
        db.execute("INSERT INTO pipeline_events(scope,subject,event,at,source,stage,status,reason,work_id,fingerprint,authority_epoch,expires_at,execution_started,request,updated_at) VALUES(?,?,?,?,'tool','model_tools','received','',?,?,?,NULL,0,?,?)",
                   (parent['origin_scope'],parent['sender_id'],id,time.time(),parent['work_id'],call_id,parent.get('mode_epoch'),json.dumps(request,ensure_ascii=False,separators=(',',':')),time.time()))
        return tasks.view(tasks.row(db,id))


def error_code(error):
    # Do not expose arbitrary provider bodies, arguments or credentials.
    from model_request_budget import ModelBudgetRejected
    from tool_outcome import WorkBudgetExceeded
    if isinstance(error,ModelBudgetRejected):return error.code
    if isinstance(error,WorkBudgetExceeded) and str(error) in ('request_token_budget','token_budget','model_call_budget','tool_call_budget'):
        return str(error)
    if isinstance(error,ValueError) and str(error) in {
        'dsh_group_target_denied','dsh_group_tool_unavailable','dsh_group_work_mismatch',
        'dsh_group_scope_mismatch','dsh_group_arguments_invalid','dsh_task_lease_stale',
        'dsh_task_identity_mismatch','dsh_tool_unavailable','dsh_callback_rejected',
        'dsh_delegation_failed','dsh_bridge_unavailable','dsh_final_missing','dsh_final_contract_invalid',
        'dsh_configuration_changed','dsh_parent_changed','dsh_callback_invalid',
        'dsh_continue_session_missing','dsh_already_running','dsh_invalid_continuation','invalid_dsh_task_continuation',
    }:return str(error)
    return type(error).__name__


def failure(code):
    # This is a computation outcome, not a claim about an external operation.
    # QQ/Bilibili dispatch receipts remain with their original executor.
    if code in ('model_budget_exhausted','model_token_budget_exhausted','model_daily_budget_exhausted','request_token_budget','token_budget','model_call_budget','tool_call_budget'):
        detail='委托达到'+('当日' if code=='model_daily_budget_exhausted' else '本次')+'执行预算，未取得完整结论。沿用已有依据，仅在必要时缩小范围补查。'
    elif code=='dsh_continue_session_missing':
        detail='未找到可续接的原委托会话（continue_task 仅在同一条消息的同一次 Work 内有效，跨新消息不能续接旧任务）。DSH 和联网能力本身正常，请省略 continue_task 参数直接发起新的独立委托。'
    elif code=='dsh_already_running':
        detail='同一委托任务仍在后台执行中，无需重复发起。'
    elif code in ('dsh_invalid_continuation','invalid_dsh_task_continuation'):
        detail='continue_task 参数无效（不能与当前调用 ID 相同，也不能与 image 参数同时使用）。DSH 本身正常，如需新查请省略 continue_task 重新发起委托。'
    else:detail='委托未能完整结束（'+code+'）。'
    return {'execution':'failed','receipt':{'status':'not_applicable'},'error':{'code':code,'retry':'never'},
            'text':detail+'已确认操作以原回执为准，未确认操作不能认定未执行，也不会自动重放。'}


def finish(db,id,owner,result):
    with db:
        value=tasks.row(db,id)
        if not tasks.same_lease(value,owner):return False
        tasks.settle(db,value,result)
        return True


def pending(db):
    return [v for v in tasks.rows(db) if v['request'] and v['request']['operation']==OPERATION and v['status'] in tasks.ACTIVE]


def claim(db,settings,live):
    """Reconcile this member's lost executors and claim independent tasks."""
    result=[]
    with db:
        for value in pending(db):
            r=value['request'];id=value['event']
            stale=any(r.get(k)!=settings[v] for k,v in (('bot_id','botId'),('tenant_id','tenantId'),('generation','generation'),('config_revision','revision')))
            if value['status']=='waiting' and id not in live:
                if value['execution_started']:
                    tasks.settle(db,value,failure('executor_interrupted'));continue
                # Claim and process loss before the first execution await is
                # provably unstarted. Only that case may acquire a new owner.
                db.execute("UPDATE pipeline_events SET status='received',lease_owner=NULL,lease_until=NULL WHERE source='tool' AND event=?",(id,))
                value=tasks.row(db,id)
            if value['status']=='waiting' and not r.get('cancel_requested'):continue
            if stale or r.get('cancel_requested'):
                tasks.settle(db,value,failure('task_revoked' if stale else 'task_canceled'));continue
            if value['status']!='received':continue
            owner=str(uuid.uuid4())
            db.execute("UPDATE pipeline_events SET status='waiting',lease_owner=?,lease_until=?,updated_at=? WHERE source='tool' AND event=? AND status='received'",(owner,time.time()+210,time.time(),id))
            result.append(tasks.view(tasks.row(db,id)))
    return result


def renew(db,settings,id,owner):
    with db:
        value=tasks.row(db,id)
        if not tasks.same_lease(value,owner):return False
        r=value['request']
        if any(r.get(k)!=settings[v] for k,v in (('generation','generation'),('config_revision','revision'))):return False
        db.execute("UPDATE pipeline_events SET lease_until=?,execution_started=1,updated_at=? WHERE source='tool' AND event=?",(time.time()+210,time.time(),id))
        return True


def proof(job):
    return {k:job[k] for k in ('bot_id','tenant_id','generation','config_revision','origin_scope','origin_event','sender_id','authority','work_id','mode_epoch') if k in job}|{'delegation':{'id':job['id'],'owner':job['lease_owner']}}
