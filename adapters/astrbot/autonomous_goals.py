"""Exact-ID goal tools over the existing authenticated runtime bridge."""
import asyncio,json
import aiohttp
from bilibili_tools import manifest

async def scheduled_source(settings,event,request_id,current):
    """Read the existing authoritative Goal, without adding model context."""
    from bot_pipeline import Work
    work=event.get_extra('_hosted_pipeline');identity=event.get_extra('_hosted_internal_work')
    if (not isinstance(work,Work) or not isinstance(identity,dict)
            or not event.get_extra('_hosted_main_activation') or event.get_extra('_hosted_tool_completion')
            or work.source!='autonomous' or work.subject!='service:'+str(settings.get('botId'))
            or work.event_id!=identity.get('id') or work.bot_id!=settings.get('botId')
            or any(identity.get(k)!=settings.get(k) for k in ('tenantId','botId','generation','revision'))):return None
    bridge=manifest(settings)
    if not bridge:return None
    from bridge_http import post
    try:
        status,value=await post(bridge,'autonomous-goals/read',{'trusted':{'scope':'self','senderId':'0','work':{'id':identity['id'],'epoch':identity['epoch']}}})
        if not current() or status>=400:return None
        goal=next((g for g in value.get('goals',[]) if g.get('id')==request_id and g.get('status')=='active'),None)
        if not goal:return None
        source=goal.get('source')
        if not isinstance(source,dict):return None
        if 'origin' in goal and goal.get('origin')!='owner_request' and source.get('owner'):
            source={**source,'owner':False}
        return source
    except (aiohttp.ClientError,asyncio.TimeoutError,ValueError):return None

def tools(settings,event,db,current):
    if event is None or not manifest(settings):return []
    from astrbot.core.agent.tool import FunctionTool
    class GoalTool(FunctionTool):
        async def call(self,context,**args):
            if getattr(getattr(context,'context',None),'event',None) is not event or not current():raise asyncio.CancelledError('stale goal Work')
            bridge=manifest(settings)
            work=event.get_extra('_hosted_pipeline')
            internal=event.get_extra('_hosted_internal_work')
            if not bridge or work is None:return json.dumps({'status':'rejected','reason':'missing_trusted_work'})
            if internal:
                if internal.get('id')!=work.event_id:return json.dumps({'status':'rejected','reason':'work_identity_mismatch'})
                trusted={'scope':work.scope if work.scope.startswith(('private:','group:')) else 'self','senderId':'0','work':{'id':internal['id'],'epoch':internal['epoch']}}
            else:
                trusted={'scope':work.scope,'senderId':str(event.get_sender_id())}
            payload={'trusted':trusted}
            operation='read'
            if self.name=='update_autonomous_goal':operation='update';payload['update']=args
            try:
                from bridge_http import post
                status,value=await post(bridge,'autonomous-goals/'+operation,payload)
                if not current():raise asyncio.CancelledError('stale goal result')
                if status>=400:return json.dumps({'status':'rejected','reason':'goal_bridge_rejected','detail':value},ensure_ascii=False)
                return json.dumps(value,ensure_ascii=False)
            except (aiohttp.ClientError,asyncio.TimeoutError,ValueError):
                return json.dumps({'status':'unknown','reason':'goal_bridge_unavailable','instruction':'先按原goalId读取权威revision，不得假报修改成功或盲目重复修改'})
    changes={'type':'object','properties':{'reviewAfterSeconds':{'type':'integer','minimum':60,'maximum':604800,'description':'活跃任务下次复查距现在的秒数，遵守休眠设置及原任务最早时间。只改进度不改期。'},'title':{'type':'string','minLength':1,'maxLength':1000},'reason':{'type':'string','minLength':1,'maxLength':12000},'successCondition':{'type':'string','minLength':1,'maxLength':12000},'nextIntention':{'type':'string','maxLength':12000},'progress':{'type':'string','maxLength':12000},'status':{'type':'string','enum':['active','paused','completed','abandoned']}},'additionalProperties':False,'minProperties':1}
    return [GoalTool(name='read_autonomous_goals',description='完整读取当前授权范围内未终结Goal的当前表述、原始来源、约束、进度和revision；不返回执行历史，不授予外发权限。task.dueGoal标识已接受的到期任务，已有资料不足时按此ID核对。自主决定执行、改期或放弃，用update_autonomous_goal结算，改期传reviewAfterSeconds；NO_REPLY或激活完成不等于履约，已确认或未知操作不得重发。',parameters={'type':'object','properties':{},'additionalProperties':False}),
            GoalTool(name='update_autonomous_goal',description='按精确goalId和读取到的expectedRevision CAS修改目标当前表述、动机、进度、完成条件、下一意图或状态。source.originalGoal保留历史来源，用户明确限制持续有效；完成条件以最新已确认revision为准。completed须实际满足完成条件，道歉、解释或用户自行解决不等于履约；未送达、迟到或失败须如实记录，自主决定继续、延期或abandoned，不重发已确认或未知操作。主人交代的目标（owner_request）受阻、工具失败或刷不到时，须如实记录原因并在允许时向主人简短汇报，不要靠沉默或rest拖延。模型暂停paused可恢复；paused_user/paused_mode须由原控制入口解除。冲突后读取再判断，真实状态以返回为准。',parameters={'type':'object','properties':{'goalId':{'type':'string'},'expectedRevision':{'type':'integer','minimum':1},'changes':changes},'required':['goalId','expectedRevision','changes'],'additionalProperties':False})]
