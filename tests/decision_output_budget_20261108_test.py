"""Real SDK final HTTP budget, isolated and entirely in-memory MockTransport."""
import asyncio,json,os,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace as NS
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]
temporary=tempfile.TemporaryDirectory();os.environ['ASTRBOT_ROOT']=temporary.name
import runtime_bootstrap
runtime_bootstrap.initialize_runtime_bootstrap()
from slim_bootstrap import install
install()
import httpx,autonomy
from behavior import install_runtime
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial


class Budget(unittest.IsolatedAsyncioTestCase):
    async def test_review_effort_is_request_local_on_real_sdk_http_and_cancel(self):
        from model_cache import auxiliary_scope,bind_system_contract,decision_scope,unbind_system_contract
        from unittest.mock import patch
        requests=[];entered=asyncio.Event();release=asyncio.Event()
        async def handler(request):
            body=json.loads(request.content);requests.append(body)
            if body['messages'][-1]['content']=='slow review':
                entered.set();await release.wait()
            return httpx.Response(200,json={'id':'offline','model':'offline','choices':[{'index':0,'message':{'role':'assistant','content':'OK'},'finish_reason':'stop'}]})
        with patch.object(ProviderOpenAIOfficial,'_create_http_client',lambda self,c:httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            runtime=install_runtime(NS(event_bus=NS(stopped_platforms=set()),provider_manager=NS(inst_map={})),{})
            provider=ProviderOpenAIOfficial({'id':'offline','type':'openai_chat_completion','model':'offline','key':['fixture'],'api_base':'https://fixture.invalid/v1','custom_extra_body':{'reasoning_effort':'max','max_tokens':4096}}, {})
        lease={'tenantId':'fixture-tenant','botId':'fixture-bot','config':{'reviewReasoningEffort':'low'}}
        bind_system_contract(provider,object(),lease)
        context=[{'role':'user','content':'earlier input'},{'role':'assistant','content':'earlier reply'}]
        async def chat(prompt='current input'):
            return await provider.text_chat(prompt=prompt,system_prompt='fixed system',contexts=context,func_tool=None,request_max_retries=0)
        try:
            await chat();original=requests[-1]['messages']
            for effort in ('low','medium','high','xhigh','max',None):
                lease['config']['reviewReasoningEffort']=effort
                with auxiliary_scope(provider,'group_freshness'),decision_scope(provider,lease,'group_freshness'):
                    await chat()
                self.assertEqual(requests[-1].get('reasoning_effort'),effort)
                if effort is None:self.assertNotIn('reasoning_effort',requests[-1])
                self.assertEqual(requests[-1]['messages'],original)
                self.assertEqual(requests[-1]['max_tokens'],4096)
            lease['config']['reviewReasoningEffort']='low'
            for phase in ('small_summary','owner_contact','group_presence'):
                with auxiliary_scope(provider,phase):await chat()
                self.assertEqual(requests[-1]['reasoning_effort'],'max')
            wrong={**lease,'tenantId':'other-tenant'}
            with auxiliary_scope(provider,'group_freshness'),decision_scope(provider,wrong,'group_freshness'):await chat()
            self.assertEqual(requests[-1]['reasoning_effort'],'max','another tenant cannot supply a review setting')
            async def slow_review():
                with auxiliary_scope(provider,'group_freshness'),decision_scope(provider,lease,'group_freshness'):
                    await chat('slow review')
            task=asyncio.create_task(slow_review())
            try:
                await entered.wait()
                self.assertEqual(requests[-1]['reasoning_effort'],'low')
                await chat()
                self.assertEqual(requests[-1]['reasoning_effort'],'max','concurrent main request must keep its own setting')
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
            await chat();self.assertEqual(requests[-1]['reasoning_effort'],'max')
            self.assertEqual(len(requests),14,'one actual HTTP request per call; no negotiation or inference retries')
            self.assertEqual(provider.provider_config['custom_extra_body'],{'reasoning_effort':'max','max_tokens':4096})
        finally:
            unbind_system_contract(provider);await provider.client.close();runtime['close']()

    async def test_default_64k_reaches_real_chat_and_summary_stream_without_context_changes(self):
        from model_cache import auxiliary_scope
        from provider_wire_hooks import DEFAULT_OUTPUT_TOKENS
        self.assertEqual(DEFAULT_OUTPUT_TOKENS,65536)
        requests=[]
        async def handler(request):
            body=json.loads(request.content);requests.append(body)
            if body.get('stream'):
                frames=[{'id':'offline','model':'offline','choices':[{'index':0,'delta':{'role':'assistant','content':'OK'},'finish_reason':None}]},
                        {'id':'offline','model':'offline','choices':[{'index':0,'delta':{},'finish_reason':'stop'}]}]
                raw=''.join('data: '+json.dumps(frame)+'\n\n' for frame in frames)+'data: [DONE]\n\n'
                return httpx.Response(200,content=raw,headers={'Content-Type':'text/event-stream'})
            return httpx.Response(200,json={'id':'offline','model':'offline','choices':[{'index':0,'message':{'role':'assistant','content':'OK'},'finish_reason':'stop'}]})
        old=ProviderOpenAIOfficial._create_http_client
        ProviderOpenAIOfficial._create_http_client=lambda self,c:httpx.AsyncClient(transport=httpx.MockTransport(handler))
        runtime=install_runtime(NS(event_bus=NS(stopped_platforms=set()),provider_manager=NS(inst_map={})),{})
        config={'id':'offline','type':'openai_chat_completion','model':'offline','key':['fixture'],'api_base':'https://fixture.invalid/v1'}
        provider=ProviderOpenAIOfficial(config,{})
        context=[{'role':'user','content':'earlier input'},{'role':'assistant','content':'earlier reply'}]
        try:
            await provider.text_chat(prompt='current input',system_prompt='fixed system',contexts=context)
            original=requests[-1]['messages']
            self.assertEqual(original,[{'role':'system','content':'fixed system'},*context,{'role':'user','content':'current input'}])
            self.assertEqual(requests[-1]['max_tokens'],65536)
            with auxiliary_scope(provider,'small_summary',scope='bot_shared'):
                async for _ in provider.text_chat_stream(prompt='current input',system_prompt='fixed system',contexts=context):pass
            self.assertEqual(requests[-1]['max_tokens'],65536)
            self.assertEqual(requests[-1]['messages'],original)
            self.assertNotIn('max_completion_tokens',requests[-1])
            self.assertNotIn('custom_extra_body',provider.provider_config,'defaults must not mutate the shared provider config')
        finally:
            await provider.client.close();runtime['close']();ProviderOpenAIOfficial._create_http_client=old

    async def test_upstream_declared_max_and_64k_to_32k_auto_fallback_for_chat_and_stream(self):
        from model_cache import auxiliary_scope,bind_system_contract,unbind_system_contract
        from openai import BadRequestError,InternalServerError
        requests=[];mode={'kind':'ok'}
        async def handler(request):
            body=json.loads(request.content);requests.append(body)
            if mode['kind']=='reject_gt_32k' and body.get('max_tokens',0)>32768:
                return httpx.Response(400,json={'error':{'param':'max_tokens','message':'max_tokens must be <= 32768'}})
            if mode['kind']=='context_err':
                return httpx.Response(400,json={'error':{'code':'context_length_exceeded','message':'maximum context length exceeded'}})
            if mode['kind']=='server_500':
                return httpx.Response(500,json={'error':{'message':'upstream 500'}})
            if body.get('stream'):
                frames=[{'id':'offline','model':body['model'],'choices':[{'index':0,'delta':{'role':'assistant','content':'OK'},'finish_reason':None}]},
                        {'id':'offline','model':body['model'],'choices':[{'index':0,'delta':{},'finish_reason':'stop'}]}]
                raw=''.join('data: '+json.dumps(frame)+'\n\n' for frame in frames)+'data: [DONE]\n\n'
                return httpx.Response(200,content=raw,headers={'Content-Type':'text/event-stream'})
            return httpx.Response(200,json={'id':'offline','model':body['model'],'choices':[{'index':0,'message':{'role':'assistant','content':'OK'},'finish_reason':'stop'}]})
        old=ProviderOpenAIOfficial._create_http_client
        ProviderOpenAIOfficial._create_http_client=lambda self,c:httpx.AsyncClient(transport=httpx.MockTransport(handler))
        runtime=install_runtime(NS(event_bus=NS(stopped_platforms=set()),provider_manager=NS(inst_map={})),{})
        provider=ProviderOpenAIOfficial({'id':'offline','type':'openai_chat_completion','model':'m-main','key':['fixture'],'api_base':'https://fixture.invalid/v1'},{})
        lease={'tenantId':'t','botId':'b','config':{'model':'m-main','summaryModel':'m-sum','modelOutputTokens':{'main':96000,'summary':131072}}}
        bind_system_contract(provider,object(),lease)
        try:
            # 1) Upstream declared max applies per role (main vs summary)
            await provider.text_chat(prompt='hi',contexts=[])
            self.assertEqual(requests[-1]['max_tokens'],96000)
            with auxiliary_scope(provider,'small_summary',scope='bot_shared'):
                async for _ in provider.text_chat_stream(prompt='sum',contexts=[]):pass
            self.assertEqual(requests[-1]['model'],'m-sum')
            self.assertEqual(requests[-1]['max_tokens'],131072)

            # 2) Deterministic 400 max_tokens rejection triggers 1-shot 32K fallback and remembers it
            lease['config']={'model':'m-main','summaryModel':'m-sum'}
            mode['kind']='reject_gt_32k'
            before=len(requests)
            await provider.text_chat(prompt='hi2',contexts=[])
            self.assertEqual([r['max_tokens'] for r in requests[before:]],[65536,32768])
            # Subsequent chat on same model immediately uses remembered 32768 without hitting 400
            before=len(requests)
            await provider.text_chat(prompt='hi3',contexts=[])
            self.assertEqual([r['max_tokens'] for r in requests[before:]],[32768])
            # Streaming summary on distinct model m-sum falls back from 65536 -> 32768 too
            before=len(requests)
            with auxiliary_scope(provider,'small_summary',scope='bot_shared'):
                async for _ in provider.text_chat_stream(prompt='sum2',contexts=[]):pass
            self.assertEqual([r['max_tokens'] for r in requests[before:]],[65536,32768])

            # 3) Non-output-limit 400 (context_length_exceeded) and 500 never trigger fallback
            provider2=ProviderOpenAIOfficial({'id':'o2','type':'openai_chat_completion','model':'m-other','key':['fixture'],'api_base':'https://fixture.invalid/v1'},{})
            try:
                mode['kind']='context_err';before=len(requests)
                with self.assertRaises(BadRequestError):await provider2.text_chat(prompt='ctx',contexts=[])
                self.assertEqual(len(requests)-before,1)
                mode['kind']='server_500';before=len(requests)
                with self.assertRaises(InternalServerError):await provider2.text_chat(prompt='s500',contexts=[])
                self.assertEqual(len(requests)-before,1)
            finally:
                await provider2.client.close()
        finally:
            unbind_system_contract(provider);await provider.client.close();runtime['close']();ProviderOpenAIOfficial._create_http_client=old

    async def test_real_http_uses_task_budget_without_changing_provider_or_another_task(self):
        requests=[]
        async def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200,json={'id':'offline','model':'offline','choices':[{'index':0,'message':{'role':'assistant','content':'{"contact":false,"topic":""}'},'finish_reason':'stop'}]})
        old=ProviderOpenAIOfficial._create_http_client
        ProviderOpenAIOfficial._create_http_client=lambda self,c:httpx.AsyncClient(transport=httpx.MockTransport(handler))
        runtime=install_runtime(NS(event_bus=NS(stopped_platforms=set()),provider_manager=NS(inst_map={})),{})
        provider=ProviderOpenAIOfficial({'id':'offline','type':'openai_chat_completion','model':'offline','key':['fixture'],'api_base':'https://fixture.invalid/v1','custom_extra_body':{'max_tokens':4096}}, {})
        try:
            token=autonomy.decision_token_limit.set(autonomy.DECISION_OUTPUT_TOKENS)
            try:await provider.text_chat(prompt='structured decision',contexts=[],func_tool=None)
            finally:autonomy.decision_token_limit.reset(token)
            await provider.text_chat(prompt='normal',contexts=[],func_tool=None)
            self.assertEqual(requests[0].get('max_tokens'),autonomy.DECISION_OUTPUT_TOKENS)
            self.assertEqual(requests[1].get('max_tokens'),4096)
            self.assertEqual(len(requests),2,'no automatic repair/model retry')
            self.assertIsNone(autonomy.decision_token_limit.get())
            provider.provider_config['custom_extra_body']={'max_completion_tokens':4096}
            token=autonomy.decision_token_limit.set(autonomy.DECISION_OUTPUT_TOKENS)
            try:await provider.text_chat(prompt='structured completion-token decision',contexts=[],func_tool=None)
            finally:autonomy.decision_token_limit.reset(token)
            self.assertEqual(requests[-1]['max_completion_tokens'],autonomy.DECISION_OUTPUT_TOKENS)
            self.assertNotIn('max_tokens',requests[-1],'do not send conflicting provider limits')
            self.assertEqual(provider.provider_config['custom_extra_body'],{'max_completion_tokens':4096})
            # The owner-only headroom must survive the real SDK's final merge,
            # including providers using max_completion_tokens.
            for key in ('max_tokens','max_completion_tokens'):
                provider.provider_config['custom_extra_body']={key:4096}
                token=autonomy.decision_token_limit.set(autonomy.OWNER_DECISION_OUTPUT_TOKENS)
                try:await provider.text_chat(prompt='owner decision',contexts=[],func_tool=None)
                finally:autonomy.decision_token_limit.reset(token)
                self.assertEqual(requests[-1][key],8192)
                self.assertNotIn('max_completion_tokens' if key=='max_tokens' else 'max_tokens',requests[-1])
                self.assertEqual(provider.provider_config['custom_extra_body'],{key:4096})
        finally:
            await provider.client.close();runtime['close']();ProviderOpenAIOfficial._create_http_client=old


if __name__=='__main__':
    try:unittest.main()
    finally:temporary.cleanup()
