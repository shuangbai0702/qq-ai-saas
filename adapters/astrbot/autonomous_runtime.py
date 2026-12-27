"""Event-driven autonomous work inside the existing hosted runtime.

Node owns scheduled wake identity and budget leases. Each legal wake resumes
the member's original main Journal and Work; the model alone chooses action,
rest and Goal changes. Tool completions return to that same pipeline. There is
no independent thinking context or automatic Goal execution/settlement.
Owner contact and group participation retain their separate business semantics.
"""
import asyncio,hashlib,json,re,sqlite3,time
from types import SimpleNamespace
import autonomy,initiative,companion_state,bot_pipeline
from native_internal import RunControl,run,WorkStopped

ZERO_USAGE={'tokens':0,'modelCalls':0,'toolCalls':0}
class PreflightRejected(ValueError):pass


def observation_metadata(value):
    """Scheduler progress only. Dialogue/tools already belong to the Journal.

    Keep the timestamp fence through compaction and restart, without a raw
    feedback copy that can restore a retired conversation.
    """
    result={key:value[key] for key in ('at','eventId','scope','senderId','owner','directed','phase') if key in value}
    if isinstance(value.get('result'),dict):
        result['result']={key:value['result'][key] for key in ('status','confirmedMessages','protocolAttempts','protocolConfirmed') if key in value['result']}
    return result


def evidence_limits(evidence):
    # The backend labels what the actual tool can establish. A model's
    # successful task summary cannot upgrade a source into verified knowledge.
    levels={
        'bilibili_public_search':'仅检索元数据；未读取原文或媒体，不能据此验证内容细节。',
        'existing_companion_state':'只证明读取了当前人物状态，不是外部事实核验。',
        'existing_memory':'既有记忆中的主张，未经本轮独立核验。',
        'qq_group_context':'已核对机器人和主人群身份，读取协议成员及本机器人近期收到的消息，不代表完整群历史或实时画面。',
        'self_interest_choice':'只证明根据本轮真实读取形成了自主关注选择，不代表已掌握主题知识或获得新权限。',
    }
    return list(dict.fromkeys(levels.get(item.get('source'),'证据源能力范围未经声明，不应推断已验证其内容。') for item in evidence))[:6]


