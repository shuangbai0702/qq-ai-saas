"""Companion scheduling: local eligibility, one ordinary AstrBot model turn.
Mechanism references: DSH speak-up, Cortico QQ proactive and AstrBot dsh-initiate.
No secondary model, no implicit recipients, no separate web server.
"""
import time,json,re,random,asyncio,uuid
import companion_state
import autonomy
from message_layout import split_messages
from datetime import datetime,timezone,timedelta
from autonomy import ZONE,quiet,paused,release_unstarted
# Internal proactive anchor: a clearly platform-authored event, never the
# recipient's words and never a "say something" order. Silence ([NO_REPLY])
# is the default when nothing is genuinely worth sharing.
PROACTIVE_ANCHOR='[平台内部主动时刻]'
PROACTIVE_PROMPT=PROACTIVE_ANCHOR+'\n{"kind":"proactive_moment","meaning":"平台调度的一次主动机会；没有用户新消息，本条不是对方发言。有真实值得分享或对方会感兴趣的内容时，才简短自然地说一两句；话题若来自自己的研究或兴趣，以自己的新想法自然分享，不能改称对方曾提出；只有真实对方原话才能归于对方。没有合适内容就只输出[NO_REPLY]，不为找话题打扰对方。"}'


def initialize(db):
    companion_state.initialize(db)
    autonomy.initialize(db)
    db.executescript('''DROP TABLE IF EXISTS initiative_checks;
    DROP TABLE IF EXISTS initiative_schedule;
    CREATE TABLE IF NOT EXISTS deliveries(scope TEXT,day TEXT,count INTEGER,last_sent REAL,PRIMARY KEY(scope,day));''')
    db.execute('CREATE TABLE IF NOT EXISTS initiative_pauses(scope TEXT PRIMARY KEY,until REAL)')
    db.executescript('''CREATE TABLE IF NOT EXISTS contacts(scope TEXT PRIMARY KEY,subject TEXT,self_id TEXT,last_user REAL,last_bot REAL DEFAULT 0,last_attempt REAL DEFAULT 0,unanswered INTEGER DEFAULT 0,opted_out INTEGER DEFAULT 0,last_text TEXT DEFAULT '',last_output TEXT DEFAULT '');''')
    columns={r[1] for r in db.execute('PRAGMA table_info(contacts)')}
    for column in ('last_user_event','last_bot_event'):
        if column not in columns:db.execute('ALTER TABLE contacts ADD COLUMN '+column+' TEXT')

def incoming(db,scope,subject,self_id,text,now,directed=True,*,event=None):
    # Chat is evidence for the existing model calls. A quoted refusal, goodbye
    # or a bystander's wording cannot permanently disable an entire session.
    # opted_out is retained for explicit operator controls and legacy review.
    db.execute('INSERT INTO contacts(scope,subject,self_id,last_user,last_text,last_user_event,opted_out) VALUES(?,?,?,?,?,?,0) ON CONFLICT(scope) DO UPDATE SET subject=excluded.subject,self_id=excluded.self_id,last_user=excluded.last_user,last_text=excluded.last_text,last_user_event=excluded.last_user_event,unanswered=CASE WHEN ? THEN 0 ELSE contacts.unanswered END',(scope,subject,self_id,now,text[:500],str(event) if event is not None else None,int(directed)))
    if directed:
        db.execute('DELETE FROM initiative_pauses WHERE scope=?',(scope,))
    db.execute('DELETE FROM initiative_pauses WHERE until<=?',(now,))
    db.commit()

def outgoing(db,scope,text,now,*,event=None):
    db.execute('UPDATE contacts SET last_bot=?,last_output=?,last_bot_event=? WHERE scope=?',(now,text[:500],str(event) if event is not None else None,scope));db.commit()

