"""Authenticated control-plane maintenance on the running member's owner.

The public tenant mutation schema excludes these internal commands. The API
derives administrator from the authenticated session, never a browser field.
"""
import re
import time
import uuid

OWNER_FORCE_COMPRESS_PHRASE='请帮我强制压缩'
OWNER_FORCE_COMPRESS_ISSUE='owner_force_compress_offer'
_PHRASE_TRIM=' \t\r\n\u3000\'\"‘’“”「」『』《》【】()（）.。!！?？,，'


def is_force_compress_command(text):
    if not isinstance(text,str):return False
    return text.strip(_PHRASE_TRIM)==OWNER_FORCE_COMPRESS_PHRASE


def record_force_compress_offer(store,scope,category,work_id=None):
    reflection=getattr(store,'reflection',None)
    db=getattr(store,'db',None)
    if reflection is None or db is None:return False
    detail={'category':str(category or 'bad_request'),'offeredAt':time.time()}
    if work_id:detail['workId']=str(work_id)
    try:
        reflection.checkpoint_issue(scope,0,OWNER_FORCE_COMPRESS_ISSUE,detail,resolved=False)
        db.commit()
        return True
    except Exception:
        return False


def clear_force_compress_offer(store,scope,reason='recovered'):
    reflection=getattr(store,'reflection',None)
    db=getattr(store,'db',None)
    if reflection is None or db is None:return False
    try:
        row=db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE scope=? AND checkpoint_id=0 AND kind=? AND status='open'",(scope,OWNER_FORCE_COMPRESS_ISSUE)).fetchone()
        if not row:return False
        reflection.checkpoint_issue(scope,0,OWNER_FORCE_COMPRESS_ISSUE,{'reason':reason,'resolvedAt':time.time()},resolved=True)
        db.commit()
        return True
    except Exception:
        return False


