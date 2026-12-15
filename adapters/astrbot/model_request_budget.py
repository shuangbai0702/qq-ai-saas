"""Per-request bridge into the existing authoritative autonomy cycle budget."""
import asyncio
import aiohttp
from bilibili_tools import manifest


class ModelBudgetRejected(RuntimeError):
    # Only stable local contract codes may cross into diagnostics.
    def __init__(self, phase, status, response):
        reason=response.get('error') if isinstance(response,dict) else None
        self.code=reason if status==409 and reason in (
            'model_budget_exhausted','model_token_budget_exhausted','model_daily_budget_exhausted',
            'model_budget_owner_missing','model_budget_owner_expired','model_budget_delegation_expired',
            'model_request_identity_conflict','model_request_already_reserved','model_request_not_reserved',
        ) else 'model_budget_rejected'
        super().__init__('model_budget_'+phase+'_rejected:'+str(status))


def bind(settings,identity,current,*,delegation=None):
    if not identity.get('cycleId'):return None
    async def transition(request_id,phase,tokens):
        # Settlement must survive a stale execution lease: the server verifies
        # ownership and permits receipts for an already reserved request.
        if phase=='reserve' and not current():raise asyncio.CancelledError('stale model budget owner')
        bridge=manifest(settings)
        if not bridge:raise RuntimeError('model_budget_bridge_unavailable')
        from bridge_http import post
        body={'workId':identity['id'],'epoch':identity['epoch'],'requestId':request_id,'phase':phase,'source':'dsh' if delegation else 'main','tokens':tokens}
        if delegation:body.update(effectId=delegation['id'],owner=delegation['owner'])
        status,response=await post(bridge,'model-request-budget',body)
        if status>=400:raise ModelBudgetRejected(phase,status,response)
    return transition
