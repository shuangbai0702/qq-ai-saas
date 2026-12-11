"""Queued tool results enter the original main pipeline; no independent sender."""
import asyncio,json,time
import aiohttp
from bilibili_tools import manifest


def dsh_prompt(db,call_id,goal,text,journal_scope):
    """Repeat the minimum goal only when the actual Journal lacks this call."""
    from journal_storage import read_snapshot
    from context_protocol import model_json
    snapshot=read_snapshot(db,model_json(journal_scope),ready=True)
    visible=any(call.get('id')==call_id and call.get('function',{}).get('name')=='dsh_delegate'
                for message in (snapshot or {}).get('wire',[]) if message.get('role')=='assistant'
                for call in message.get('tool_calls',[]) if isinstance(call,dict))
    return '（DSH委托结果，调用 '+call_id+'；这是平台续接，对方没有发新消息。）\n'+('原目标：'+goal+'\n' if not visible else '')+text


def acknowledge_received(store,event,work):
    """Receipt means durable Journal acceptance, not merely queue admission."""
    item=event.get_extra('_hosted_tool_completion')
    if not item:return False
    import pipeline_tools
    from journal_storage import read_snapshot
    from context_protocol import model_json,source
    value=pipeline_tools.row(store.db,item['id'])
    request=(value or {}).get('request')
    if not request or request['authority']!='foreground' or request.get('delegation'):return False
    if value['scope']!=work.scope or value['subject']!=work.subject or pipeline_tools.completion_event(value)!=work.event_id:return False
    scope=event.get_extra('_hosted_journal_scope') or ('bot_shared' if store.shared_context else work.scope)
    try:snapshot=read_snapshot(store.db,model_json(scope),ready=True)
    except ValueError as error:
        if str(error)=='journal_snapshot_not_ready':return False
        raise
    if not any((origin:=source(message)) and origin['scope']==work.scope and str(origin['event_id'])==work.event_id
               for message in (snapshot or {}).get('wire',[])):return False
    return pipeline_tools.acknowledge(store.pipeline,item['id'],item['owner'],'done',work.event_id)['updated']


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
        is_dsh=item.get('operation')=='dsh_delegate'
        scope=item['scope'];subject=str(item['senderId']);event_id=('dsh-result:' if is_dsh else 'bilibili-result:')+item['id']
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
        if is_dsh:
            prompt=dsh_prompt(store.db,item['step_id'],item['objective'],item['result']['text'],item['journal_scope'])
        elif item.get('continuation',{}).get('dsh'):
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
