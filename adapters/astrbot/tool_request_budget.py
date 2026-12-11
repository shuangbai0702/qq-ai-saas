"""Tool calls use the same authoritative cycle as main and DSH model requests."""
import asyncio
from bilibili_tools import manifest
from bridge_http import post


def bind(settings,identity,current,*,delegation=None):
    if not identity.get('cycleId'):return None
    async def reserve(request_id):
        if not current():raise asyncio.CancelledError('stale tool budget owner')
        bridge=manifest(settings)
        if not bridge:raise RuntimeError('tool_budget_bridge_unavailable')
        body={'workId':identity['id'],'epoch':identity['epoch'],'requestId':request_id}
        if delegation:body['delegation']=delegation
        status,_=await post(bridge,'tool-request-budget',body)
        if status>=400:raise RuntimeError('tool_budget_reserve_rejected:'+str(status))
    return reserve