def sweep_reason(db,cfg,now):
    """Transparent reason for a proactive sweep that produced nothing (D7.1).

    The daily send budget being exhausted is encoded separately from a
    genuinely empty candidate set, and the owner path's status stays explicit.
    This reports facts only: no owner quota is added and no default changes.
    """
    b=cfg.get('behavior') or {}
    if b.get('enabled',True) is False or not (cfg.get('proactive') or b.get('ownerContactEnabled',autonomy.BEHAVIOR_DEFAULTS['ownerContactEnabled'])):return {'reason':'disabled'}
    if quiet(cfg,now):return {'reason':'quiet_hours'}
    day=datetime.fromtimestamp(now,ZONE).date().isoformat()
    limit=b.get('dailyProactiveLimit',10)
    total=db.execute('SELECT coalesce(sum(count),0) FROM deliveries WHERE day=?',(day,)).fetchone()[0]
    budget={'used':int(total),'limit':limit}
    if total>=limit:return {'reason':'budget_exhausted','budget':budget,'owner':'not_considered_daily_budget_exhausted'}
    if autonomy.owner_delivery_candidate(db,cfg,now):return {'reason':'ok_owner','budget':budget}
    return {'reason':'no_candidates','budget':budget,'owner':'not_due'}


def candidates(db,cfg,now,rng=random.random):
    b=cfg.get('behavior') or {}
    if b.get('enabled',True) is False or not (cfg.get('proactive') or b.get('ownerContactEnabled',autonomy.BEHAVIOR_DEFAULTS['ownerContactEnabled'])) or quiet(cfg,now):return []
    day=datetime.fromtimestamp(now,ZONE).date().isoformat()
    total=db.execute('SELECT coalesce(sum(count),0) FROM deliveries WHERE day=?',(day,)).fetchone()[0]
    if total>=b.get('dailyProactiveLimit',10):return []
    owner_item=autonomy.owner_delivery_candidate(db,cfg,now)
    if owner_item:return [owner_item]
    return []  # Other proactive decisions belong to the main autonomous activation.


def reserve(db,cfg,item,now):
    day=datetime.fromtimestamp(now,ZONE).date().isoformat();b=cfg.get('behavior') or {}
    if not b.get('enabled',True) or quiet(cfg,now) or not (b.get('ownerContactEnabled',autonomy.BEHAVIOR_DEFAULTS['ownerContactEnabled']) if item.get('owner_contact') else cfg.get('proactive')):return False
    # Reserve before enqueue. Failure consumes an attempt instead of retry-spending.
    with db:
        total=db.execute('SELECT coalesce(sum(count),0) FROM deliveries WHERE day=?',(day,)).fetchone()[0]
        if total>=b.get('dailyProactiveLimit',10):return False
        r=db.execute('SELECT last_user,opted_out,unanswered FROM contacts WHERE scope=?',(item['scope'],)).fetchone()
        if not r or r[0]!=item['last_user'] or r[1] or paused(db,item['scope'],now) or r[2]>=b.get('maxUnanswered',4):return False
        if item.get('owner_contact'):
            if not autonomy.owner_delivery_current(db,cfg,item,now):return False
            # A positive decision is consumed once, even if the reply model
            # stays silent. Refunding an unsent message must not create a
            # new model attempt on every five-second scheduler sweep.
            if not db.execute('UPDATE autonomy_owner SET allowed=2 WHERE owner=? AND checked=? AND version=? AND allowed=1',
                              (str(b.get('ownerUin') or ''),item['owner_checked'],item['owner_version'])).rowcount:return False
        if item.get('contact_subject'):
            if not companion_state.member_current(db,item['scope'],item['contact_subject'],item['contact_seen'],now):return False
            changed=db.execute('UPDATE companion_members SET attempt=?,unanswered=unanswered+1 WHERE scope=? AND subject=? AND unanswered<? AND attempt<?',(now,item['scope'],item['contact_subject'],b.get('maxUnanswered',4),now-b.get('proactiveIntervalSeconds',3600))).rowcount
            if not changed:return False
        db.execute('UPDATE contacts SET last_attempt=?,unanswered=unanswered+1 WHERE scope=?',(now,item['scope']))
        db.execute('INSERT INTO deliveries VALUES(?,?,1,?) ON CONFLICT(scope,day) DO UPDATE SET count=count+1,last_sent=excluded.last_sent',(item['scope'],day,now))
    return True


def event_was_queued(platform,event):
    """Prove a synchronous commit exception happened before Queue.put_nowait."""
    queue=getattr(platform,'_event_queue',None)
    entries=getattr(queue,'_queue',None)
    return None if entries is None else any(value is event for value in entries)


def release_unstarted_handoff(db,item,key,contact_reserved):
    """Return only reservation stages that are known to have been acquired."""
    if contact_reserved:release_unstarted(db,item,key)
    else:autonomy.settle_send(db,key,'released')


