"""Advance accepted DSH tasks in the existing member sweep, outside the Writer."""
import asyncio
from types import SimpleNamespace
import dsh_work
from dsh_bridge import manifest


def task_event(platform,settings,job):
    from astrbot.core.platform.astrbot_message import AstrBotMessage,MessageMember,Group
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.message.components import Plain
    scope=job['origin_scope'];autonomous=job['authority']=='autonomous'
    msg=AstrBotMessage();msg.type=MessageType.GROUP_MESSAGE if scope.startswith('group:') else MessageType.FRIEND_MESSAGE
    msg.self_id=job['self_id'];msg.session_id=scope.split(':',1)[-1];msg.message_id=job['id']
    msg.sender=MessageMember(user_id='0' if autonomous else job['sender_id'],nickname='原委托者')
    msg.message=[Plain('')];msg.message_str='';msg.raw_message={}
    if scope.startswith('group:'):msg.group=Group(group_id=scope[6:])
    event=platform.create_event(msg)
    from bot_pipeline import Work
    import time
    event.set_extra('_hosted_pipeline',Work(settings['botId'],scope,job['sender_id'],job['self_id'],job['id'],'tool',time.time(),settings))
    event.set_extra('_hosted_dsh_work',dsh_work.proof(job));event.set_extra('_hosted_dsh_call',job['step_id'])
    event.set_extra('_hosted_lease',settings);event.set_extra('_hosted_generation',settings['generation'])
    event.set_extra('_hosted_journal_scope',job['journal_scope'])
    if autonomous:
        event.set_extra('_hosted_internal_work',{**job['internal'],'delegation':{'id':job['id'],'owner':job['lease_owner']}});event.set_extra('_hosted_main_activation',True)
        event.set_extra('_hosted_autonomous_action',{'kind':'dsh_delegate',**job['internal'].get('action',{})})
    return event


async def execute(core,platform,settings,store,all_settings,job):
    owner=job['lease_owner'];id=job['id'];db=store.db
    def current():
        from web_base import same_owner
        if getattr(store,'closing',False) or not same_owner(all_settings.get(settings['botId']),settings) or settings['botId'] in core.event_bus.stopped_platforms:return False
        if getattr(getattr(core,'_hosted_stop_fence',None),'quiescing',False):return False
        if job['authority']=='autonomous':
            policy=getattr(getattr(core,'_hosted_autonomous',None),'policies',{}).get(settings['botId'])
            if not policy or policy['lease'] is not settings or policy['epoch']!=job['mode_epoch'] or policy['config']['mode']!='active':return False
        from pipeline_tools import row,same_lease
        return same_lease(row(db,id),owner)
    control=None;heartbeat=None
    async def renew():
        while True:
            await asyncio.sleep(30)
            if not current() or not dsh_work.renew(db,settings,id,owner):
                task.cancel();return
    task=asyncio.current_task()
    try:
        if not current() or not dsh_work.renew(db,settings,id,owner):raise asyncio.CancelledError('stale DSH task')
        event=task_event(platform,settings,job)
        if job['authority']=='autonomous':
            from native_internal import RunControl
            from model_request_budget import bind
            control=RunControl(**job['budget'],seconds=0,current=current)
            control.model_budget=bind(settings,job['internal'],current,delegation={'id':id,'owner':owner})
            from tool_request_budget import bind as bind_tools
            control.tool_budget=bind_tools(settings,job['internal'],current,delegation={'id':id,'owner':owner})
            if control.model_budget is None:raise ValueError('dsh_original_budget_missing')
        context=SimpleNamespace(context=SimpleNamespace(event=event,context=getattr(core,'star_context',None),hosted_run_control=control))
        bridge=manifest(settings)
        if not bridge:raise ValueError('dsh_bridge_unavailable')
        heartbeat=asyncio.create_task(renew())
        from astrbot.core.platform.astr_message_event import current_message_event
        token=current_message_event.set(event)
        try:
            from dsh_tools import tools
            text=await tools(settings,event,current,db,bridge,store.social)[0].run(context,**job['input'])
        finally:current_message_event.reset(token)
        if not current():raise asyncio.CancelledError('stale DSH result')
        dsh_work.finish(db,id,owner,{'execution':'completed','receipt':{'status':'not_applicable'},'text':text})
    except asyncio.CancelledError:
        if not getattr(store,'storage_closed',False):dsh_work.finish(db,id,owner,dsh_work.failure('task_interrupted'))
        raise
    except Exception as error:
        from model_cache import record_diagnostic
        record_diagnostic(settings,{'kind':'dsh_background_error','workId':job['work_id'],'reason':dsh_work.error_code(error)})
        if not getattr(store,'storage_closed',False):dsh_work.finish(db,id,owner,dsh_work.failure(dsh_work.error_code(error)))
    finally:
        if heartbeat:
            heartbeat.cancel();await asyncio.gather(heartbeat,return_exceptions=True)


def advance(core,id,settings,store,all_settings):
    """Called by the existing sweep even while ordinary main work is active."""
    if getattr(store,'closing',False):return
    platform=next((p for p in core.platform_manager.get_insts() if p.meta().id==id),None)
    if platform is None or id in core.event_bus.stopped_platforms:return
    running=store.dsh_tasks
    for job in dsh_work.claim(store.db,settings,running):
        task=asyncio.create_task(execute(core,platform,settings,store,all_settings,job))
        running[job['id']]=task
        def completed(task,key=job['id']):
            if running.get(key) is task:running.pop(key,None)
            if not task.cancelled():task.exception()
            if getattr(store,'closing',False) and not running and not store.local_db_workers:store.close_storage()
        task.add_done_callback(completed)
    from pipeline_tools import row,same_lease
    for key,task in tuple(running.items()):
        value=row(store.db,key)
        if not value or not same_lease(value,value['lease_owner']):task.cancel()
