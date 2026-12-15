"""Offline SDK wire and provider lifetime regressions. Never contact QQ or a model."""
import asyncio,contextvars,inspect,json,os,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]
import httpx
import model_cache as cache
import main_model
import model_egress


class MainModel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ,{'ASTRBOT_ROOT':tmp.name}))
        import runtime_bootstrap
        runtime_bootstrap.initialize_runtime_bootstrap()
        if 'astrbot.core.provider.entities' not in sys.modules:
            import slim_bootstrap
            slim_bootstrap.install()
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
        from provider_wire_hooks import install_provider_hooks
        class Provider(ProviderOpenAIOfficial):
            def _create_http_client(self,config):return model_egress.client(config)
        self.current=True
        install_provider_hooks(Provider,contextvars.ContextVar('event',default=None),{},{},{},
            setting=lambda e:None,current=lambda e:True,delivery_current=lambda e:self.current,provider_for=lambda _:None,
            inject=lambda f,o,a,k:inspect.signature(f).bind(o,*a,**k))
        self.provider=Provider({'id':'test','type':'openai_chat_completion','model':'fixture','key':['fixture'],
                                'api_base':'https://fixture.invalid/v1','timeout':60},{})
        self.addAsyncCleanup(self.provider.client.close)
        self.payload={'messages':[{'role':'system','content':'base'},{'role':'user','content':'input'}],'model':'fixture'}
        self.wires=[]
        async def handle(_,request):
            self.wires.append((json.loads(request.content),request.extensions['timeout']))
            return self.reply()
        self.enterContext(patch.object(httpx.AsyncHTTPTransport,'handle_async_request',handle))

    async def read(self,tools=None):
        extra={'_hosted_pipeline':NS(source='message',event_id='id',scope='private:1')}
        token=cache.begin_attempt(NS(get_extra=extra.get),self.provider)
        try:
            cache.expect_append_only_messages(self.payload['messages'])
            return await self.provider._query(dict(self.payload),tools,request_max_retries=0)
        finally:cache.reset_attempt(token)

    def stream(self,finish='stop',deltas=None):
        body=''
        for delta,reason in deltas or [({'role':'assistant','reasoning_content':'private'},None),({'content':'done'},None),({},finish)]:
            row={'id':'test','model':'fixture','created':1,'object':'chat.completion.chunk',
                 'choices':[{'index':0,'delta':delta,'finish_reason':reason}]}
            body+='data: '+json.dumps(row)+'\n\n'
        return httpx.Response(200,headers={'content-type':'text/event-stream'},stream=httpx.ByteStream((body+'data: [DONE]\n\n').encode()))

    def normal(self):
        return httpx.Response(200,headers={'content-type':'application/json'},stream=httpx.ByteStream(json.dumps({
            'id':'test','object':'chat.completion','model':'fixture','created':1,
            'choices':[{'index':0,'message':{'role':'assistant','content':'done'},'finish_reason':'stop'}]}).encode()))

    async def test_main_sse_sdk_only_complete_response_and_progress(self):
        self.reply=self.stream
        progress=main_model.MainRead.progress
        calls=[]
        with patch.object(main_model.MainRead,'progress',lambda read:(calls.append(1),progress(read))):
            result=await self.read()
        self.assertEqual(result.completion_text,'done')
        self.assertEqual(len(calls),2)
        [(body,limits)]=self.wires
        self.assertEqual(body['messages'],self.payload['messages'])
        self.assertTrue(body['stream'])
        self.assertEqual((limits['connect'],limits['read']),(15,180))
        self.assertEqual(self.provider.timeout,60)

    async def test_split_tool_arguments_and_invalid_json(self):
        tools=NS(get_func_desc_openai_style=lambda **kw:[{'type':'function','function':{'name':'lookup'}}])
        def reply(tail):
            call={'index':0,'type':'function','id':'lookup-id','function':{'name':'lookup','arguments':'{"page":'}}
            part={'index':0,'function':{'arguments':tail}}
            return self.stream(deltas=[({'role':'assistant','tool_calls':[call]},None),
                                       ({'tool_calls':[part]},None),({},'tool_calls')])
        self.reply=lambda:reply('2}')
        result=await self.read(tools)
        self.assertEqual(result.tools_call_args,[{'page':2}])
        self.assertEqual(result.tools_call_name,['lookup'])
        self.reply=lambda:reply('2')
        with self.assertRaises(ValueError):await self.read(tools)
        self.assertEqual(len(self.wires),2)
        self.assertEqual(main_model.retry_seconds(self.provider),0)

    async def test_stream_refusal_or_ignored_stream(self):
        self.reply=self.normal
        self.assertEqual((await self.read()).completion_text,'done')
        self.assertEqual(len(self.wires),1)
        self.assertFalse(main_model.availability(self.provider).streaming)
        main_model.availability(self.provider).streaming=True
        def reply():
            if not self.wires[-1][0]['stream']:return self.normal()
            return httpx.Response(400,json={'error':{'param':'stream','message':'unsupported'}})
        self.reply=reply
        self.assertEqual((await self.read()).completion_text,'done')
        self.assertEqual((await self.read()).completion_text,'done')
        self.assertEqual([b['stream'] for b,_ in self.wires],[True,True,False,False])

    async def test_no_retry_after_incomplete_or_unrelated_error(self):
        self.reply=lambda:self.stream(None)
        with self.assertRaises(main_model.IncompleteStream):await self.read()
        self.assertEqual(len(self.wires),1)
        self.assertEqual(main_model.retry_seconds(self.provider),300)
        self.reply=lambda:httpx.Response(400,json={'error':{'message':'invalid image','param':'messages'}})
        from openai import BadRequestError
        with self.assertRaises(BadRequestError):await self.read()
        self.assertEqual(len(self.wires),2)
        self.assertEqual(main_model.availability(self.provider).failures,1)
        self.reply=self.stream
        await self.read()
        self.assertEqual(main_model.retry_seconds(self.provider),0)

    async def test_idle_timeout_closes_stream_and_does_not_replay(self):
        closed=asyncio.Event()
        class Waiting(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b': ping\n\n'
                await asyncio.Event().wait()
            async def aclose(self):closed.set()
        self.reply=lambda:httpx.Response(200,headers={'content-type':'text/event-stream'},stream=Waiting())
        with patch.object(main_model,'FIRST_SECONDS',.1):
            with self.assertRaises(TimeoutError):await self.read()
        self.assertTrue(closed.is_set())
        self.assertEqual(len(self.wires),1)
        self.assertGreater(main_model.retry_seconds(self.provider),0)

    async def test_progress_then_idle_and_external_cancellation(self):
        entered=asyncio.Event()
        closed=asyncio.Event()
        class Waiting(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"id":"a","object":"chat.completion.chunk","model":"fixture","created":1,"choices":[{"index":0,"delta":{"role":"assistant","content":"part"}}]}\n\n'
                entered.set()
                await asyncio.Event().wait()
            async def aclose(self):closed.set()
        self.reply=lambda:httpx.Response(200,headers={'content-type':'text/event-stream'},stream=Waiting())
        with patch.object(main_model,'IDLE_SECONDS',.1):
            with self.assertRaises(TimeoutError):await asyncio.wait_for(self.read(),3)
        self.assertTrue(closed.is_set())
        self.assertEqual(main_model.availability(self.provider).failures,1)
        entered.clear();closed.clear()
        task=asyncio.create_task(self.read())
        await asyncio.wait_for(entered.wait(),3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(closed.is_set())
        self.assertEqual(main_model.availability(self.provider).failures,1)
        self.assertEqual(len(self.wires),2)

    async def test_replaced_owner_cannot_retry_or_publish_late_result(self):
        for reply in (self.stream,lambda:httpx.Response(400,json={'error':{'param':'stream'}})):
            self.current=True
            def respond():
                self.current=False
                return reply()
            self.reply=respond
            with self.assertRaises(asyncio.CancelledError):await self.read()
        self.assertEqual(len(self.wires),2)
        self.assertTrue(main_model.availability(self.provider).streaming)
        self.assertEqual(main_model.retry_seconds(self.provider),0)

    def test_local_rejection_is_not_a_model_outage(self):
        from openai import APIConnectionError
        error=APIConnectionError(request=httpx.Request('POST','https://fixture.invalid/'))
        error.__cause__=ValueError('local request refused')
        self.assertFalse(main_model.service_failure(error))
        error.__cause__=httpx.ReadTimeout('fixture')
        self.assertTrue(main_model.service_failure(error))

    def test_per_member_backoff_and_late_results(self):
        state=main_model.availability(self.provider)
        with patch.object(main_model.time,'monotonic',return_value=100):
            for delay in (300,900,1800,3600,3600):
                state.settle(state.begin(),False)
                self.assertEqual(main_model.retry_seconds(self.provider),delay)
            self.assertEqual(main_model.retry_seconds(NS()),0)
            old=state.begin()
            state.settle(state.begin(),True)
            state.settle(old,False)
            self.assertEqual(main_model.retry_seconds(self.provider),0)

if __name__=='__main__':unittest.main()
