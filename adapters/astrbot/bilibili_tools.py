"""Thin Work-bound tools. No cookies, media processing or social scheduler.

The Node Agent publishes a fenced, purpose-specific bridge manifest. Both the
foreground Agent and autonomous inner Agent use exactly this registry.
"""
import asyncio,hashlib,json,re,time
from pathlib import Path
import aiohttp


from bilibili_images import manifest

def tools(settings,event,current,evidence,identity=None,db=None):
    bridge=manifest(settings)
    if not bridge:return []
    if identity and not bridge.get('allowAutonomous'):return []
    from astrbot.core.agent.tool import FunctionTool
    class BiliTool(FunctionTool):
        @property
        def hosted_effect(self):return any(s.get('operation')==self.name[len('bilibili_'):] and s.get('write') for s in bridge.get('operations',[]))
        async def call(self,context,**args):
            if not current():raise asyncio.CancelledError('stale Bilibili Work')
            live=manifest(settings)
            if not live or live.get('settingsRevision')!=bridge.get('settingsRevision'):return json.dumps({'error':'configuration_changed','receipt':{'status':'rejected'}})
            operation=self.name[len('bilibili_'):]
            spec=next((s for s in live.get('operations',[]) if s.get('operation')==operation),None)
            if spec is None:return json.dumps({'error':'capability_unavailable','receipt':{'status':'rejected'}})
            if not identity and (spec.get('write') or spec.get('scope')!='public.read'):
                owner=str((settings.get('config',{}).get('behavior') or {}).get('ownerUin') or '')
                if event is None or not owner or str(event.get_sender_id())!=owner:
                    return json.dumps({'error':'owner_required','receipt':{'status':'rejected'}})
            continuation=event.get_extra('_hosted_tool_completion') if event is not None else None
            if continuation is not None and (not isinstance(continuation,dict) or any(not isinstance(continuation.get(key),str) or not continuation[key] for key in ('id','owner','workId','scope','senderId','originEvent'))):
                return json.dumps({'error':'invalid_continuation','receipt':{'status':'rejected'}})
            if identity:
                work_id=identity['id'];authority='autonomous';sender=None;epoch=identity.get('epoch')
            else:
                work=event.get_extra('_hosted_pipeline')
                if work is None:return json.dumps({'error':'missing_trusted_work','receipt':{'status':'rejected'}})
                from tool_outcome import foreground_work_id
                work_id=foreground_work_id(work.bot_id,work.scope,work.subject,work.event_id)
                authority='foreground';sender=str(event.get_sender_id());epoch=None
                if continuation:
                    if not isinstance(continuation,dict) or continuation.get('senderId')!=sender or continuation.get('scope')!=work.scope or not continuation.get('workId') or not continuation.get('owner'):return json.dumps({'error':'invalid_continuation','receipt':{'status':'rejected'}})
                    work_id=continuation['workId']
            operation=self.name[len('bilibili_'):]
            step=hashlib.sha256(json.dumps([operation,args],sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            payload={'operation':operation,'args':args,'workId':work_id,'stepId':step,'authority':authority,'deadlineAt':int(time.time()*1000)+90000}
            if not identity:payload['origin']={'scope':work.scope,'eventId':work.event_id,'objective':str(event.get_message_str())[:1000]}
            if operation=='analyze':
                payload['deadlineAt']=int(time.time()*1000)+600000
            if continuation:
                payload['continuation']={'actionId':continuation['id'],'owner':continuation['owner']}
                payload['origin']={'scope':continuation['scope'],'eventId':continuation['originEvent'],'objective':continuation.get('objective','')}
            if sender:payload['senderId']=sender
            if epoch:payload['epoch']=epoch
            base=bridge['url'].rstrip('/')+'/internal/v1/bots/'+bridge['botId']+'/tools'
            headers={'Authorization':'Bearer '+bridge['token']}
            job_id=None
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8),trust_env=False,headers=headers) as client:
                async def small(response):
                    raw=await response.content.read(131073)
                    if len(raw)>131072:raise ValueError('bridge_response_too_large')
                    value=json.loads(raw)
                    if response.status>=400:
                        if 400<=response.status<500 and isinstance(value,dict) and value.get('execution')=='failed' and value.get('receipt')=={'status':'rejected'} and isinstance(value.get('error'),dict) and value['error'].get('code')=='model_not_configured' and value['error'].get('retry')=='never' and isinstance(value['error'].get('userMessage'),str):
                            return {'execution':'failed','receipt':{'status':'rejected'},'error':{'code':'model_not_configured','retry':'never','userMessage':value['error']['userMessage'][:500]}}
                        raise ValueError('tool_bridge_rejected')
                    return value
                try:
                    async with client.post(base,json=payload,allow_redirects=False) as response:job=await small(response)
                    if job.get('execution')=='failed' and job.get('receipt',{}).get('status')=='rejected':
                        if not current():raise asyncio.CancelledError('stale Bilibili rejection')
                        return json.dumps(job,ensure_ascii=False)
                    job_id=job['id']
                    # Even durable queue admission is an async boundary. A late
                    # response must cancel its original Work before returning
                    # pending evidence or leaving a media task behind.
                    if not current():raise asyncio.CancelledError('stale Bilibili admission')
                    if operation=='analyze' and job.get('state') in ('queued','claimed'):
                        pending={'actionId':job_id,'execution':'pending','receipt':{'status':'not_applicable'},'data':{'message':'视频任务已持久排队，尚无分析结果；完成后回到原工作管线，不要重复提交，不得假装已经观看。'}}
                        if evidence is not None:
                            evidence.append({'source':'bilibili_tool','reference':job_id,'status':'pending'})
                            checkpoint=getattr(evidence,'checkpoint',None)
                            if callable(checkpoint):checkpoint({'tool':self.name,'actionId':job_id,'execution':'pending'})
                        return json.dumps(pending,ensure_ascii=False)
                    deadline=time.monotonic()+20
                    while job.get('state') in ('queued','claimed','dispatching'):
                        if not current():raise asyncio.CancelledError('stale Bilibili Work')
                        if time.monotonic()>deadline:raise asyncio.TimeoutError()
                        await asyncio.sleep(.5)
                        async with client.get(base+'/'+job_id,allow_redirects=False) as response:job=await small(response)
                    if not current():raise asyncio.CancelledError('stale Bilibili result')
                    result=job.get('result') or {'execution':'canceled','receipt':{'status':'rejected'},'error':{'code':'canceled_before_dispatch'}}
                    if db is not None:
                        from bilibili_images import record
                        revision=str(settings.get('generation'))+':'+str(settings.get('revision'))
                        images=record(db,result,operation,work_id,revision)
                        if images:result={**result,'imageCandidates':images}
                    if evidence is not None:
                        evidence.append({'source':'bilibili_tool','reference':job_id,'status':result.get('receipt',{}).get('status')})
                        checkpoint=getattr(evidence,'checkpoint',None)
                        if callable(checkpoint):checkpoint({'tool':self.name,'actionId':job_id,'receipt':result.get('receipt'),'data':result.get('data'),'error':result.get('error')})
                    return json.dumps(result,ensure_ascii=False)
                except (asyncio.CancelledError,asyncio.TimeoutError) as interrupted:
                    try:
                        async with client.post(base+'/cancel-work',json={'workId':work_id,'stepId':step},allow_redirects=False,timeout=aiohttp.ClientTimeout(total=2)) as response:await response.read()
                    except (aiohttp.ClientError,asyncio.TimeoutError):pass
                    if isinstance(interrupted,asyncio.CancelledError) or not current():raise asyncio.CancelledError('Bilibili Work canceled')
                    return json.dumps({'actionId':job_id,'execution':'pending','receipt':{'status':'unknown'},'error':{'code':'wait_interrupted','retry':'reconcile','userMessage':'任务等待中断，已申请取消；只查原动作，不得假定未执行或重复提交'}} ,ensure_ascii=False)
                except (ValueError,KeyError,aiohttp.ClientError):
                    return json.dumps({'actionId':job_id,'execution':'failed','receipt':{'status':'unknown'},'error':{'code':'bridge_unavailable','retry':'reconcile','userMessage':'执行服务未确认结果，不得声称操作成功'}} ,ensure_ascii=False)
    result=[]
    for spec in bridge.get('operations',[]):
        op=spec.get('operation')
        if not isinstance(op,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}',op):continue
        parameters=dict(spec.get('args') or {});parameters.pop('$schema',None)
        description=spec.get('description') or '调用已授权B站能力'+op+'，只按当前工具参数合同执行，以真实返回为准'
        if spec.get('write') or spec.get('scope')!='public.read':description+='。仅接受真实主人请求或已授权自主任务，工具可见不代表当前发言者有执行权限'
        result.append(BiliTool(name='bilibili_'+op,description=description+'。由服务端校验当前账号、权限、工作身份和真实回执；失败/未知不得编造成功。',parameters=parameters))
    return result