class AutonomousRuntime:
    def __init__(self,core,settings,store,provider,metrics,care,prepare_context):
        self.core=core;self.settings=settings;self.store=store;self.provider=provider
        self.metrics=metrics;self.care=care;self.prepare_context=prepare_context
        self.policies={};self.running={};self.events={};self.feedbacks={};self.pending_ambient={};self.interrupted={};self.tasks={};self.closed=False

    def install(self,id,value):
        s=self.settings.get(id)
        if not s or not s.get('tenantId'):raise ValueError('member_identity_unavailable')
        for key in ('tenantId','botId','generation','revision'):
            if value.get(key)!=s.get(key):raise ValueError('member_identity_mismatch')
        if type(value.get('epoch')) is not int or value['epoch']<1:raise ValueError('invalid_epoch')
        wall=time.time()*1000
        if type(value.get('until')) not in (int,float) or not wall<value['until']<=wall+16000:raise ValueError('invalid_permit')
        cfg=value.get('config',{})
        if cfg.get('mode') not in ('passive','active') or cfg.get('rollout') not in ('shadow','live'):raise ValueError('invalid_autonomy_policy')
        old=self.policies.get(id)
        if old and value['epoch']<old['epoch']:raise ValueError('stale_autonomy_epoch')
        if old and value['epoch']==old['epoch'] and old['config']!=cfg:raise ValueError('policy_changed_without_epoch')
        if old and value['epoch']==old['epoch'] and value.get('issuedAt',0)<old.get('issuedAt',0):raise ValueError('stale_autonomy_permit')
        observed=value.get('observedThrough',0)
        if type(observed) not in (int,float) or not 0<=observed<=wall+60000:raise ValueError('invalid_observation_ack')
        if old and value['epoch']==old['epoch']:observed=max(observed,old.get('observedThrough',0))
        self.policies[id]={**{key:item for key,item in value.items() if key!='latestFeedback'},'observedThrough':observed,'lease':s,'_permit_deadline':time.monotonic()+(value['until']-wall)/1000}
        feedback=value.get('latestFeedback')
        if isinstance(feedback,dict) and feedback.get('phase')=='foreground_result' and isinstance(feedback.get('result'),dict) and type(feedback.get('at')) in (int,float) and 0<feedback['at']<=wall+60000 and feedback['at']>self.feedbacks.get(id,{}).get('at',0):
            self.feedbacks[id]=observation_metadata(feedback)
        if old and (value['epoch']!=old['epoch'] or value.get('cycleId')!=old.get('cycleId')):self.cancel(id)
        observation=self.events.get(id)
        if observation and observation.get('phase')=='foreground_result' and observation['at']<=observed:
            pending=self.pending_ambient.pop(id,None)
            if pending and pending['at']>observed:self.events[id]=pending
        st=self.store(id,s)
        compressing=bool(getattr(st,'compression_active',False) or getattr(st,'compression_boundary',None) is not None)
        pending=bool(st.db.execute("SELECT 1 FROM pipeline_handoffs WHERE epoch=? AND state='pending' LIMIT 1",(value['epoch'],)).fetchone()) if cfg['mode']=='active' and not compressing else False
        from main_model import retry_seconds
        return {'epoch':value['epoch'],'mode':cfg['mode'],'rollout':cfg['rollout'],'pendingHandoffs':pending,
                'modelRetrySeconds':retry_seconds(self.provider(id))}

    def permit_current(self,p):
        return p['until']>time.time()*1000 and time.monotonic()<p['_permit_deadline']

    def validation_error(self,id,identity,effect=False):
        p=self.policies.get(id);s=self.settings.get(id)
        if self.closed:return 'runtime_closed'
        if not p or not s:return 'member_missing'
        if p['lease'] is not s:return 'member_replaced'
        if id in self.core.event_bus.stopped_platforms:return 'platform_stopped'
        if p['config']['mode']!='active':return 'mode_changed'
        if (identity.get('_model_origin') or identity.get('_autonomous_moment')) and not identity.get('_continuation') and not s['config'].get('proactive'):return 'autonomy_disabled'
        if identity.get('delegation'):
            # Acceptance transferred execution to this exact tool lease. A
            # later foreground turn/cycle finishing does not revoke it; epoch,
            # configuration, explicit cancel and live-effect rights still do.
            import pipeline_tools
            value=pipeline_tools.row(self.store(id,s).db,identity['delegation'].get('id'))
            if not value or not pipeline_tools.same_lease(value,identity['delegation'].get('owner')):return 'delegation_stale'
            r=value['request'];original=r.get('internal') or {}
            if r.get('operation')!='dsh_delegate' or r.get('authority')!='autonomous' or r.get('mode_epoch')!=p['epoch'] or any(r.get(k)!=s[v] for k,v in (('generation','generation'),('config_revision','revision'),('bot_id','botId'),('tenant_id','tenantId'))) or any(identity.get(k)!=v for k,v in original.items()):return 'delegation_identity'
            if effect and p['config']['rollout']!='live':return 'shadow_effect'
            return ''
        if not self.permit_current(p):return 'permit_expired'
        if self.interrupted.get(id)==identity.get('cycleId'):return 'cycle_interrupted'
        for key in ('tenantId','botId','epoch','generation','revision','cycleId'):
            if identity.get(key)!=p.get(key):return 'identity_'+key
        if identity.get('principal')!='autonomous-service':return 'principal_invalid'
        if identity.get('expiresAt',0)<=time.time()*1000:return 'work_expired'
        if identity.get('feedbackVersion',0)!=self.feedbacks.get(id,{}).get('at',0):return 'feedback_changed'
        if effect and p['config']['rollout']!='live':return 'shadow_effect'
        if effect and p.get('actionId')!=identity.get('id'):return 'action_changed'
        return ''

    def valid(self,id,identity,effect=False):
        return not self.validation_error(id,identity,effect)

    def cancel(self,id,invalidate=False):
        control=self.running.get(id)
        if control:control.cancel.set()
        p=self.policies.get(id)
        if invalidate and p and p.get('cycleId'):self.interrupted[id]=p['cycleId']

    def effect_current(self,event):
        id=event.get_platform_id();identity=event.get_extra('_hosted_internal_work')
        if not self.valid(id,identity,effect=True):return False
        action=event.get_extra('_hosted_autonomous_action') or {}
        if not self.store(id,self.settings[id]).pipeline.handoff_current(action.get('goalId')):return False
        if (action.get('requestSource') or {}).get('origin')=='model' and not ((action.get('requestSource') or {}).get('parentActionId') and action.get('kind')=='message'):return False
        binding=(action.get('requestSource') or {}).get('agreement')
        if binding:
            import agreement_state
            if not agreement_state.task_current(self.store(id,self.settings[id]).db,binding):return False
        if action.get('kind')!='message':return True
        s=self.settings[id];st=self.store(id,s);scope=action.get('target','');now=time.time()
        if event.get_extra('_hosted_requested_reply'):
            request=st.pipeline.request_reply(identity,action.get('goalId'),action.get('requestSource'),identity['id'],current_lease=self.settings[id])
            return bool(request and request['scope']==scope)
        row=st.db.execute('SELECT last_user,opted_out FROM contacts WHERE scope=?',(scope,)).fetchone()
        return bool(row and not row[1] and row[0]==event.get_extra('_hosted_internal_last_user') and s['config'].get('proactive') and not initiative.quiet(s['config'],now) and not initiative.paused(st.db,scope,now))

    def release(self,id):
        self.policies.pop(id,None);self.cancel(id);self.events.pop(id,None);self.feedbacks.pop(id,None);self.pending_ambient.pop(id,None);self.interrupted.pop(id,None)

    async def drain(self,id):
        self.release(id);task=self.tasks.get(id)
        if task and task is not asyncio.current_task():
            try:await asyncio.wait_for(asyncio.shield(task),20)
            except (asyncio.TimeoutError,asyncio.CancelledError):
                task.cancel();await asyncio.gather(task,return_exceptions=True)

    def observe(self,id,event,directed):
        p=self.policies.get(id)
        if not p or p['config']['mode']!='active':return
        scope='group:'+str(event.get_group_id()) if event.get_group_id() else 'private:'+str(event.get_sender_id())
        if not directed and not autonomy.group_allowed(self.settings[id]['config'],scope):return
        # Ambient traffic follows the outer wake policy. The passive group's
        # inspection interval cannot delay or cancel autonomous work.
        sender=str(event.get_sender_id());owner=str((self.settings[id]['config'].get('behavior') or {}).get('ownerUin') or '')
        observation={'at':max(time.time()*1000,self.events.get(id,{}).get('at',0)+1),'scope':scope,'directed':bool(directed),'senderId':sender,'owner':bool(owner and sender==owner),'eventId':str(getattr(getattr(event,'message_obj',None),'message_id',''))}
        previous=self.events.get(id)
        # Hold directed input through its actual foreground result and durable
        # PG acknowledgement; ambient traffic owns just one coalesced slot.
        if not directed and previous and previous['directed'] and (previous.get('phase')!='foreground_result' or previous['at']>p.get('observedThrough',0)):
            self.pending_ambient[id]=observation
            return
        self.events[id]=observation
        if directed:
            self.pending_ambient.pop(id,None)
            if p.get('cycleId'):self.interrupted[id]=p['cycleId']
            self.cancel(id)

    def completed(self,id,event,work):
        """Contribute actual foreground feedback through the existing observer."""
        observation=self.events.get(id);p=self.policies.get(id)
        if not observation or not p or p['config']['mode']!='active' or not work.observes_input or not work.ledger_owner:return
        if observation['eventId']!=work.event_id or observation['scope']!=work.scope or observation['senderId']!=work.subject:return
        # Returning from an ingress coroutine does not finish its Work when a
        # batch owner will execute it later. Keep directed input pending until
        # that owner commits the actual model/tool/delivery result.
        if work.status in ('waiting','combined'):return
        handoff=event.get_extra('_hosted_task_handoff')
        # Observing an ambient message is not an inner execution result. Only
        # actual model/tool work, a dispatch attempt or a registered handoff
        # may advance its feedback fence. Directed input retains its priority.
        executed=work.attempted>0 or any(step.get('stage')=='model_tools' for step in getattr(work,'trace',())) or bool(event.get_extra('_hosted_tool_results') or handoff)
        if not observation['directed'] and not executed:return
        observation.update(at=max(time.time()*1000,observation['at']+1),phase='foreground_result',result={'status':work.status,'confirmedMessages':work.confirmed_messages,'protocolAttempts':work.attempted,'protocolConfirmed':work.confirmed})
        observation['at']=max(observation['at'],self.feedbacks.get(id,{}).get('at',0)+1)
        self.feedbacks[id]=json.loads(json.dumps(observation))

    def foreground_prompt(self,id,event):
        p=self.policies.get(id)
        if not p or p['config']['mode']!='active':return ''
        return '\n[后台任务登记]\n主动模式可以把真实请求登记为平台后台任务，到期后由内层按登记内容执行。以下规则适用于本轮决定参与交流之后，不替代群聊的接话判断。先理解真实用户意图：普通闲聊、已有结果解释和连续对话自然回应；本轮即时任务由内层直接使用当前已授权工具完成，工具失败时根据真实结果调整做法。需要跨轮持续推进或延后提醒且你决定接受时，直接调用propose_background_task把完整要求和delay_seconds登记到平台任务账本，不能只记住或提出约定后就停止；若已登记用户的proposed约定，用其真实id/revision并设置accept_agreement=true，在同一事务接受并交接。指定钟点优先用run_at传带时区的ISO时间，程序换算延迟；相对等待使用delay_seconds。以本轮真实时间判断日期，不明确就询问；不要将已完成的即时任务再次登记执行。由模型判断意图，不依赖关键词。延续当前话题的普通聊天不重复建任务；需要变更或停止已登记任务时用cancel_background_task查看并取消原任务，不自造任务ID。只有真实工具回执才能证明登记；pending表示等待后台登记确认，不是保证准点执行。未成功登记时，明确说明尚未安排，不用聊天文字承诺稍后会自动回来。登记、接受请求和完成执行分别表述；没有对应工具结果及目的会话的发送回执，不能声称已在其他会话联系、发言或完成任务。当前私聊回复送达只证明本次回复送达。\n'

    def foreground_tools(self,id,event,current):
        p=self.policies.get(id)
        if not p or p['config']['mode']!='active':return []
        from astrbot.core.agent.tool import FunctionTool
        runtime=self;s=self.settings[id];st=self.store(id,s)
        event.set_extra('_hosted_handoff_available',True)
        def unavailable():
            # Only the real foreground owner can cancel its conversation.
            # A task service permit expiring/changing rejects this tool, not
            # the surrounding chat or its already completed model response.
            if not current():raise asyncio.CancelledError('stale foreground Work')
            live=runtime.policies.get(id)
            reason=('runtime_closed' if runtime.closed else 'policy_unavailable' if not live else
                    'member_replaced' if live['lease'] is not s else
                    'policy_epoch_changed' if live['epoch']!=p['epoch'] else
                    'mode_changed' if live['config']['mode']!='active' else
                    'permit_expired' if not runtime.permit_current(live) else '')
            if not reason:return None
            from model_cache import record_diagnostic
            work=event.get_extra('_hosted_pipeline')
            record_diagnostic(s,{'kind':'task_tool_rejected','workId':getattr(work,'event_id',None),'reason':reason})
            return json.dumps({'status':'rejected','queued':False,'reason':reason,
                'meaning':'本次任务服务不可用，未新建或取消任务；继续回应真实用户，不声称已安排。'},ensure_ascii=False)
        class Propose(FunctionTool):
            async def call(self,context,objective,delay_seconds=0,kind='message',agreement_id='',agreement_revision=None,accept_agreement=False,run_at=''):
                if context.context.event is not event:return json.dumps({'queued':False,'reason':'tool_event_mismatch'})
                if event.get_extra('_hosted_tool_completion'):return json.dumps({'queued':False,'reason':'real_message_work_required'})
                failure=unavailable()
                if failure:return failure
                live=runtime.policies[id]
                work=event.get_extra('_hosted_pipeline')
                if kind=='research' and getattr(work,'source',None) in ('scheduled_contact','owner_contact') and not s['config'].get('proactive'):return json.dumps({'queued':False,'reason':'autonomy_disabled'})
                if not isinstance(objective,str) or not 1<=len(objective.strip())<=1000 or type(delay_seconds) is not int or not 0<=delay_seconds<=604800:return json.dumps({'queued':False,'reason':'invalid_task_proposal'})
                identity={k:live[k] for k in ('tenantId','botId','generation','revision','epoch')}
                if kind not in ('message','research'):return json.dumps({'queued':False,'reason':'invalid_task_kind'})
                if type(accept_agreement) is not bool:return json.dumps({'queued':False,'reason':'invalid_agreement_acceptance'})
                request={'objective':objective.strip(),'delaySeconds':delay_seconds,'kind':kind}
                if run_at:
                    # The model interprets the requested time; code validates an
                    # explicit timezone and computes the delay, never keywords.
                    from datetime import datetime
                    try:
                        moment=datetime.fromisoformat(run_at.replace('Z','+00:00'))
                        if moment.tzinfo is None:raise ValueError('timezone_required')
                        when=int(moment.timestamp()*1000)
                        if delay_seconds or not int(time.time()*1000)<=when<=int(time.time()*1000)+604800000:raise ValueError('time_range')
                    except (ValueError,TypeError,AttributeError,OverflowError):return json.dumps({'queued':False,'reason':'invalid_run_at'})
                    request['runAt']=when
                if accept_agreement:request['acceptAgreement']=True
                if agreement_id:
                    if not isinstance(agreement_id,str) or type(agreement_revision) is not int:return json.dumps({'queued':False,'reason':'agreement_revision_required'})
                    request['agreement']={'id':agreement_id,'revision':agreement_revision}
                try:result=st.pipeline.propose_handoff(work,identity,request)
                except ValueError as error:return json.dumps({'queued':False,'reason':str(error)})
                if accept_agreement:
                    import agreement_state
                    event.set_extra('_hosted_agreement_fence',(work.scope,agreement_state.agreements_stamp(st.db,work.scope)))
                event.set_extra('_hosted_task_handoff',result)
                return json.dumps({**result,'queued':result['state'] in ('pending','accepted'),'meaning':'真实请求已保存到平台任务交接账本，等待平台接受并安排到期执行；pending不等于已经完成平台登记或安排执行。任务、后续联系仍须通过权限和预算校验，不能承诺已执行或必定准点。'},ensure_ascii=False)
        result=[Propose(name='propose_background_task',description='登记跨轮或延后执行的任务。即时任务直接完成，不重复登记已完成动作。message用于原会话到期回复或提醒；research用于内部工具任务，可查询、研究或执行当前获授权能力；最终内部文字不会自动发QQ，工具仍可能产生真实外部写入。可在现有主动时刻根据真实兴趣登记，不冒充用户委托。delay_seconds是最早执行延迟。关联约定填写agreement_id及agreement_revision；若是当前真实用户提出、你决定接受的proposed事项，显式设置accept_agreement=true，以同一事务确认并登记任务；取消或修改约定会阻止旧版本任务。pending仅表示待平台确认，不是已经安排或履行。每条入站最多一项，同项可查询重试。',parameters={'type':'object','properties':{'objective':{'type':'string','minLength':1,'maxLength':1000},'delay_seconds':{'type':'integer','minimum':0,'maximum':604800},'run_at':{'type':'string','description':'明确钟点使用带时区的ISO时间，例如2026-11-08T15:15:00+08:00；与非零delay_seconds互斥，最多未来7天。'},'kind':{'type':'string','enum':['message','research']},'agreement_id':{'type':'string','maxLength':24},'agreement_revision':{'type':'integer','minimum':1},'accept_agreement':{'type':'boolean'}},'required':['objective'],'additionalProperties':False})]
        class Manage(FunctionTool):
            async def call(self,context,request_id=''):
                if event.get_extra('_hosted_tool_completion'):return json.dumps({'status':'rejected','code':'real_message_work_required'})
                if context.context.event is not event:return json.dumps({'status':'rejected','reason':'tool_event_mismatch'})
                failure=unavailable()
                if failure:return failure
                work=event.get_extra('_hosted_pipeline')
                if not request_id:return json.dumps({'tasks':st.pipeline.handoff_catalog(work)},ensure_ascii=False)
                try:value=st.pipeline.cancel_handoff(work,request_id)
                except ValueError:return json.dumps({'status':'rejected','code':'task_not_owned_or_not_available'})
                return json.dumps(value,ensure_ascii=False)
        result.append(Manage(name='cancel_background_task',description='查看或取消当前真实用户在当前会话登记的后台任务。省略request_id只列出本人任务；理解用户意图后，用列表真实ID取消。取消仅阻止后续执行，不能撤销已发生或结果未知的操作，不声称外部操作已撤销。修改任务先取消旧项，再按本轮真实要求登记新项。',parameters={'type':'object','properties':{'request_id':{'type':'string','maxLength':36}},'additionalProperties':False}))
        # Durable delegation supplements the same inner Agent; it does not
        # replace immediate execution or grant any tool permissions.
        import autonomous_goals
        result+=autonomous_goals.tools(s,event,st.db,current)
        return result

    def candidates(self,id,include_waiting=False):
        s=self.settings[id];p=self.policies[id];st=self.store(id,s);cfg=s['config'];b=cfg.get('behavior') or {};now=time.time()
        if not b.get('enabled',True) or not cfg.get('proactive') or initiative.quiet(cfg,now) or not autonomy.has_capacity(st.db,cfg,now):return []
        day=initiative.datetime.fromtimestamp(now,initiative.ZONE).date().isoformat()
        if st.db.execute('SELECT coalesce(sum(count),0) FROM deliveries WHERE day=?',(day,)).fetchone()[0]>=b.get('dailyProactiveLimit',10):return []
        owner=str(b.get('ownerUin') or '');result=[]
        rows=st.db.execute('SELECT scope,subject,self_id,last_user,last_bot,last_attempt,unanswered,opted_out,last_text,last_output FROM contacts ORDER BY last_user DESC LIMIT 50').fetchall()
        for scope,subject,self_id,user,bot,attempt,unanswered,opted,text,output in rows:
            if opted or unanswered>=b.get('maxUnanswered',4) or initiative.paused(st.db,scope,now):continue
            not_before=0
            if scope.startswith('private:'):
                if scope[8:]!=subject or not re.fullmatch(r'\d{5,20}',subject) or subject==self_id:continue
                if subject==owner:
                    if not b.get('ownerContactEnabled',autonomy.BEHAVIOR_DEFAULTS['ownerContactEnabled']):continue
                    row=st.db.execute('SELECT interaction FROM autonomy_owner WHERE owner=?',(owner,)).fetchone()
                    interaction=max(user,bot,row[0] if row else 0)
                    not_before=max(max(interaction,attempt)+b.get('ownerContactIntervalMinutes',30)*60,interaction+b.get('ownerContactIdleMinutes',10)*60)
                elif scope not in b.get('proactiveTargets',[]):continue
                else:not_before=max(user,bot,attempt)+b.get('proactiveIntervalSeconds',3600)
            else:
                if not autonomy.group_allowed(cfg,scope) or autonomy.group_muted(st.db,scope,now):continue
                # Passive participation's inspection clock is not an outer
                # message permission. The outer model chooses when to act.
            if not_before>now and not include_waiting:continue
            candidate={'scope':scope,'subject':subject,'selfId':self_id,'owner':bool(owner and scope=='private:'+owner),'lastUserAt':user,'lastReplyAt':bot,'lastAttemptAt':attempt,'unanswered':unanswered,'lastText':text,'lastOutput':output,'mayInitiate':True}
            if include_waiting:candidate.update(eligibleNow=not_before<=now,notBefore=int(not_before*1000))
            result.append(candidate)
        return result[:20]

    def snapshot(self,id):
        """Scheduler metadata only; main cognition stays in the main Journal."""
        s=self.settings[id];st=self.store(id,s)
        if getattr(st,'compression_active',False) or getattr(st,'compression_boundary',None) is not None:
            # Control IPC must answer within its normal short deadline. It
            # neither reads a product being retired nor starts model work.
            return {'foregroundBusy':True,'compressionBusy':True,'feedbackVersion':self.feedbacks.get(id,{}).get('at',0)}
        import agreement_state
        from main_model import retry_seconds
        return {'modelRetrySeconds':retry_seconds(self.provider(id)),
                'pendingHandoffs':st.pipeline.pending_handoffs(self.policies[id]['epoch']),
                'agreementStates':agreement_state.task_states(st.db),'canceledHandoffs':st.pipeline.canceled_handoffs(),
                'foregroundFeedback':self.feedbacks.get(id),'event':self.events.get(id),
                'feedbackVersion':self.feedbacks.get(id,{}).get('at',0),
                'foregroundBusy':st.active>(1 if id in self.running else 0) or bool(getattr(st,'waiting',0)),
                'proactiveEnabled':s['config'].get('proactive',False),
                'nextEventCheckSeconds':self.policies[id]['config'].get('minSleepSeconds',600)}

    def can_reflect(self,id):
        p=self.policies.get(id);s=self.settings.get(id)
        return bool(s and p and p['config'].get('rollout')=='live' and companion_state.enabled(s['config']) and (s['config'].get('behavior') or {}).get('memory',True))

    def control(self,id,identity):
        if id in self.running:raise PreflightRejected('background_work_busy')
        if not self.valid(id,identity):raise PreflightRejected('stale_internal_work')
        b=identity['budget']
        if any(type(b.get(k)) not in (int,float) or b[k]<=0 for k in ('modelCalls','tokens','seconds')) or type(b.get('toolCalls')) is not int or b['toolCalls']<0:raise ValueError('invalid_work_budget')
        if b['modelCalls']>64 or b['toolCalls']>128 or b['tokens']>2000000 or b['seconds']>180:raise ValueError('work_budget_exceeded')
        return RunControl(int(b['modelCalls']),int(b['toolCalls']),int(b['tokens']),b['seconds'],lambda:self.valid(id,identity))

    async def invoke(self,id,identity,prompt,system,tools=(),context=None,contexts=None,cache_phase=None,cache_namespace=None):
        # Service activations use the same admission boundary as real chats.
        await self.store(id,self.settings[id]).wait_compression()
        control=self.control(id,identity);s=self.settings[id];st=self.store(id,s)
        control.trace={'botId':s.get('botId',id),'cycleId':identity.get('cycleId'),'workId':identity.get('id'),'phase':cache_phase or 'inner_execution','systemSha':hashlib.sha256(system.encode()).hexdigest()[:16]}
        control.diagnostic_lease={key:s.get(key) for key in ('root','tenantId','botId','generation','revision')}
        if st.active or getattr(st,'waiting',0) or self.provider(id) is None:return {'status':'blocked','reason':'foreground_work_busy' if st.active or getattr(st,'waiting',0) else 'model_unavailable','text':'','usage':{'tokens':0,'modelCalls':0,'toolCalls':0,'estimated':False},'seconds':0,'evidence':[]}
        self.running[id]=control;st.active+=1;self.care.stamp(s['root'])
        from astrbot.core.platform.astr_message_event import current_message_event
        event=getattr(context,'event',None);token=current_message_event.set(event)
        epoch=event.get_extra('_hosted_memory_epoch',st.reflection.epoch()) if event else st.reflection.epoch()
        binding=((event.get_extra('_hosted_autonomous_action') or {}).get('requestSource') or {}).get('agreement') if event else None
        def current_work():
            import agreement_state
            return self.valid(id,identity) and st.reflection.epoch()==epoch and st.pipeline.handoff_current((event.get_extra('_hosted_autonomous_action') or {}).get('goalId') if event else None) and agreement_state.task_current(st.db,binding)
        control.current=current_work
        if event and event.get_extra('_hosted_main_activation'):event.set_extra('_hosted_run_control',control)
        from model_request_budget import bind
        control.model_budget=bind(s,identity,current_work)
        from tool_request_budget import bind as bind_tools
        control.tool_budget=bind_tools(s,identity,current_work)
        if context is not None:context.hosted_run_control=control
        control.output_tokens=8192 if tools else 4096
        token_limit=autonomy.decision_token_limit.set(control.output_tokens)
        try:
            from model_cache import decision_scope
            provider=self.provider(id)
            with decision_scope(provider,s,cache_namespace or cache_phase,identity.get('id'),cache_phase):
                completion=(event.get_extra('_hosted_autonomous_action') or {}).get('continuation') if event else None
                if isinstance(completion,dict) and completion.get('dsh'):
                    from dsh_tools import resume_autonomous
                    from astrbot.core.agent.run_context import ContextWrapper
                    from native_internal import WorkBudgetExceeded
                    pending=asyncio.create_task(resume_autonomous(s,event,current_work,st.db,ContextWrapper(context=context),completion))
                    canceled=asyncio.create_task(control.cancel.wait())
                    try:
                        # Same inactivity rule as native_internal.run: every
                        # actual model/tool callback advances this RunControl.
                        while True:
                            control.check()
                            done,_=await asyncio.wait((pending,canceled),timeout=max(0,control.last_progress+control.seconds-time.monotonic()),return_when=asyncio.FIRST_COMPLETED)
                            if pending in done:text=await pending;break
                            control.check()
                            if time.monotonic()-control.last_progress>=control.seconds:raise WorkBudgetExceeded('idle_timeout')
                    finally:
                        canceled.cancel()
                        if not pending.done():pending.cancel()
                        await asyncio.gather(pending,canceled,return_exceptions=True)
                    if text is None:
                        event.set_extra('_hosted_dsh_completion_accepted',True)
                        return {'status':'completed','text':'','reason':'dsh_media_pending','usage':{'tokens':control.used_tokens,'modelCalls':control.used_models,'toolCalls':control.used_tools,'estimated':control.estimated_usage},'seconds':0,'evidence':[]}
                    prompt=json.dumps({'kind':'autonomous_tool_continuation','activationId':identity['id'],'result':text,
                        'meaning':'原委托的最终文字；这是平台续接，不是新用户消息。结合主对话自主决定下一步。'},ensure_ascii=False,separators=(',',':'))
                result=await run(provider,control,prompt,system,tools=tools,context=context,contexts=contexts)
            self.metrics.setdefault(id,{})['lastAutonomousRun']={'status':result['status'],'usage':result['usage'],'seconds':result['seconds'],'at':time.time()}
            return result
        finally:
            if event and event.get_extra('_hosted_main_activation'):event.set_extra('_hosted_run_control',None)
            current_message_event.reset(token)
            autonomy.decision_token_limit.reset(token_limit)
            # Internal continuity belongs to this Work only. Do not retain its
            # transcript across other tasks or keep media/tool data resident.
            if event and event.get_extra('_hosted_internal_work') and not event.get_extra('_hosted_main_activation'):
                st.model_journals.pop(('autonomous',identity['id']),None)
            if self.running.get(id) is control:self.running.pop(id,None)
            st.active-=1;st.slot_changed.set();self.care.stamp(s['root'])

    def tools(self,id,identity,scope):
        from astrbot.core.agent.tool import FunctionTool
        runtime=self;s=self.settings[id];st=self.store(id,s)
        class Recall(FunctionTool):
            async def call(self,context,query):
                if not runtime.valid(id,identity):raise WorkStopped('stale_internal_work')
                if not isinstance(query,str) or not 1<=len(query)<=160:raise ValueError('invalid_query')
                subject=scope[8:] if scope.startswith('private:') else '0' if scope=='self' else ''
                enabled=(s['config'].get('behavior') or {}).get('memory',True)
                facts=st.memory.recall(scope,subject,query,time.time(),limit=5) if enabled else []
                summaries=st.reflection.foundation(scope) if enabled else []
                runtime.running[id].evidence.append({'source':'existing_memory','reference':scope})
                return json.dumps({'facts':facts,'summaries':summaries,'meaning':'已有记忆材料，不是网络检索或新的经历'},ensure_ascii=False)
        tools=[companion_state.inspect_tool(st.db,s['config'],scope,lambda:runtime.valid(id,identity),on_read=lambda receipt:runtime.running[id].evidence.append({'source':receipt['source'],'reference':scope+':'+str(receipt['at'])})),Recall(name='recall_memory',description='在当前任务会话范围内查询现有长期记忆和摘要；非网络搜索',parameters={'type':'object','properties':{'query':{'type':'string','maxLength':160}},'required':['query'],'additionalProperties':False})]
        if self.can_reflect(id):
            memory_epoch=st.reflection.epoch()
            class ReflectInterest(FunctionTool):
                async def call(self,context,topic,operation,reason):
                    if not runtime.valid(id,identity) or not runtime.can_reflect(id) or st.reflection.epoch()!=memory_epoch:raise WorkStopped('self_reflection_stale')
                    control=runtime.running.get(id)
                    if not control:raise WorkStopped('self_reflection_has_no_work')
                    control.check()
                    result=companion_state.reflect_interest(st.db,topic,operation,reason,identity['id'],list(control.evidence),time.time())
                    control.evidence.append({'source':'self_interest_choice','reference':identity['id']+':'+result['topic']})
                    return json.dumps(result,ensure_ascii=False)
            tools.append(ReflectInterest(name='reflect_interest',description='在本轮真实读取后，提出增加、降低或放下自身关注主题的修订，最多3个；本次只记录请求，认知在正常压缩时按证据整理，不立即改兴趣、人格、关系或权限。explore增加，cool_down降低，drop放下；不是知识验证。',parameters={'type':'object','properties':{'topic':{'type':'string','minLength':2,'maxLength':50},'operation':{'type':'string','enum':['explore','cool_down','drop']},'reason':{'type':'string','minLength':1,'maxLength':240}},'required':['topic','operation','reason'],'additionalProperties':False}))
        from tool_outcome import structured
        return [structured(tool) for tool in tools]

    def task_tools(self,id,identity,scope,event=None):
        """Actual execution and metadata use the same shared feature registry."""
        result=self.tools(id,identity,scope)
        if event is None:return result
        import inner_tools
        runtime=self;s=self.settings[id];st=self.store(id,s);epoch=st.reflection.epoch()
        class Evidence:
            def append(self,value):runtime.running[id].evidence.append(value)
            def checkpoint(self,value):
                control=runtime.running[id];control.checkpoints.append(value);control.checkpoints[:]=control.checkpoints[-4:]
        binding=((event.get_extra('_hosted_autonomous_action') or {}).get('requestSource') or {}).get('agreement')
        def current_task():
            import agreement_state
            return self.valid(id,identity) and st.pipeline.handoff_current((event.get_extra('_hosted_autonomous_action') or {}).get('goalId')) and agreement_state.task_current(st.db,binding)
        result+=inner_tools.features(s,event,st.db,scope,current_task,identity=identity,evidence=Evidence(),memory_current=lambda:current_task() and st.reflection.epoch()==epoch,effect_current=lambda:current_task() and self.effect_current(event),pipeline=st.pipeline)
        import autonomous_goals
        result+=autonomous_goals.tools(s,event,st.db,current_task)
        if ((event.get_extra('_hosted_autonomous_action') or {}).get('requestSource') or {}).get('origin')=='model':
            result=[tool for tool in result if not getattr(tool,'hosted_effect',False)]
        result+=self.continuation_tools(id,identity,event,current_task)
        return result

    def continuation_tools(self,id,identity,event,current):
        """Only the current authenticated action may register its next step."""
        from astrbot.core.agent.tool import FunctionTool
        runtime=self;s=self.settings[id];st=self.store(id,s)
        def check(context):
            if context.context.event is not event or not current():raise asyncio.CancelledError('stale internal continuation')
        class Continue(FunctionTool):
            async def call(self,context,objective,delay_seconds=300,kind='research',target=''):
                check(context)
                if not isinstance(objective,str) or not 1<=len(objective.strip())<=1000 or type(delay_seconds) is not int or not 300<=delay_seconds<=604800:return json.dumps({'status':'rejected','reason':'invalid_continuation'})
                binding={k:identity[k] for k in ('tenantId','botId','generation','revision','epoch')}
                if kind not in ('research','message') or kind=='research' and target:return json.dumps({'status':'rejected','reason':'invalid_continuation_kind'})
                if kind=='message' and target not in {c['scope'] for c in runtime.candidates(id)}:return json.dumps({'status':'rejected','reason':'contact_not_currently_allowed'})
                try:value=st.pipeline.propose_handoff(event.get_extra('_hosted_pipeline'),binding,{'kind':kind,'scope':target or 'self','objective':objective.strip(),'delaySeconds':delay_seconds,'parentActionId':identity['id']})
                except ValueError as error:return json.dumps({'status':'rejected','reason':str(error)})
                return json.dumps({**value,'meaning':'后续步骤已持久化交接，pending仍须平台接受；不证明已执行或完成。'},ensure_ascii=False)
        minimum=self.policies[id]['config'].get('minSleepSeconds',300)
        class Rest(FunctionTool):
            async def call(self,context,seconds):
                check(context)
                maximum=runtime.policies[id]['config']['maxSleepSeconds']
                if type(seconds) is not int or not minimum<=seconds<=maximum:return json.dumps({'status':'rejected','reason':'rest_out_of_range','minimum':minimum,'maximum':maximum})
                event.set_extra('_hosted_activity_rest',seconds)
                return json.dumps({'status':'accepted','nextActivityAfterSeconds':seconds,'meaning':'仅调整下一次通用自主活动；已有任务及真实入站不受影响。'},ensure_ascii=False)
        class Manage(FunctionTool):
            async def call(self,context,request_id=''):
                check(context);work=event.get_extra('_hosted_pipeline')
                if not request_id:return json.dumps({'tasks':st.pipeline.handoff_catalog(work)},ensure_ascii=False)
                try:return json.dumps(st.pipeline.cancel_handoff(work,request_id),ensure_ascii=False)
                except ValueError:return json.dumps({'status':'rejected','reason':'task_not_owned_or_not_available'})
        tools=[Continue(name='continue_background_task',description='另立后续步骤，至少5分钟后执行。原目标改期用update_autonomous_goal。DSH会回传，通常无需另建核对任务。research用于当前授权内的内部工具任务，最终文字不自动发QQ；message仅选当前允许联系人。每个父动作最多一个，同项重试不重复创建。pending仍须平台确认。可以结束或放下目标；无需继续时不调用，不把放下伪称完成。',parameters={'type':'object','properties':{'objective':{'type':'string','minLength':1,'maxLength':1000},'delay_seconds':{'type':'integer','minimum':300,'maximum':604800},'kind':{'type':'string','enum':['research','message']},'target':{'type':'string','description':'message须选当前allowedContacts完整scope；research留空'}},'required':['objective'],'additionalProperties':False}),Manage(name='manage_autonomous_tasks',description='查看或取消本机器人服务身份创建的后续目标，不能管理人类委托。省略request_id查看；提供真实ID取消。改期更新原目标即可，已发生和未知动作不能撤销。',parameters={'type':'object','properties':{'request_id':{'type':'string','maxLength':36}},'additionalProperties':False})]
        if (event.get_extra('_hosted_autonomous_action') or {}).get('autonomousMoment') and self.policies[id]['config'].get('activityEnabled',True):
            tools.append(Rest(name='rest_until_next_activity',description='自主决定休息及下一次通用活动间隔。不会取消已有目标，不阻止正常聊天或到期任务。主人交代的目标（owner_request）受阻、工具失败或刷不到时，不要用休息回避沉默，先简短如实汇报或更新目标状态。',parameters={'type':'object','properties':{'seconds':{'type':'integer','minimum':minimum,'maximum':self.policies[id]['config']['maxSleepSeconds']}},'required':['seconds'],'additionalProperties':False}))
        return tools

    def make_event(self,id,identity,scope,objective,self_id):
        from astrbot.core.platform.astrbot_message import AstrBotMessage,MessageMember
        from astrbot.core.platform.message_type import MessageType
        from astrbot.core.message.components import Plain
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
        platform=next(p for p in self.core.platform_manager.get_insts() if p.meta().id==id)
        msg=AstrBotMessage();msg.self_id=self_id;msg.message_id=identity['id'];msg.sender=MessageMember(user_id='0',nickname='自主服务任务')
        msg.message=[Plain(objective)];msg.message_str=objective;msg.raw_message=None
        msg.type=MessageType.GROUP_MESSAGE if scope.startswith('group:') else MessageType.FRIEND_MESSAGE
        msg.group_id=scope[6:] if scope.startswith('group:') else ''
        event=AiocqhttpMessageEvent(objective,msg,platform.meta(),scope.split(':',1)[1],platform.bot)
        s=self.settings[id];event.set_extra('_hosted_lease',s);event.set_extra('_hosted_generation',s['generation'])
        event.set_extra('_hosted_initiative',True);event.set_extra('_hosted_internal_work',identity)
        return event

    async def execute(self,id,data):
        s=self.settings[id];st=self.store(id,s)
        await st.wait_compression()
        # Track from admission through receipt settlement, rather than only
        # invoke()'s model lease. Queue waits themselves must not hold the cut.
        task=asyncio.current_task();st.execution_tasks.add(task)
        try:return await self._execute_admitted(id,data,s,st)
        finally:
            st.execution_tasks.discard(task);st.slot_changed.set()

    async def _execute_admitted(self,id,data,s,st):
        identity=data['work'];action=data['action']
        if self.settings.get(id) is not s or not self.valid(id,identity):raise PreflightRejected('stale_internal_work')
        moment=action.get('autonomousMoment') is True
        main_activation=moment or bool(action.get('continuation'))
        if not main_activation or action.get('kind')!='research' or action.get('target'):
            raise PreflightRejected('independent_execution_retired')
        if main_activation:
            if st.active or getattr(st,'waiting',0) or id in self.running or self.provider(id) is None:
                return {'status':'blocked','reason':'foreground_work_busy' if st.active or getattr(st,'waiting',0) or id in self.running else 'model_unavailable','summary':'主模型未空闲或不可用，本次未激活','effects':[],'evidence':[],'unfinished':[],'usage':dict(ZERO_USAGE),'continuationAccepted':False}
            from activity_context import scope_for
            from readonly_journal import ContextRecoveryUnavailable
            try:main_scope=scope_for(st)
            except ContextRecoveryUnavailable as error:return {'status':'blocked','reason':str(error),'summary':'未能确定现有主会话，本次未激活','effects':[],'evidence':[],'unfinished':[],'usage':dict(ZERO_USAGE),'continuationAccepted':False}
        continuation=bool(action.get('continuation') or (action.get('requestSource') or {}).get('parentActionId'))
        model_origin=(action.get('requestSource') or {}).get('origin')=='model'
        if moment and action.get('activationTrigger','activity')=='activity' and not self.policies.get(id,{}).get('config',{}).get('activityEnabled',True):raise PreflightRejected('activity_disabled')
        if (moment or model_origin) and not continuation and not s['config'].get('proactive'):
            return {'status':'blocked','summary':'自主模式已关闭，未发起自主研究模型调用','effects':[],'evidence':[],'unfinished':[action['objective']],'usage':dict(ZERO_USAGE),'continuationAccepted':False,'stopReason':'not_started'}
        identity={**identity,'_model_origin':model_origin,'_continuation':continuation,'_autonomous_moment':moment}
        if not self.valid(id,identity):raise PreflightRejected('stale_internal_work')
        kind=action['kind'];target=''
        import agreement_state
        if not st.pipeline.handoff_current(action.get('goalId')):
            return {'status':'canceled','summary':'原请求已取消，未继续执行','effects':[],'evidence':[],'unfinished':[action['objective']],'usage':dict(ZERO_USAGE),'continuationAccepted':False,'stopReason':'not_started'}
        if not agreement_state.task_current(st.db,(action.get('requestSource') or {}).get('agreement')):
            return {'status':'canceled','summary':'约定已取消或修订，旧版本任务未执行','effects':[],'evidence':[],'unfinished':[action['objective']],'usage':dict(ZERO_USAGE),'continuationAccepted':False,'stopReason':'not_started'}
        identity={**identity,'kind':kind}
        previous=st.pipeline.internal_result(identity['id'])
        if previous:
            st.pipeline.bind_internal(None,s,identity,'self',action['objective'])
            return previous['result'] or {'status':'unknown','summary':'已有动作尚未完整结算；禁止重新执行','effects':previous['effects'],'evidence':[],'unfinished':[action['objective']],'usage':{'modelCalls':0,'toolCalls':0,'tokens':0}}
        scope='self';self_id=str(s.get('expectedUin') or '')
        if not self_id:
            # Older valid QQ sessions may have no persisted expectedUin. Bind
            # self work to this member's real protocol, never a model argument
            # or another member's contact. Tools still recheck login identity.
            platform=next(p for p in self.core.platform_manager.get_insts() if p.meta().id==id)
            try:login=await asyncio.wait_for(platform.bot.get_login_info(),5)
            except asyncio.CancelledError:raise
            except Exception:return {'status':'blocked','summary':'当前绑定协议的QQ登录身份读取失败，未执行任务。','effects':[],'evidence':[],'unfinished':[action['objective']],'usage':dict(ZERO_USAGE),'continuationAccepted':False,'stopReason':'not_started','contextScope':scope}
            if not self.valid(id,identity):return {'status':'canceled','summary':'读取QQ身份期间任务身份或配置已变化，未执行任务。','effects':[],'evidence':[],'unfinished':[action['objective']],'usage':dict(ZERO_USAGE),'continuationAccepted':False,'stopReason':'not_started','contextScope':scope}
            self_id=str(login.get('user_id') or '') if isinstance(login,dict) else ''
            if not re.fullmatch(r'[1-9][0-9]{4,19}',self_id):return {'status':'blocked','summary':'当前绑定协议未返回有效QQ身份，未执行任务。','effects':[],'evidence':[],'unfinished':[action['objective']],'usage':dict(ZERO_USAGE),'continuationAccepted':False,'stopReason':'not_started','contextScope':scope}
        event=self.make_event(id,identity,scope if scope!='self' else 'private:0',action['objective'],self_id)
        if main_activation:
            event.set_extra('_hosted_main_activation',True)
        bound=st.pipeline.bind_internal(event,s,identity,scope,action['objective'])
        if isinstance(bound,dict):
            result=st.pipeline.internal_result(identity['id']);return result['result'] or {'status':'unknown' if result['effects'] else 'canceled','summary':'同一动作已有执行记录，禁止重新执行','effects':result['effects'],'evidence':[],'unfinished':[action['objective']]}
        work=bound;work.stage('observe');work.stage('admission')
        event.set_extra('_hosted_autonomous_action',action)
        memory_epoch=st.reflection.epoch()
        result={'status':'blocked','reason':'task_not_started','text':'','usage':{'tokens':0,'modelCalls':0,'toolCalls':0},'evidence':[]}
        failure=''
        try:
            if not self.valid(id,identity) or st.reflection.epoch()!=memory_epoch:raise asyncio.CancelledError('stale internal memory context')
            work.stage('context');context=self.prepare_context(id,event,scope,action['objective'])
            tools=self.task_tools(id,identity,scope,event)
            context_object=SimpleNamespace(event=event)
            # Main activation receives the authoritative Persona via platform_system
            # in request_context_view; do not inject a second bare copy into contexts[0].
            system='' if main_activation else s['config'].get('systemPrompt','')
            prompt=json.dumps({'kind':'autonomous_activation' if moment else 'autonomous_tool_continuation','activationId':identity['id'],
                **({'continuation':action['continuation']} if action.get('continuation') and not action['continuation'].get('dsh') else {}),
                'meaning':'平台激活，不是用户消息。结合原主对话、人格、目标和真实回执自主行动、修订目标或休息，不必制造任务；最终文字仅记录当前思考，不代表已发QQ。若主人交代的目标（origin=owner_request）受阻、工具失败或查/刷不到，不要靠rest拖延沉默，在非安静时段用hosted_qq_group_send（填主人private_user_id与该goalId作request_id）简短如实汇报卡点，并更新目标状态。'+('到期目标按进展结算或改期。' if action.get('dueGoal') else '')},ensure_ascii=False,separators=(',',':'))
            completed=action.get('continuation') or {}
            if completed.get('dshResult'):
                from tool_completion import dsh_prompt
                receipt=completed['dshResult']
                prompt=dsh_prompt(st.db,receipt['delegationId'],receipt['goal'],completed['result']['text'],receipt['journalScope'])
            result=await self.invoke(id,identity,prompt,system,tools=tools,context=context_object)
        except asyncio.CancelledError:failure='task_canceled'
        except Exception as error:
            from native_internal import WorkBudgetExceeded,WorkStopped
            failure=str(error) if isinstance(error,(WorkBudgetExceeded,WorkStopped)) else type(error).__name__
        # Read both ledgers on the original member, without an IPC round trip
        # or a scheduling point between observation and finalization.
        import pipeline_tools
        effects=st.pipeline.internal_result(identity['id'])['effects']
        if identity.get('cycleId'):
            try:effects=effects+pipeline_tools.work_effects(st.pipeline,identity['id'])
            except (sqlite3.Error,ValueError):
                # Node independently checks the original receipt before closure.
                failure='effect_reconciliation_pending'
        if self.settings.get(id) is not s:
            # drain() keeps this original store alive until the task returns.
            # Only settle its immutable action; never write a replacement
            # member's memory, metrics or relationship state.
            status='partial' if any(e['status']=='confirmed' for e in effects) else 'unknown' if effects else 'canceled'
            feedback={'status':status,'summary':'成员已卸载；原动作回执已保留，未派发部分已撤销。','stopReason':'member_unloaded','effects':effects,'evidence':result['evidence'],'unfinished':['核对原任务剩余部分；不得重复已经确认的操作。'] if effects else [action['objective']],'usage':result['usage'],'contextScope':scope,'toolResults':result.get('toolResults',[]),'checkpoints':result.get('checkpoints',[])}
            st.pipeline.finish_internal(work,feedback)
            return feedback
        status='canceled' if failure=='task_canceled' else 'blocked' if failure else result['status']
        if failure=='effect_reconciliation_pending' or any(e['status']=='unknown' for e in effects):status='partial' if any(e['status']=='confirmed' for e in effects) else 'unknown'
        elif (failure or result['status']!='completed') and any(e['status']=='confirmed' for e in effects):status='partial'
        summary=result['text'][:1600] or result['reason']
        unfinished=[] if status=='completed' else [action['objective']]
        # DSH is the executor for delegated QQ calls. Bilibili receipts
        # establish a separate action and cannot prove QQ delivery.
        for effect in effects:
            if effect['status']!='confirmed':continue
            source='bilibili_receipt' if effect.get('source')=='bilibili' else 'qq_protocol_receipt'
            result['evidence'].append({'source':source,'reference':effect['id']})
        if status=='partial' and effects and all(e['status']=='confirmed' for e in effects) and (failure or result['status']!='completed'):
            summary='已有'+str(len(effects))+'项对外操作获得协议确认；后续计算已停止（'+(failure or result['reason'])+'）。不得重复执行已确认操作。'
            unfinished=['核对已有回执并决定后续步骤；已确认的对外操作不可重复执行。']
        feedback={'status':status,'summary':summary,'stopReason':failure or result['reason'],'evidence':result['evidence'],'evidenceLimits':evidence_limits(result['evidence']),'effects':effects,'unfinished':unfinished,'usage':result['usage'],'contextScope':scope,'toolResults':result.get('toolResults',[]),'checkpoints':result.get('checkpoints',[])}
        if kind=='research' and status=='completed' and feedback['evidence']:
            # Research outcomes stay in the authoritative action ledger and in
            # execution-memory recall, both source-attributed. They are tool
            # task results, never persona self facts, and existing rows of
            # this trusted origin are excluded from every facts recall pool.
            self.metrics.setdefault(id,{}).setdefault('researchResultsLedgered',0)
            self.metrics[id]['researchResultsLedgered']+=1
        feedback['task']={'kind':kind,'target':target,'objective':action['objective'][:400],'sourceScope':action.get('sourceScope') or (action.get('requestSource') or {}).get('scope'),'outerDecision':action.get('outerDecision')}
        feedback['finishedAt']=int(time.time()*1000)
        if action.get('continuation'):
            feedback['continuationAccepted']=bool(event.get_extra('_hosted_main_request_staged') or event.get_extra('_hosted_dsh_completion_accepted')) if main_activation else result.get('usage',{}).get('modelCalls',0)>0
        if moment:
            feedback['autonomousMoment']=True
            feedback['restSeconds']=event.get_extra('_hosted_activity_rest')
        st.pipeline.finish_internal(work,feedback,action.get('goalId'));st.pipeline.finish(work,self.metrics.setdefault(id,{}))
        if main_activation and event.get_extra('_hosted_activation_admitted'):
            from astrbot.core.platform.astr_message_event import current_message_event
            b=s['config'].get('behavior') or {}
            st.reflection.maybe_start(main_scope,{**b,'_persona':s['config'].get('systemPrompt','')},self.provider(id),lambda:self.settings.get(id) is s and id not in self.core.event_bus.stopped_platforms,self.metrics.setdefault(id,{}),current_message_event)
            self.care.track(st,st.reflection.task)
        return feedback

    async def handle(self,id,operation,data):
        if operation=='video_input':
            # Preprocessing borrows the retained ingress identity, not a
            # fabricated foreground Work, tool lease or business round.
            from video_inputs import source
            s=self.settings.get(id)
            if not s or self.closed:raise ValueError('stale_video_input')
            st=self.store(id,s)
            platform=next(p for p in self.core.platform_manager.get_insts() if p.meta().id==id)
            return await source(st,s,data,platform.bot.call_action,
                                lambda:self.settings.get(id) is s and not st.closing)
        if operation=='tool':
            # Execution receipts never acquire or rewrite the model Journal.
            # Their original owner may settle while compression is running.
            s=self.settings.get(id)
            if not s or self.closed:raise ValueError('stale_internal_work')
            st=self.store(id,s)
            if getattr(st,'closing',False):raise ValueError('stale_internal_work')
            import pipeline_tools
            # Only authenticated Node IPC supplies this after checking every
            # intervening web audit/revision. Permissions and owner are unchanged.
            revision=data.get('requestRevision',s['revision'])
            if type(revision) is not int or not 0<revision<=s['revision']:raise ValueError('invalid_tool_request_revision')
            return pipeline_tools.handle(st.pipeline,{**s,'revision':revision},data['operation'],data.get('data',{}))
        if operation!='cancel' and id in self.settings:
            lease=self.settings[id];st=self.store(id,lease)
            if operation not in ('policy','snapshot','agreement_tasks'):await st.wait_compression()
            if self.settings.get(id) is not lease or getattr(st,'closing',False):raise ValueError('stale_internal_work')
        if operation=='policy':return self.install(id,data)
        if operation=='snapshot':return self.snapshot(id)
        if operation=='agreement_tasks':
            p=self.policies.get(id)
            if not p or p['lease'] is not self.settings.get(id) or data.get('epoch')!=p['epoch'] or not self.permit_current(p):raise ValueError('stale_agreement_tasks')
            st=self.store(id,self.settings[id])
            if getattr(st,'compression_active',False) or getattr(st,'compression_boundary',None) is not None:return {'applied':False,'reason':'compression_busy'}
            import agreement_state
            agreement_state.sync_task_terminals(st.db,data['states'])
            return {'applied':True}
        if operation=='handoff_ack':
            p=self.policies.get(id)
            if not p or p['lease'] is not self.settings.get(id) or data.get('epoch')!=p['epoch'] or not self.permit_current(p):raise ValueError('stale_handoff_ack')
            return self.store(id,self.settings[id]).pipeline.acknowledge_handoff(p['epoch'],data['id'],data['receipt'])
        if operation=='execute':
            if id in self.tasks:raise ValueError('background_work_busy')
            self.tasks[id]=asyncio.current_task()
            try:return await self.execute(id,data)
            except PreflightRejected as error:return {'status':'canceled','reason':str(error),'stopReason':'not_started','continuationAccepted':False,'preflightReason':self.validation_error(id,data.get('work') or {}),'summary':'执行前准入未通过，未调用模型或协议','effects':[],'evidence':[],'unfinished':[],'usage':dict(ZERO_USAGE)}
            finally:self.tasks.pop(id,None)
        if operation=='receipt':
            if id not in self.tasks and self.store(id,self.settings[id]).db.execute("SELECT 1 FROM qq_favorite_writes WHERE action=? AND state='unknown' LIMIT 1",(data['id'],)).fetchone():
                from qq_favorite_tools import reconcile
                s=self.settings[id];st=self.store(id,s)
                platform=next((p for p in self.core.platform_manager.get_insts() if p.meta().id==id),None)
                if platform:await reconcile(st.db,platform.bot,str(s.get('expectedUin') or ''),data['id'],lambda:self.settings.get(id) is s and id not in self.core.event_bus.stopped_platforms)
            receipt=self.store(id,self.settings[id]).pipeline.internal_result(data['id'])
            return {**(receipt or {'effects':[]}),'exists':receipt is not None,'active':id in self.tasks}
        if operation=='cancel':self.cancel(id,invalidate=True);return {'ok':True}
        raise ValueError('unknown_autonomy_operation')

    def close(self):
        self.closed=True
        for id in list(self.running):self.cancel(id)
        self.policies.clear();self.events.clear();self.feedbacks.clear();self.pending_ambient.clear()
