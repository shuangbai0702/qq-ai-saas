"""Paused lossy policy, real SDK failures and unchanged durable history."""
import asyncio,contextvars,copy,json,sqlite3,sys,time,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1]/'adapters/astrbot')]
import compression_catchup_20261113_test as fixture
from summary_response import SummaryValidationError,SummaryPersistenceError,summary_failure


class PausedCheckpoint(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.Catchup.asyncSetUp
    asyncTearDown=fixture.Catchup.asyncTearDown
    populate=fixture.Catchup.populate

    def snapshot(self):
        db=self.store.db
        tables=('fishbot_readonly_journals','fishbot_readonly_journal_blobs','memory_rounds',
                'memory_round_material','memory_pending','memory_summaries','memory_core_notes',
                'facts','relationships','memory_agreements','pipeline_action_effects')
        existing={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {table:db.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() for table in tables if table in existing}

    async def execute(self):
        r=self.store.reflection
        r.binding=(self.cfg,self.provider,lambda:True,self.metrics,contextvars.ContextVar('paused_checkpoint',default=None))
        async def no_sdk_retry(provider,error,*args,**kwargs):raise error
        with patch.object(type(self.provider),'_handle_api_error',no_sdk_retry):
            self.assertTrue(r.retry());result=await r.task
        return result

    async def check_failure(self,mode,category,expected_requests=None):
        from summary_fallback import LOSSY_FALLBACK_ENABLED
        self.assertFalse(LOSSY_FALLBACK_ENABLED)
        self.assertFalse(self.store.reflection.operational_health()['lossyFallbackEnabled'])
        self.populate(30);before=self.snapshot();self.mode=mode
        result=await self.execute();db=self.store.db;r=self.store.reflection
        self.assertFalse(result['ok']);self.assertEqual(result['failure']['category'],category)
        self.assertTrue(result['failure']['historyRetained']);self.assertFalse(result['failure']['lossyFallbackEnabled'])
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],0)
        if expected_requests is None:expected_requests=4 if mode=='network_error' else 2
        self.assertEqual(len(self.requests),expected_requests)
        self.assertFalse(r.retry());self.assertEqual(len(self.requests),expected_requests)
        retry=db.execute("SELECT next_at,deadline FROM memory_reflection_retry WHERE scope='bot_shared'").fetchone()
        self.assertGreater(retry[0],time.time()+50);self.assertIsNotNone(retry[1])
        issue=json.loads(db.execute("SELECT detail FROM memory_checkpoint_issues WHERE kind='failure_summary' AND status='open'").fetchone()[0])
        self.assertEqual(issue['category'],category)
        audit=json.loads(db.execute('SELECT counts FROM memory_operation_audits ORDER BY created DESC LIMIT 1').fetchone()[0])
        self.assertEqual(audit['failure']['category'],category)
        self.assertEqual(self.metrics['lastSummaryFailure']['category'],category)
        self.assertEqual(r.health_snapshot('bot_shared')['lastFailure']['category'],category)
        return result

    async def test_upstream_http_failure_keeps_journal_and_reports_status(self):
        result=await self.check_failure('network_error','upstream')
        self.assertEqual(result['failure']['httpStatus'],503)
        self.assertEqual(self.requests[0]['messages'],self.requests[3]['messages'])

    async def test_complete_malformed_output_is_format_failure_without_retirement(self):
        result=await self.check_failure('invalid_json','format')
        self.assertEqual(result['failure']['validation']['code'],'invalid_summary_json')
        self.assertEqual(len(result['failure']['validationErrors']),2)

    async def test_next_dialogue_recovers_even_after_expired_batch_deadline(self):
        await self.check_failure('network_error','upstream')
        db=self.store.db;r=self.store.reflection
        db.execute("UPDATE memory_reflection_retry SET next_at=0,deadline=1 WHERE scope='bot_shared'");db.commit()
        self.assertFalse(r.retry())
        with db:self.assertTrue(r.resume_on_dialogue('bot_shared'))
        self.mode='stop';self.assertTrue(r.retry());await r.task
        self.assertEqual(len(self.requests),5)
        self.assertEqual(db.execute('SELECT round_count,state FROM memory_reconstruction_checkpoints').fetchall(),[(30,'consumed')])
        self.assertEqual(db.execute("SELECT count(*) FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()[0],0)
        self.assertNotIn('lastSummaryFailure',self.metrics)
        self.assertNotIn('lastFailure',r.health_snapshot('bot_shared'))

    async def test_failed_checkpoint_waits_for_real_dialogue_across_restart(self):
        await self.check_failure('network_error','upstream')
        db=self.store.db;r=self.store.reflection
        db.execute("UPDATE memory_reflection_retry SET next_at=0");db.commit()
        from memory_reflection import Reflection
        reopened=Reflection(db);reopened.binding=r.binding;reopened.checkpoint_callback=r.checkpoint_callback
        self.store.reflection=reopened
        try:
            self.assertFalse(reopened.retry())
            self.assertEqual(len(self.requests),4)
            self.assertEqual(db.execute('SELECT waiting_for_dialogue FROM memory_reflection_retry').fetchone(),(1,))
            with db:
                self.assertFalse(reopened.resume_on_dialogue('group:99999'))
                self.assertTrue(reopened.resume_on_dialogue('bot_shared'))
                self.assertFalse(reopened.resume_on_dialogue('bot_shared'))
            self.mode='stop';self.assertTrue(reopened.retry());await reopened.task
            self.assertEqual(len(self.requests),5)
            self.assertEqual(db.execute('SELECT state FROM memory_reconstruction_checkpoints').fetchall(),[('consumed',)])
        finally:
            reopened.close();self.store.reflection=r

    async def test_three_dialogue_batches_report_administrator_then_success_clears_alert(self):
        from qq_diagnostics import failure_notice
        self.populate(30);before=self.snapshot();self.mode='invalid_json'
        r=self.store.reflection;db=self.store.db
        for attempt in range(1,4):
            calls_before=len(self.requests)
            if attempt>1:
                with db:self.assertTrue(r.resume_on_dialogue('bot_shared'))
            result=await self.execute()
            self.assertFalse(result['ok'])
            self.assertEqual(result['failure']['administratorRequired'],attempt>=3)
            self.assertEqual(result['failure']['attempts'],attempt)
            self.assertEqual(self.snapshot(),before)
            self.assertFalse(r.retry())
            self.assertGreaterEqual(len(self.requests)-calls_before,1)
            self.assertLessEqual(len(self.requests)-calls_before,2)
        failure=r.dialogue_failure('bot_shared')
        self.assertEqual(failure['category'],'format')
        notice=failure_notice('CompressionAdministratorRequired',failure_category=failure['category'],reference='private-event-secret')
        self.assertIn('请联系管理员',notice);self.assertIn('模型返回格式错误',notice)
        self.assertIn('未执行有损回退',notice);self.assertNotIn('private-event-secret',notice)
        from native_ingress_retention_20261111_test import extract
        from provider_wire_hooks import CompressionAdministratorRequired
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def phase(*args):yield
        async def enter(store,event,foreground):
            await store.model_writer.acquire();return store.model_writer
        extra={'_hosted_pipeline':NS(source='message',scope='private:12345678',request_prepared=False)}
        event=NS(get_extra=extra.get,set_extra=lambda k,v:extra.update({k:v}))
        self.store.shared_context=True
        prepare=extract(Path('adapters/astrbot/provider_wire_hooks.py'),'prepare_foreground_turn',
            {'preparation_phase':phase,'writer_enter':enter,'CompressionAdministratorRequired':CompressionAdministratorRequired})
        with self.assertRaises(CompressionAdministratorRequired):await prepare(event,self.store,True)
        self.assertIsNone(self.store.model_writer.owner)
        self.assertEqual(extra['_hosted_compression_failure'],'format')
        failed_calls=len(self.requests)
        with db:r.resume_on_dialogue('bot_shared')
        self.mode='stop';await self.execute()
        self.assertIsNone(r.dialogue_failure('bot_shared'))
        self.assertEqual(len(self.requests),failed_calls+1)
        self.assertEqual(db.execute('SELECT round_count,state FROM memory_reconstruction_checkpoints').fetchall(),[(30,'consumed')])

    async def test_local_material_error_does_not_masquerade_as_upstream(self):
        self.populate(30);before=self.snapshot()
        with patch.object(self.store.reflection,'_build_summary_request',side_effect=OSError('local private path')):
            result=await self.execute()
        self.assertEqual(result['failure']['category'],'internal')
        self.assertEqual(result['failure']['phase'],'prepare');self.assertEqual(self.requests,[])
        self.assertEqual(self.snapshot(),before);self.assertNotIn('private',json.dumps(result))

    async def test_direct_late_fallback_cannot_bypass_pause(self):
        self.populate(30);before=self.snapshot()
        with self.assertRaisesRegex(RuntimeError,'semantic_summary_lossy_fallback_disabled'):
            await self.store.reflection._degraded_checkpoint(None,None,None,None,None,None,None,None,None,None,None)
        self.assertEqual(self.snapshot(),before)

    async def test_pending_dialogue_yields_stalled_read_without_losing_history(self):
        self.populate(30);before=self.snapshot();entered=asyncio.Event();calls=[]
        async def stream(**request):
            calls.append('stream')
            try:
                entered.set();await asyncio.Event().wait()
                yield NS(is_chunk=False)
            finally:calls.append('closed')
        st=self.store;r=st.reflection
        r.binding=(self.cfg,NS(text_chat_stream=stream),lambda:True,self.metrics,contextvars.ContextVar('idle',default=None))
        with patch('summary_response.DIALOGUE_IDLE_SECONDS',0):
            self.assertTrue(r.retry());await asyncio.wait_for(entered.wait(),2)
            with st.db:st.db.execute("INSERT INTO pipeline_work_inputs(scope,event,status,addressed_self) VALUES('group:12345','a','pending',0)")
            st.notify_waiting_dialogue();self.assertFalse(r.summary_reads.waiting)
            with st.db:st.db.execute("INSERT INTO pipeline_work_inputs(scope,event,status,created) VALUES('private:12345','b','pending',?)",(time.time(),))
            st.notify_waiting_dialogue()
            result=await asyncio.wait_for(r.task,2)
        self.assertEqual(result['failure']['code'],'summary_dialogue_idle')
        self.assertEqual(calls,['stream','closed']);self.assertEqual(self.snapshot(),before)
        self.assertFalse(r.summary_reads.waiting);self.assertFalse(st.compression_active)
        self.assertIsNone(st.model_writer.owner);self.assertFalse(r.retry())
        self.assertEqual(st.db.execute("SELECT count(*) FROM pipeline_work_inputs WHERE status='pending' AND event IN ('a','b')").fetchone()[0],2)
        with st.db:self.assertTrue(r.resume_on_dialogue('bot_shared'))
        self.assertFalse(r.retry(),'a new input must not trap the older waiting prefix again')
        with st.db:st.db.execute("UPDATE pipeline_work_inputs SET status='settled' WHERE event='b'")
        self.mode='stop'
        result=await self.execute()
        self.assertEqual(st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
        self.assertEqual(len(self.requests),1)

    async def test_model_has_no_total_deadline_and_owned_cancel_releases_history(self):
        self.populate(30);before=self.snapshot();calls=[];closed=[];entered=asyncio.Event()
        async def stream(**request):
            calls.append('stream')
            try:
                entered.set();await asyncio.Event().wait()
                yield NS(is_chunk=False)
            finally:closed.append(True)
        async def chat(**request):
            calls.append('retry');raise AssertionError('Cancellation must not start a retry')
        r=self.store.reflection
        r.binding=(self.cfg,NS(text_chat_stream=stream,text_chat=chat),lambda:True,self.metrics,contextvars.ContextVar('phase_deadline',default=None))
        timeout=asyncio.timeout
        with patch('memory_reflection.asyncio.timeout',wraps=timeout) as deadline:
            self.assertTrue(r.retry());await asyncio.wait_for(entered.wait(),2)
            self.assertIsNone(deadline.call_args.args[0]);self.assertFalse(r.task.done())
            r.task.cancel()
            with self.assertRaises(asyncio.CancelledError):await r.task
        self.assertEqual(calls,['stream']);self.assertEqual(closed,[True])
        self.assertEqual(self.snapshot(),before);self.assertIsNone(self.store.model_writer.owner)
        self.assertFalse(self.store.compression_active)


class FailureAttribution(unittest.TestCase):
    def test_transport_validation_and_local_failures_are_kept_separate(self):
        import httpx
        from openai import InternalServerError
        request=httpx.Request('POST','https://fixture.invalid/private?key=secret')
        error=InternalServerError('private body',response=httpx.Response(524,request=request),body=None)
        failure=summary_failure(error,'request')
        self.assertEqual((failure['category'],failure['httpStatus']),('upstream',524))
        self.assertNotIn('private',json.dumps(failure));self.assertNotIn('secret',json.dumps(failure))
        cases=[(SummaryValidationError('invalid_summary_json',stage='json'),'format'),
               (SummaryValidationError('summary_output_truncated_material_retained',stage='transport'),'upstream'),
               (RuntimeError('incomplete_model_stream'),'upstream'),
               (TimeoutError(),'timeout'),
               (RuntimeError('private provider failure'),'unknown'),
               (SummaryPersistenceError('summary_response_persistence_failed'),'internal'),
               (sqlite3.OperationalError('private database'),'internal')]
        for error,category in cases:
            with self.subTest(error=type(error).__name__):self.assertEqual(summary_failure(error,'request')['category'],category)


class SummaryTransport(unittest.IsolatedAsyncioTestCase):
    async def test_only_meaningful_hosted_chunks_renew_the_waiting_read(self):
        import inspect
        import model_cache
        from provider_wire_hooks import install_provider_hooks
        from summary_response import SummaryReads,summary_model_output,DIALOGUE_IDLE_SECONDS
        reads=SummaryReads()
        reads.dialogue_waiting()
        loop=asyncio.get_running_loop()
        deadlines=[]
        class Provider:
            provider_config={}
            _prepare_chat_payload=_resolve_image_part=_apply_provider_specific_request_overrides=None
            text_chat=None
            async def text_chat_stream(self,**kwargs):
                for reasoning,body in [('thinking',''),('','data'),('','')]:
                    early=loop.time()+10
                    reads.timer.reschedule(early)
                    yield NS(is_chunk=True,reasoning_content=reasoning,completion_text=body)
                    deadlines.append(reads.timer.when()-early)
                yield NS(is_chunk=False,completion_text='{"summary":"done"}',
                         raw_completion={'choices':[{'message':{},'finish_reason':'stop'}]})
        install_provider_hooks(Provider,contextvars.ContextVar('event',default=None),{},{},{},
            setting=lambda e:None,current=lambda e:True,delivery_current=lambda e:True,provider_for=lambda _:None,
            inject=lambda f,o,a,k:inspect.signature(f).bind(o,*a,**k))
        provider=Provider()
        with model_cache.auxiliary_scope(provider,'small_summary') as owner:
            result=await summary_model_output(provider,{},lambda:True,{},1500,reads=reads)
            self.assertNotIn('streamProgress',owner)
        self.assertEqual(result[2],'done')
        self.assertEqual(DIALOGUE_IDLE_SECONDS,180)
        self.assertTrue(all(delta>=170 for delta in deadlines[:2]))
        self.assertEqual(deadlines[2],0)
        self.assertIsNone(reads.timer)

    async def test_only_successful_summary_event_streams_get_the_larger_wire_budget(self):
        import httpx
        from model_egress import response_byte_limit,LimitedStream,MAX_RESPONSE_BYTES,SUMMARY_SSE_BYTES
        wire={'attempt':{'phase':'small_summary'}}
        sse=httpx.Response(200,headers={'content-type':'text/event-stream; charset=utf-8'})
        self.assertEqual(response_byte_limit(wire,sse),SUMMARY_SSE_BYTES)
        self.assertEqual(response_byte_limit(wire,httpx.Response(200,json={})),MAX_RESPONSE_BYTES)
        self.assertEqual(response_byte_limit({'attempt':{'phase':'foreground'}},sse),MAX_RESPONSE_BYTES)
        self.assertEqual(response_byte_limit(wire,httpx.Response(500,headers=sse.headers)),MAX_RESPONSE_BYTES)
        chunk=bytes(MAX_RESPONSE_BYTES)
        async def upstream():
            for _ in range(17):yield chunk
        stream=LimitedStream(upstream(),limit=SUMMARY_SSE_BYTES)
        count=0
        with self.assertRaises(httpx.ReadError):
            async for block in stream:count+=len(block)
        self.assertEqual(count,SUMMARY_SSE_BYTES)
        self.assertTrue(stream.closed)

    async def test_sse_wire_nonstandard_reasoning_renews_timer_but_keepalive_does_not(self):
        import model_cache
        from model_egress import LimitedStream
        from summary_response import SummaryReads
        reads=SummaryReads()
        reads.dialogue_waiting()
        provider=NS(provider_config={'api_base':'https://token.sensenova.cn/v1','model':'sensenova-6.9-flash'})
        loop=asyncio.get_running_loop()
        chunks=[
            b': keep-alive\n\n',
            b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n',
            b'data: {"choices":[{"delta":{"reasoning":"step 1"}}]}\n\n',
            b'data: {"choices":[{"delta":{"thinking":"step 2"}}]}\n\n',
            b'data: [DONE]\n\n',
        ]
        class ByteStream:
            async def __aiter__(self):
                for c in chunks:yield c
            async def aclose(self):pass
        with model_cache.auxiliary_scope(provider,'small_summary') as owner:
            token=model_cache.begin_attempt(None,provider)
            try:
                attempt=model_cache._attempt.get()
                wire={'attempt':attempt,'ended':False,'index':1,'started':time.monotonic()}
                deltas=[]
                with model_cache.summary_stream_progress(provider,reads.progress):
                    async with asyncio.timeout(None) as timer:
                        reads.timer=timer
                        stream=LimitedStream(ByteStream(),wire,200,1024*1024,sse_summary=True)
                        it=stream.__aiter__()
                        for _ in range(len(chunks)):
                            early=loop.time()+10
                            timer.reschedule(early)
                            await it.__anext__()
                            deltas.append(timer.when()-early)
                        reads.timer=None
                self.assertEqual(attempt['streamWireChunks'],len(chunks))
                self.assertGreater(attempt['streamWireBytes'],0)
                self.assertEqual(attempt['wireDeltaEvents'],2)
                self.assertEqual(deltas[0],0)
                self.assertEqual(deltas[1],0)
                self.assertGreaterEqual(deltas[2],170)
                self.assertGreaterEqual(deltas[3],170)
                self.assertEqual(deltas[4],0)
            finally:
                model_cache.reset_attempt(token)

    async def test_provider_switch_clears_stale_admin_required_retry_state(self):
        import tempfile
        from pathlib import Path
        from behavior_store import BehaviorStore
        with tempfile.TemporaryDirectory() as tmp:
            store=BehaviorStore(str(Path(tmp)/'behavior.sqlite'))
            try:
                r=store.reflection
                p_old=NS(provider_config={'api_base':'https://old.example/v1','model':'glm-5.3-flash'})
                p_new=NS(provider_config={'api_base':'https://token.sensenova.cn/v1','model':'sensenova-6.9-flash'})
                fp_old=r._provider_fingerprint(p_old)
                with store.db:
                    store.db.execute("INSERT INTO memory_reflection_retry(scope,attempts,next_at,waiting_for_dialogue) VALUES('bot_shared',3,9999999999,1)")
                    r.checkpoint_issue('bot_shared',0,'failure_summary',{'category':'upstream','attempts':3,'administratorRequired':True,'providerFingerprint':fp_old})
                self.assertIsNotNone(r.dialogue_failure('bot_shared'))
                # Staying on the same model keeps the pause intact.
                r._reset_retry_on_provider_change(p_old)
                self.assertIsNotNone(r.dialogue_failure('bot_shared'))
                # Switching to a different model clears the old model's pause and backoff.
                r._reset_retry_on_provider_change(p_new)
                self.assertIsNone(r.dialogue_failure('bot_shared'))
                row=store.db.execute("SELECT attempts,next_at,waiting_for_dialogue FROM memory_reflection_retry WHERE scope='bot_shared'").fetchone()
                self.assertEqual(row,(0,0,0))
            finally:
                store.close()

    async def test_sse_stream_length_truncation_is_classified_and_triggers_concise_retry(self):
        import inspect
        import model_cache
        from model_egress import LimitedStream
        from provider_wire_hooks import install_provider_hooks
        from summary_response import summary_model_output,SummaryValidationError,summary_failure
        prompts=[]
        class ByteStream:
            def __init__(self,chunks):self._chunks=chunks
            async def __aiter__(self):
                for c in self._chunks:yield c
            async def aclose(self):pass
        class Provider:
            provider_config={'api_base':'https://api.deepseek.com/v1','model':'deepseek-flash'}
            _prepare_chat_payload=_resolve_image_part=_apply_provider_specific_request_overrides=None
            text_chat=None
            async def text_chat_stream(self,**kwargs):
                prompts.append(kwargs.get('system_prompt',''))
                attempt=model_cache._attempt.get()
                wire={'attempt':attempt,'ended':False,'index':1,'started':time.monotonic()}
                if len(prompts)==1:
                    # Simulate AstrBot swallowing LengthFinishReasonError on finish_reason=length
                    chunks=[
                        b'data: {"choices":[{"delta":{"reasoning_content":"very long thought"}}]}\n\n',
                        b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n',
                        b'data: [DONE]\n\n',
                    ]
                    async for _ in LimitedStream(ByteStream(chunks),wire,200,1024*1024,sse_summary=True):pass
                    yield NS(is_chunk=True,reasoning_content='very long thought',completion_text='')
                    return
                yield NS(is_chunk=False,completion_text='{"summary":"concise ok"}',
                         raw_completion={'choices':[{'message':{'content':'{"summary":"concise ok"}'},'finish_reason':'stop'}]})
        install_provider_hooks(Provider,contextvars.ContextVar('event',default=None),{},{},{},
            setting=lambda e:None,current=lambda e:True,delivery_current=lambda e:True,provider_for=lambda _:None,
            inject=lambda f,o,a,k:inspect.signature(f).bind(o,*a,**k))
        provider=Provider();metrics={}
        with model_cache.auxiliary_scope(provider,'small_summary'):
            _,data,text=await summary_model_output(provider,{'prompt':'{}'},lambda:True,metrics,1500)
        self.assertEqual(text,'concise ok')
        self.assertEqual(len(prompts),2)
        self.assertIn('大幅精简内部思考',prompts[1])
        self.assertEqual(metrics['summaryValidationErrors'][0]['code'],'summary_output_truncated_material_retained')
        err=SummaryValidationError('summary_output_truncated_material_retained','$.finish_reason','transport')
        self.assertEqual(summary_failure(err,'request')['label'],'上游响应未完整结束')


if __name__=='__main__':unittest.main()