async def resume_completion(core,id,settings,store,all_settings):
    """Existing initiative sweep resumes a durable tool result; no new timer/sender."""
    bridge=manifest(settings)
    if not bridge or bridge.get('hasCompletions') is False:return False
    from astrbot.core.platform.astrbot_message import AstrBotMessage,MessageMember,Group
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.message.components import Plain
    platform=next((p for p in core.platform_manager.get_insts() if p.meta().id==id),None)
    if platform is None or id in core.event_bus.stopped_platforms:return False
    base=bridge['url'].rstrip('/')+'/internal/v1/bots/'+id+'/tools'
    headers={'Authorization':'Bearer '+bridge['token']}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3),trust_env=False,headers=headers) as client:
        async with client.post(base+'/completion',json={},allow_redirects=False) as response:
            if response.status!=200:return False
            raw=await response.content.read(131073)
            if len(raw)>131072:return False
            item=json.loads(raw).get('completion')
        if not item or all_settings.get(id) is not settings:return False
        if item.get('generation')!=settings.get('generation') or item.get('revision')!=settings.get('revision'):return False
        scope=item['scope'];subject=str(item['senderId']);event_id='bilibili-result:'+item['id']
        status=await asyncio.wait_for(platform.bot.get_status(),3)
        if not status.get('online'):return False
        login=await asyncio.wait_for(platform.bot.get_login_info(),3)
        self_id=str(login.get('user_id') or '')
        if not self_id.isdigit() or settings.get('expectedUin') and self_id!=str(settings['expectedUin']) or all_settings.get(id) is not settings:return False
        if not scope.startswith(('private:','group:')) or scope.startswith('private:') and scope!='private:'+subject:return False
        if scope.startswith('group:') and settings['config'].get('groups') and scope[6:] not in settings['config']['groups']:return False
        row=store.db.execute('SELECT status,attempted FROM pipeline_events WHERE scope=? AND subject=? AND event=?',(scope,subject,event_id)).fetchone()
        if row:
            # Any protocol attempt is non-replayable. A completed no-output
            # outcome also cannot be turned into a different model decision.
            if row[1] or row[0] not in ('received','interrupted'):
                async with client.post(base+'/completion-ack',json={'id':item['id'],'owner':item['owner'],'status':'unknown' if row[0] in ('sending','unknown','interrupted') else 'done'},allow_redirects=False) as response:await response.read()
                return True
            if row[0]=='received':return True
            # Restart before any dispatch: a new computation may safely resume.
            store.db.execute('DELETE FROM pipeline_events WHERE scope=? AND subject=? AND event=? AND attempted=0',(scope,subject,event_id));store.db.commit()
        if item.get('continuation',{}).get('dsh'):
            from dsh_completion import resume
            try:
                text=await resume(settings,item,lambda:all_settings.get(id) is settings and not getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False),store.db)
            except asyncio.CancelledError:raise
            except Exception:
                async with client.post(base+'/completion-ack',json={'id':item['id'],'owner':item['owner'],'status':'pending'},allow_redirects=False) as response:
                    if response.status!=200:raise ValueError('dsh_completion_release_failed')
                    await response.read()
                return True
            if text is None:
                # Host emits pending only after its next original media request
                # is reliably admitted. Retire this consumed completion only.
                async with client.post(base+'/completion-ack',json={'id':item['id'],'owner':item['owner'],'status':'done'},allow_redirects=False) as response:
                    if response.status!=200:raise ValueError('dsh_completion_ack_failed')
                    await response.read()
                return True
            prompt='（先前请求的委托已完成；这是平台结果续接，对方没有发新消息。）\n'+text
        else:
            prompt='（平台工具结果续接：对方没有发新消息。这是先前真实请求的持久任务结果。原请求尚有未完成步骤时，沿用原工作身份和授权继续执行，再交付真实结果或必要限制；不要重复已完成的工具，也不要扩展成新委托，不把片段当完整视频。）\n'+json.dumps({'originalRequest':item['objective'],'toolResult':item['result']},ensure_ascii=False)
        msg=AstrBotMessage();msg.type=MessageType.GROUP_MESSAGE if scope.startswith('group:') else MessageType.FRIEND_MESSAGE
        msg.self_id=self_id;msg.session_id=scope.split(':',1)[1];msg.message_id=event_id
        msg.sender=MessageMember(user_id=subject,nickname='原请求者');msg.message=[Plain(prompt)];msg.message_str=prompt;msg.timestamp=int(time.time());msg.raw_message={'message_type':'group' if scope.startswith('group:') else 'private','user_id':int(subject),'self_id':int(msg.self_id or 0),'message_id':event_id,'sender':{'user_id':int(subject)},'message':[{'type':'text','data':{'text':prompt}}],**({'group_id':int(scope[6:])} if scope.startswith('group:') else {})}
        if scope.startswith('group:'):msg.group=Group(group_id=scope[6:])
        event=platform.create_event(msg);event.set_extra('_hosted_initiative',True);event.set_extra('_hosted_tool_completion',{'id':item['id'],'owner':item['owner'],'workId':item['workId'],'scope':scope,'senderId':subject,'originEvent':item['eventId'],'objective':item['objective']});event.set_extra('_hosted_lease',settings);event.set_extra('_hosted_generation',settings['generation'])
        platform.commit_event(event)
        return True
