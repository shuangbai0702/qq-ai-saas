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

    async def check_failure(self,mode,category):
        from summary_fallback import LOSSY_FALLBACK_ENABLED
        self.assertFalse(LOSSY_FALLBACK_ENABLED)
        self.assertFalse(self.store.reflection.operational_health()['lossyFallbackEnabled'])
        self.populate(30);before=self.snapshot();self.mode=mode
        result=await self.execute();db=self.store.db;r=self.store.reflection
        self.assertFalse(result['ok']);self.assertEqual(result['failure']['category'],category)
        self.assertTrue(result['failure']['historyRetained']);self.assertFalse(result['failure']['lossyFallbackEnabled'])
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],0)
        self.assertEqual(len(self.requests),2)
        self.assertFalse(r.retry());self.assertEqual(len(self.requests),2)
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
        self.assertEqual(self.requests[0]['messages'],self.requests[1]['messages'])

    async def test_complete_malformed_output_is_format_failure_without_retirement(self):
        result=await self.check_failure('invalid_json','format')
        self.assertEqual(result['failure']['validation']['code'],'invalid_summary_json')
        self.assertEqual(len(result['failure']['validationErrors']),2)

    async def test_expired_batch_deadline_still_recovers_without_losing_history(self):
        await self.check_failure('network_error','upstream')
        db=self.store.db;r=self.store.reflection
        db.execute("UPDATE memory_reflection_retry SET next_at=0,deadline=1 WHERE scope='bot_shared'");db.commit()
        self.mode='stop';self.assertTrue(r.retry());await r.task
        self.assertEqual(len(self.requests),3)
        self.assertEqual(db.execute('SELECT round_count,state FROM memory_reconstruction_checkpoints').fetchall(),[(30,'consumed')])
        self.assertEqual(db.execute("SELECT count(*) FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()[0],0)
        self.assertNotIn('lastSummaryFailure',self.metrics)
        self.assertNotIn('lastFailure',r.health_snapshot('bot_shared'))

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


if __name__=='__main__':unittest.main()