def acquire_initiative_reservation(db,item,key,cfg,now):
    """Acquire send budget then contact quotas, unwinding only acquired stages."""
    if not autonomy.reserve_send(db,item['scope'],key,cfg,now):return False
    item['reserved_at']=now
    try:
        if not reserve(db,cfg,item,now):
            autonomy.settle_send(db,key,'released')
            return False
    except BaseException:
        release_unstarted_handoff(db,item,key,False)
        raise
    return True


def commit_reserved_event(platform,event,db,item,key,contact_reserved):
    """Transfer a reservation only after synchronous queue acceptance."""
    try:platform.commit_event(event)
    except BaseException:
        if event_was_queued(platform,event) is False:
            release_unstarted_handoff(db,item,key,contact_reserved)
        raise

def split_text(text,limit=4):
    return split_messages(text,limit)

async def resume_scope_input(core,id,lease,store,settings):
    """Resume one durable unprocessed ingress, never an unknown external effect."""
    # Native admission can await protocol preparation before bind creates its
    # ledger row. Its queue/task still owns that delivery; a retry deadline is
    # not permission to enqueue it again while that owner is alive.
    if getattr(store,'ingress',0):return False
    writer=getattr(getattr(store,'model_writer',None),'owner',None)
    voice_waiting=bool(writer and getattr(writer,'_hosted_voice_waiting',False))
    video_waiting=False
    queue=getattr(core,'event_queue',None)
    if queue is not None and queue.qsize()>0:
        # The shared SDK queue contains other members too. Only this member's
        # already-enqueued input owns its recovery slot; unrelated continuous
        # traffic must not prevent draining this member's compression boundary.
        entries=getattr(queue,'_queue',None)
        if entries is None or any(not callable(getattr(event,'get_platform_id',None)) or event.get_platform_id()==id for event in entries):return False
    for task,event in getattr(getattr(core,'event_bus',None),'_pending_tasks',{}).items():
        if not task.done() and event.get_platform_id()==id:
            if getattr(task,'_hosted_video_waiting',False):video_waiting=True
            elif not (voice_waiting and task is writer):return False
    from input_reconciliation import reconcile
    reconcile(store.db,store.reflection)
    # Protocol redelivery may already have a terminal original Work. Reconcile
    # only queue bookkeeping; never manufacture a response or replay effects.
    with store.db:
        store.db.execute("""UPDATE pipeline_work_inputs AS i SET status='pending',owner=NULL
          WHERE i.status IN ('queued','owned') AND i.identity IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM pipeline_scope_work w WHERE w.scope=i.scope)
          AND EXISTS(SELECT 1 FROM pipeline_events e WHERE e.scope=i.scope AND e.subject=i.subject AND e.event=i.event
            AND (e.execution_started=0 AND e.reason IN ('cancelled','runtime_restarted') OR e.reason='context_capacity_ready') AND e.attempted=0 AND e.confirmed=0
            AND e.status IN ('blocked','interrupted'))""")
        store.db.execute("""UPDATE pipeline_work_inputs AS i SET status=CASE WHEN EXISTS
          (SELECT 1 FROM pipeline_events e WHERE e.scope=i.scope AND e.subject=i.subject AND e.event=i.event
           AND e.status IN ('sent','silent','superseded','combined') AND e.attempted=e.confirmed)
          THEN 'settled_duplicate' ELSE 'blocked_unknown' END
          WHERE i.status IN ('pending','queued') AND NOT EXISTS (SELECT 1 FROM pipeline_scope_work w WHERE w.scope=i.scope)
          AND NOT EXISTS(SELECT 1 FROM pipeline_events e WHERE e.scope=i.scope AND e.subject=i.subject AND e.event=i.event
            AND (e.execution_started=0 AND e.reason IN ('cancelled','runtime_restarted') OR e.reason='context_capacity_ready') AND e.attempted=0 AND e.confirmed=0
            AND e.status IN ('blocked','interrupted') AND i.identity IS NOT NULL)
          AND EXISTS (SELECT 1 FROM pipeline_events e WHERE e.scope=i.scope AND e.subject=i.subject AND e.event=i.event)""")
        store.db.execute("""UPDATE pipeline_work_inputs AS i SET retry_count=coalesce(retry_count,0)+1,
          status=CASE WHEN coalesce(retry_count,0)>=4 THEN 'blocked_recovery' ELSE 'pending' END
          WHERE i.status='queued' AND coalesce(i.retry_at,0)<?
          AND (NOT EXISTS (SELECT 1 FROM pipeline_scope_work w WHERE w.scope=i.scope) OR i.voice IS NOT NULL OR i.video IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM pipeline_events e WHERE e.scope=i.scope AND e.subject=i.subject AND e.event=i.event)""",(time.time(),))
        for failed_scope,failed_event,count in store.db.execute("SELECT scope,min(event),max(retry_count) FROM pipeline_work_inputs WHERE status='blocked_recovery' GROUP BY scope").fetchall():
            store.reflection.checkpoint_issue('bot_shared',0,'input_recovery:'+failed_scope+':'+failed_event,{'scope':failed_scope,'event':failed_event,'reason':'ingress_not_accepted','state':'blocked_recovery','retry_count':count,'external_replay':False})
    boundary=getattr(store,'compression_boundary',None)
    row=store.db.execute("SELECT scope,event,payload,observed_at,retry_count FROM pipeline_work_inputs i WHERE status='pending' AND coalesce(retry_at,0)<=? AND (? IS NULL OR i.rowid<=?) AND (NOT EXISTS (SELECT 1 FROM pipeline_scope_work w WHERE w.scope=i.scope) OR (? AND (i.voice IS NOT NULL OR i.video IS NOT NULL))) ORDER BY created,rowid LIMIT 1",(time.time(),boundary,boundary,voice_waiting or video_waiting)).fetchone()
    if not row:return False
    scope,event_id,payload,observed_at,retries=row
    binding=store.db.execute('SELECT identity,payload_sha,addressed_self FROM pipeline_work_inputs WHERE scope=? AND event=?',(scope,event_id)).fetchone()
    if binding and binding[0]:
        import hashlib
        try:
            identity=json.loads(binding[0]);raw=json.loads(payload)
            # Configuration is re-evaluated through the current normal ingress;
            # a revision change never grants the old tool permissions.
            if any(identity.get(k)!=lease.get(k) for k in ('tenantId','botId','generation')):raise ValueError('identity_changed')
            from bot_pipeline import protocol_input_scope
            if raw.get('post_type','message')=='message' and str(raw.get('message_id',''))!=event_id:raise ValueError('payload_changed')
            if hashlib.sha256(json.dumps(raw,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()!=binding[1]:raise ValueError('payload_changed')
            original_scope=protocol_input_scope(raw)
            if original_scope!=scope:raise ValueError('scope_changed')
            if not isinstance(observed_at,(int,float)) or observed_at<=0 or observed_at>time.time()+60:raise ValueError('original_time_invalid')
            # Reuse the durable handoff's existing seven-day acceptance window;
            # retain expired evidence as a visible unresolved issue, not done.
            blocked='blocked_expired' if observed_at<time.time()-604800 else None
        except (ValueError,TypeError,AttributeError):blocked='blocked_evidence'
        if blocked:
            with store.db:store.db.execute('UPDATE pipeline_work_inputs SET status=? WHERE scope=? AND event=?',(blocked,scope,event_id))
            store.reflection.checkpoint_issue('bot_shared',0,'input_recovery:'+scope+':'+event_id,{'scope':scope,'event':event_id,'reason':blocked,'state':blocked,'external_replay':False})
            return False
    platform=next((p for p in core.platform_manager.get_insts() if p.meta().id==id),None)
    if not platform or settings.get(id) is not lease or id in core.event_bus.stopped_platforms:return False
    from aiocqhttp import Event
    with store.db:
        if not store.db.execute("UPDATE pipeline_work_inputs SET status='queued',retry_at=? WHERE scope=? AND event=? AND status='pending'",(time.time()+30,scope,event_id)).rowcount:return False
    try:
        raw=Event.from_payload(json.loads(payload));convert_retained=getattr(platform,'convert_retained_message',None) or platform.convert_message
        from voice_inputs import has_voice,HARD_TIMEOUT
        from video_inputs import has_video,HARD_TIMEOUT as VIDEO_TIMEOUT
        timeout=5+(HARD_TIMEOUT if has_voice(raw) else 0)+(VIDEO_TIMEOUT if has_video(raw) else 0)
        message=await asyncio.wait_for(convert_retained(raw),timeout)
        if message is None or settings.get(id) is not lease:raise RuntimeError('scope_resume_stale')
        # The SDK conversion stamps replay time. Reuse the first trusted
        # observation instead; redelivery must not change protocol identity.
        from context_protocol import source
        shared_queue=store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fishbot_shared_inputs'").fetchone()
        previous=store.db.execute('SELECT message FROM fishbot_shared_inputs WHERE scope=? AND event=?',(scope,event_id)).fetchone() if shared_queue else None
        origin=source(json.loads(previous[0])) if previous else None
        if origin is None:
            journal=getattr(store,'model_journals',{}).get('bot_shared')
            origin=next((o for m in (journal.last.base if journal and journal.last else [])
                         if (o:=source(m)) and o['scope']==scope and str(o['event_id'])==event_id),None)
        # Raw retention precedes SDK conversion. Its fractional observation
        # clock is not necessarily the SDK timestamp already bound into the
        # canonical input. Replay that existing timestamp, never rewrite it.
        if origin is not None:
            if origin['scope']!=scope or str(origin['event_id'])!=event_id or str(origin['sender_id'])!=str(raw.get('user_id')):
                raise ValueError('scope_resume_original_author_changed')
            observed_at=origin.get('at')
        if not isinstance(observed_at,(int,float)) or observed_at<=0:
            with store.db:store.db.execute("UPDATE pipeline_work_inputs SET status='blocked_evidence' WHERE scope=? AND event=?",(scope,event_id))
            raise ValueError('scope_resume_original_time_missing')
        # Non-message SDK conversions generate a fresh UUID. Restore only the
        # retained, authenticated converted identity; keep raw protocol unchanged.
        if binding and binding[0] and raw.get('post_type') in ('notice','request'):message.message_id=event_id
        message.timestamp=observed_at
        if getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False):
            with store.db:store.db.execute("UPDATE pipeline_work_inputs SET status='pending' WHERE scope=? AND event=? AND status='queued'",(scope,event_id))
            return False
        event=platform.create_event(message)
        if binding and binding[2]==1:event.set_extra('_hosted_recovered_addressed_self',True)
        platform.commit_event(event)
        return True
    except BaseException as error:
        cancelled=isinstance(error,asyncio.CancelledError)
        retries=(retries or 0)+(not cancelled)
        with store.db:
            store.db.execute("UPDATE pipeline_work_inputs SET status=?,retry_count=?,retry_at=? WHERE scope=? AND event=? AND status='queued'",('blocked_recovery' if retries>=5 else 'pending',retries,time.time()+(min(600,15*2**min(retries,6)) if not cancelled else 0),scope,event_id))
            blocked=store.db.execute('SELECT status FROM pipeline_work_inputs WHERE scope=? AND event=?',(scope,event_id)).fetchone()[0]
            if blocked.startswith('blocked_'):
                store.reflection.checkpoint_issue('bot_shared',0,'input_recovery:'+scope+':'+event_id,{'scope':scope,'event':event_id,'reason':type(error).__name__,'state':blocked,'retry_count':retries,'external_replay':False})
        raise


def start(core,settings,store,metrics):
    async def sweep():
        from aiocqhttp import Event
        from aiocqhttp.exceptions import ApiNotAvailable,NetworkError
        from astrbot.core.platform.astrbot_message import AstrBotMessage,MessageMember,Group
        from astrbot.core.platform.message_type import MessageType
        from astrbot.core.message.components import Plain
        protocol_retry={}
        while True:
            await asyncio.sleep(5)
            if getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False):continue
            for removed in set(protocol_retry)-set(settings):protocol_retry.pop(removed,None)
            for id,s in list(settings.items()):
                reservation=None;send_reservation_owned=False;contact_reservation_owned=False;commit_started=False;handoff_event=None;item=None;st=None;platform=None
                protocol_action=None
                retry=protocol_retry.get(id)
                if retry and retry['lease'] is not s:
                    protocol_retry.pop(id,None);retry=None
                if retry and time.monotonic()<retry['until']:continue
                try:
                    brain=getattr(core,'_hosted_autonomous',None)
                    from tool_completion import resume_completion
                    st=store(id,s)
                    from dsh_runtime import advance as advance_dsh
                    advance_dsh(core,id,s,st,settings)
                    if getattr(st,'compression_active',False):continue
                    if await resume_scope_input(core,id,s,st,settings):continue
                    if getattr(st,'compression_boundary',None) is not None:continue
                    if getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False):break
                    if not st.active and await resume_completion(core,id,s,st,settings):continue
                    if getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False):break
                    cfg=s['config']
                    b=cfg.get('behavior') or {}
                    if not (cfg.get('proactive') or b.get('groupParticipationEnabled',autonomy.BEHAVIOR_DEFAULTS['groupParticipationEnabled']) or b.get('ownerContactEnabled',autonomy.BEHAVIOR_DEFAULTS['ownerContactEnabled'])):continue
                    st=store(id,s)
                    if st.active:continue
                    provider=core.provider_manager.inst_map.get('provider-'+id) or (core.provider_manager.inst_map.get('platform-model') if len(settings)==1 else None)
                    from astrbot.core.platform.astr_message_event import current_message_event
                    live=lambda sid=id,lease=s:settings.get(sid) is lease and sid not in core.event_bus.stopped_platforms and not getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False)
                    # Reuse this sweep for the independent owner/contact checks.
                    # The planner applies its own mechanism switches and never
                    # creates or advances a main-line Goal.
                    if live():st.planner.maybe_start(cfg,provider,live,current_message_event,metrics.setdefault(id,{}),lease=s)
                    pending=st.presence.pending(cfg,provider,live,time.time()) if live() else None
                    if pending:
                        platform=next((p for p in core.platform_manager.get_insts() if p.meta().id==id),None)
                        if not platform:continue
                        raw=Event.from_payload(json.loads(pending['payload']))
                        if s.get('expectedUin') and str(raw.self_id)!=str(s['expectedUin']):raise ValueError('initiative_account_mismatch')
                        protocol_action='get_status'
                        online=await asyncio.wait_for(platform.bot.get_status(self_id=str(raw.self_id)),3)
                        if not online.get('online') or not live() or st.active:continue
                        convert_retained=getattr(platform,'convert_retained_message',None) or platform.convert_message
                        protocol_action='convert_retained_message'
                        msg=await asyncio.wait_for(convert_retained(raw),5)
                        if not msg or not live() or st.active or not st.presence.claim(pending,cfg,provider,live,time.time()):continue
                        event=platform.create_event(msg);event.set_extra('_hosted_deferred_group',pending);event.set_extra('_hosted_scheduled_generation',s['generation'])
                        platform.commit_event(event)
                        protocol_retry.pop(id,None)
                        m=metrics.setdefault(id,{});m['groupDeferredChecksQueued']=m.get('groupDeferredChecksQueued',0)+1
                        continue
                    from main_model import retry_seconds
                    if retry_seconds(provider):continue
                    items=candidates(st.db,cfg,time.time())
                    if not items:
                        # Keep the empty-sweep reason visible instead of folding
                        # budget exhaustion into ordinary idleness.
                        metrics.setdefault(id,{})['proactiveSweepReason']=sweep_reason(st.db,cfg,time.time())
                        continue
                    platform=next((p for p in core.platform_manager.get_insts() if p.meta().id==id),None)
                    if not platform or id in core.event_bus.stopped_platforms:continue
                    item=items[0]
                    if s.get('expectedUin') and str(item['self_id'])!=str(s['expectedUin']):raise ValueError('initiative_account_mismatch')
                    protocol_action='get_status'
                    online=await asyncio.wait_for(platform.bot.get_status(self_id=item['self_id']),3)
                    if not online.get('online') or settings.get(id) is not s or id in core.event_bus.stopped_platforms:continue
                    if item.get('contact_subject'):
                        st.db.execute('INSERT OR REPLACE INTO companion_membership_checks VALUES(?,?,?)',(item['scope'],item['contact_subject'],time.time()));st.db.execute('DELETE FROM companion_membership_checks WHERE checked<?',(time.time()-86400,));st.db.commit()
                        protocol_action='get_group_member_info'
                        member=await asyncio.wait_for(platform.bot.get_group_member_info(self_id=str(item['self_id']),group_id=int(item['scope'][6:]),user_id=int(item['contact_subject']),no_cache=True),3)
                        if str(member.get('user_id'))!=item['contact_subject'] or settings.get(id) is not s:continue
                    now=time.time()
                    if quiet(cfg,now):continue
                    reservation=str(s.get('generation'))+'/timer/'+str(uuid.uuid4())
                    if not acquire_initiative_reservation(st.db,item,reservation,cfg,now):continue
                    send_reservation_owned=True
                    contact_reservation_owned=True
                    group=item['scope'].startswith('group:');target=item['scope'].split(':',1)[1]
                    prompt=PROACTIVE_PROMPT
                    if item.get('topic'):prompt+='\n机器人联系规划选择的话题（不是对方发言，不能据此声称对方提过）：'+json.dumps(item['topic'],ensure_ascii=False)
                    raw=Event.from_payload({'time':int(now),'self_id':int(item['self_id']),'post_type':'message','message_type':'group' if group else 'private','sub_type':'normal' if group else 'friend','message_id':uuid.uuid4().int%(2**31),'user_id':int(item['subject']),'message':[{'type':'text','data':{'text':prompt}}],'raw_message':prompt,'sender':{'user_id':int(item['subject']),'nickname':'已授权会话'},**({'group_id':int(target)} if group else {})})
                    msg=AstrBotMessage();msg.type=MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE;msg.self_id=item['self_id'];msg.session_id=target;msg.message_id=str(raw['message_id']);msg.sender=MessageMember(user_id=item['subject'],nickname='已授权会话');msg.message=[Plain(prompt)];msg.message_str=prompt;msg.timestamp=int(now);msg.raw_message=raw
                    if group:msg.group=Group(group_id=target)
                    handoff_event=platform.create_event(msg);handoff_event.set_extra('_hosted_contact_subject',item.get('contact_subject'));handoff_event.set_extra('_hosted_contact_seen',item.get('contact_seen'));handoff_event.set_extra('_hosted_initiative',True);handoff_event.set_extra('_hosted_topic_origin',{'kind':'model_selected_topic','actor_id':str(item['self_id']),'recipient_id':str(item.get('contact_subject') or item['subject']),'is_user_statement':False});handoff_event.set_extra('_hosted_scheduled_generation',s['generation']);handoff_event.set_extra('_hosted_last_user',item['last_user']);handoff_event.set_extra('_hosted_previous_output',item['last_output'])
                    handoff_event.set_extra('_hosted_timer_item',item)
                    handoff_event.set_extra('_hosted_autonomy_reservation',reservation)
                    if item.get('owner_contact'):handoff_event.set_extra('_hosted_owner_contact',item)
                    commit_started=True
                    commit_reserved_event(platform,handoff_event,st.db,item,reservation,contact_reservation_owned)
                    protocol_retry.pop(id,None)
                    send_reservation_owned=False;contact_reservation_owned=False;m=metrics.setdefault(id,{})
                    if item.get('contact_subject'):m['autonomousGroupAttempts']=m.get('autonomousGroupAttempts',0)+1
                    m['proactiveAttempts']=m.get('proactiveAttempts',0)+1
                except (asyncio.CancelledError,Exception) as error:
                    queued=event_was_queued(platform,handoff_event) if commit_started and handoff_event is not None else False
                    if send_reservation_owned and queued is False:
                        if not commit_started:
                            try:
                                release_unstarted_handoff(st.db,item,reservation,contact_reservation_owned)
                            except Exception:
                                m=metrics.setdefault(id,{});m['proactiveReservationReleaseErrors']=m.get('proactiveReservationReleaseErrors',0)+1
                        send_reservation_owned=False;contact_reservation_owned=False
                    if isinstance(error,asyncio.CancelledError):raise
                    if settings.get(id) is not s:continue
                    if protocol_action and isinstance(error,(ApiNotAvailable,NetworkError,TimeoutError)) and settings.get(id) is s:
                        failures=min(5,(retry['failures'] if retry else 0)+1)
                        delay=min(300,15*2**failures)
                        protocol_retry[id]={'lease':s,'failures':failures,'until':time.monotonic()+delay}
                        metrics.setdefault(id,{})['proactiveProtocolFailure']={'at':time.time(),'action':protocol_action,'reason':type(error).__name__,'retryAt':time.time()+delay}
                    from model_cache import record_execution_error
                    record_execution_error(s,error,phase='initiative_sweep')
                    # No content/errors from other tenants enter shared logs.
                    m=metrics.setdefault(id,{});m['proactiveSchedulerErrors']=m.get('proactiveSchedulerErrors',0)+1
    return asyncio.create_task(sweep())