def has_force_compress_offer(store,scope):
    db=getattr(store,'db',None)
    if db is None:return False
    try:
        return bool(db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE scope=? AND checkpoint_id=0 AND kind=? AND status='open'",(scope,OWNER_FORCE_COMPRESS_ISSUE)).fetchone())
    except Exception:
        return False


def can_owner_force_compress(store,scope,bot_metrics=None):
    if has_force_compress_offer(store,scope):return True
    if isinstance(bot_metrics,dict) and (bot_metrics.get('lastFailure') or {}).get('type')=='BadRequestError':return True
    reflection=getattr(store,'reflection',None)
    if reflection is not None and callable(getattr(reflection,'dialogue_failure',None)):
        try:
            if reflection.dialogue_failure(scope):return True
        except Exception:pass
    return False


def start_owner_force_compress(store,owner,care,*,request_id=None):
    if not getattr(store,'shared_context',False):
        return {'ok':False,'started':False,'state':'not_started','reason':'unsupported_scope'},None
    jobs=getattr(store,'compression_jobs',None)
    if jobs is None:jobs={};store.compression_jobs=jobs
    reflection=store.reflection
    if any(j.get('state') in ('running','queued') for j in jobs.values()) or (reflection.task and not reflection.task.done()):
        return {'ok':True,'started':False,'state':'running','reason':'already_running'},None
    req_id=request_id or str(uuid.uuid4())
    data={'action':'admin_force_compress','requestId':req_id,'administrator':'owner:'+str(owner),'allowPartial':True,'discardUnavailable':False,'contentFilterRecovery':True}
    job=manage(store,data,care)
    task=reflection.task if job.get('started') else None
    return job,task

def refresh_completion(store,job):
    if job.get('state')!='pending_cleanup':return
    value=job.get('result') or {}
    checkpoint=(value.get('checkpoint') or {}).get('id',value.get('checkpointId'))
    db=getattr(store,'db',None)
    if db is None or type(checkpoint) is not int:return
    scope=job.get('scope','bot_shared')
    row=db.execute('''SELECT c.state,b.state FROM memory_reconstruction_checkpoints c
      JOIN memory_semantic_batches b ON b.checkpoint_id=c.id
      JOIN memory_semantic_purges p ON p.checkpoint_id=c.id WHERE c.id=? AND c.scope=?''',(checkpoint,scope)).fetchone()
    if row!=('consumed','retired'):return
    if db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE scope=? AND checkpoint_id=? AND status='open' AND kind IN ('semantic_retirement','native_legacy_cleanup','native_history_cleanup')",(scope,checkpoint)).fetchone():return
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'semantic_media_owned' in tables and db.execute("SELECT 1 FROM semantic_media_owned WHERE state='pending' LIMIT 1").fetchone():return
    if 'semantic_media_protocol_issues' in tables and db.execute('SELECT 1 FROM semantic_media_protocol_issues LIMIT 1').fetchone():
        # Only a durable retirement and purge can attribute a protocol issue
        # to an earlier batch. Keep unknown and current events blocking.
        if 'semantic_media_retired_events' not in tables:return
        total,prior=db.execute("""SELECT count(*),count(p.checkpoint_id)
          FROM semantic_media_protocol_issues i
          LEFT JOIN semantic_media_retired_events e ON e.event=i.event AND e.checkpoint_id<?
          LEFT JOIN memory_reconstruction_checkpoints c ON c.id=e.checkpoint_id AND c.scope=? AND c.state='consumed'
          LEFT JOIN memory_semantic_batches b ON b.checkpoint_id=c.id AND b.scope=c.scope AND b.state='retired'
          LEFT JOIN memory_semantic_purges p ON p.checkpoint_id=b.checkpoint_id""",(checkpoint,scope)).fetchone()
        if total!=prior:return
        job['priorBatchMediaIssues']=prior
    job['state']='completed';job['finishedAt']=time.time()


def manage(store,data,care):
    status_only=data.get('action')=='admin_force_compress_status'
    allowed={'action','requestId'} if status_only else {'action','requestId','administrator','allowPartial','discardUnavailable','contentFilterRecovery'}
    request_id=data.get('requestId')
    if set(data)-allowed or not (allowed-{'discardUnavailable','contentFilterRecovery'})<=set(data) or not isinstance(request_id,str) or not re.fullmatch(r'[a-fA-F0-9-]{36}',request_id):
        return {'error':'维护请求无效','status':400}
    scope='bot_shared'
    jobs=getattr(store,'compression_jobs',None)
    if jobs is None:jobs={};store.compression_jobs=jobs
    if request_id in jobs:
        if not status_only and jobs[request_id].get('scope','bot_shared')!=scope:
            return {'error':'维护请求已绑定其他会话','status':409}
        refresh_completion(store,jobs[request_id]);return dict(jobs[request_id])
    if status_only:return {'error':'维护请求不存在或运行实例已更换','status':404}
    administrator=data.get('administrator')
    if not isinstance(administrator,str) or not administrator.strip() or type(data.get('allowPartial')) is not bool or type(data.get('discardUnavailable',False)) is not bool or type(data.get('contentFilterRecovery',False)) is not bool:
        return {'error':'管理员维护凭据无效','status':400}
    if bool(store.shared_context)!=(scope=='bot_shared'):return {'error':'压缩范围与当前账号的主Journal模式不符','status':409}
    # A diagnostic cache must never veto an authorized compression. Committed
    # request IDs remain idempotent in the existing checkpoint override table.
    finished=[key for key,value in jobs.items() if value.get('state') not in ('running','queued')]
    for key in finished[:-31]:jobs.pop(key,None)
    reflection=store.reflection
    from autonomy import decision_token_limit
    # Maintenance is not a small autonomous decision. Isolate its task from a
    # borrowed decision budget and use the same provider settings as automatic
    # compression; an extra cap can consume all output in reasoning alone.
    limit_token=decision_token_limit.set(None)
    failure=None
    content_filter_recovery=bool(data['contentFilterRecovery']) if 'contentFilterRecovery' in data else bool(data['allowPartial'])
    try:
        # create_task inherits the isolated context; the API caller and
        # unrelated foreground tasks keep their own decision budgets.
        result=reflection.force_compress_once(scope,allow_partial=data['allowPartial'],administrator=administrator,request_id=request_id,discard_unavailable=data.get('discardUnavailable',False),content_filter_recovery=content_filter_recovery)
    except Exception as error:
        failure=type(error).__name__
        result={'started':False,'reason':failure}
    finally:
        decision_token_limit.reset(limit_token)
    job={'ok':True,'requestId':request_id,'scope':scope,'state':'running' if result.get('started') else 'not_started','startedAt':time.time(),**result}
    jobs[request_id]=job
    if failure:
        job.update(state='failed',finishedAt=time.time())
        return dict(job)
    if not result.get('started'):return dict(job)
    task=reflection.task
    care.track(store,task)
    def completed(done):
        job['finishedAt']=time.time()
        if done.cancelled():job['state']='cancelled';return
        error=done.exception()
        if error:job['state']='failed';job['reason']=type(error).__name__;return
        value=done.result()
        if isinstance(value,dict) and value.get('ok') is True and value.get('reason')=='unreplied_tail_reset':
            job['state']='completed';job['result']=value;return
        job['state']='pending_cleanup' if isinstance(value,dict) and value.get('ok') is True else 'failed'
        if not isinstance(value,dict):job['reason']='completion_unconfirmed'
        if isinstance(value,dict):job['result']=value
        refresh_completion(store,job)
    task.add_done_callback(completed)
    return dict(job)
