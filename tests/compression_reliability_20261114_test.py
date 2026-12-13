"""Finite admission and local checkpoint recovery; no paid model or QQ calls."""
import asyncio,contextvars,copy,sys,unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace as NS
sys.path[:0]=[str(Path(__file__).resolve().parent)]
import semantic_runtime_test as fixture
from semantic_runtime import finish_semantic_batches


class Reliability(unittest.IsolatedAsyncioTestCase):
    setUp=fixture.RuntimeTests.setUp
    tearDown=fixture.RuntimeTests.tearDown

    async def test_drain_deadline_cancels_original_owner_without_replaying_unknown_effect(self):
        st=self.st;entered=asyncio.Event();canceled=[]
        st.db.execute("INSERT INTO pipeline_action_effects VALUES('prior-work',1,'send_private_msg','12345678','unknown','original unknown receipt',1)");st.db.commit()
        before=st.db.execute('SELECT * FROM pipeline_action_effects').fetchall()
        async def foreground():
            st.execution_tasks.add(asyncio.current_task());st.active+=1
            await st.model_writer.acquire();entered.set()
            try:await asyncio.Event().wait()
            except asyncio.CancelledError:canceled.append(True);raise
            finally:
                st.model_writer.release();st.active-=1;st.execution_tasks.discard(asyncio.current_task());st.slot_changed.set()
        task=asyncio.create_task(foreground());await entered.wait()
        with patch('memory_policy.COMPRESSION_DRAIN_SECONDS',.02):
            async with st.compression_admission():
                self.assertTrue(st.compression_active)
                self.assertIs(st.model_writer.owner,asyncio.current_task())
        await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(canceled,[True]);self.assertEqual(st.db.execute('SELECT * FROM pipeline_action_effects').fetchall(),before)
        self.assertIsNone(st.model_writer.owner)
        self.assertIsNotNone(st.db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE kind='compression_drain_deadline'").fetchone())

    async def test_finite_ingress_prefix_drains_while_later_inputs_wait(self):
        st=self.st;db=st.db;st.active=1
        db.execute("INSERT INTO pipeline_work_inputs(scope,event,status) VALUES('private:12345678','accepted','queued')");db.commit()
        entered=asyncio.Event();release=asyncio.Event()
        async def compress():
            async with st.compression_admission():entered.set();await release.wait()
        task=asyncio.create_task(compress());await asyncio.sleep(0)
        for i in range(50):db.execute("INSERT INTO pipeline_work_inputs(scope,event,status) VALUES('private:12345678',?,'pending')",('later-'+str(i),))
        db.commit()
        waiter=asyncio.create_task(st.wait_compression());await asyncio.sleep(0)
        self.assertFalse(entered.is_set());self.assertFalse(waiter.done())
        st.active=0
        db.execute("UPDATE pipeline_work_inputs SET status='settled' WHERE event='accepted'");db.commit();st.slot_changed.set()
        await asyncio.wait_for(entered.wait(),2)
        self.assertFalse(waiter.done())
        self.assertEqual(db.execute("SELECT count(*) FROM pipeline_work_inputs WHERE status='pending'").fetchone()[0],50)
        release.set();await task;await waiter
        self.assertIsNone(st.compression_boundary);self.assertIsNone(st.model_writer.owner)

    async def test_cancel_during_drain_restores_admission(self):
        st=self.st;st.active=1
        async def compress():
            async with st.compression_admission():self.fail('not idle')
        task=asyncio.create_task(compress());await asyncio.sleep(0)
        self.assertIsNotNone(st.compression_boundary)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertIsNone(st.compression_boundary);self.assertFalse(st.compression_active)
        st.active=0

    async def test_cancel_during_internal_receipt_lookup_settles_original_owner(self):
        from autonomous_runtime import AutonomousRuntime
        st=self.st;effects=[{'id':'confirmed-operation','status':'confirmed'},{'id':'unknown-operation','status':'unknown'}]
        for unloaded in (False,True):
            with self.subTest(unloaded=unloaded):
                settings={'expectedUin':'12345678','config':{'proactive':True}}
                runtime=AutonomousRuntime.__new__(AutonomousRuntime)
                runtime.settings={'member':settings};runtime.store=lambda *_:st
                runtime.valid=lambda *_:True;runtime.provider=lambda *_:object()
                runtime.running={};runtime.policies={};runtime.metrics={}
                runtime.prepare_context=lambda *_:[];runtime.task_tools=lambda *_:None
                extras={};event=NS(set_extra=lambda k,v:extras.__setitem__(k,v),get_extra=lambda k,d=None:extras.get(k,d))
                runtime.make_event=lambda *_:event
                bound=[];finished=[];work=NS(stage=lambda *_:None)
                def bind(*_):bound.append(True);return work
                pipeline=NS(handoff_current=lambda *_:True,bind_internal=bind,
                    internal_result=lambda *_:{'effects':copy.deepcopy(effects),'result':None} if bound else None,
                    finish_internal=lambda _,feedback,*args:finished.append(copy.deepcopy(feedback)),finish=lambda *_:None)
                async def invoke(*args,**kwargs):
                    return {'status':'completed','reason':'complete','text':'finished','usage':{},'evidence':[]}
                runtime.invoke=invoke
                reporting=asyncio.Event()
                async def lookup(*_):reporting.set();await asyncio.Event().wait()
                with patch.object(st,'pipeline',pipeline),patch('activity_context.scope_for',return_value=fixture.SCOPE),patch('external_action_budget.effects',side_effect=lookup):
                    action={'kind':'research','objective':'check receipts','autonomousMoment':True}
                    task=asyncio.create_task(runtime.execute('member',{'work':{'id':'original-action'},'action':action}))
                    await asyncio.wait_for(reporting.wait(),2)
                    if unloaded:runtime.settings={'member':{'replacement':True}}
                    task.cancel('compression_drain_deadline')
                    feedback=await asyncio.wait_for(task,2)
                self.assertEqual(feedback['status'],'partial');self.assertEqual(feedback['effects'],effects)
                self.assertEqual(feedback['stopReason'],'member_unloaded' if unloaded else 'task_canceled')
                self.assertEqual(finished,[feedback]);self.assertEqual(st.execution_tasks,set())
                if unloaded:self.assertEqual(runtime.metrics,{})

    async def test_later_sdk_notice_waits_outside_draining_ingress(self):
        # Execute the real installed wrapper with its closure dependencies;
        # no QQ transport, model or replacement admission implementation.
        import ast,bot_pipeline
        st=self.st;st.active=1;lease=object();extra={}
        event=NS(get_platform_id=lambda:'member',get_group_id=lambda:'',
            get_sender_id=lambda:'12345678',get_extra=lambda k,d=None:extra.get(k,d),
            message_obj=NS(message_id='sdk-notice'))
        entered=asyncio.Event();release=asyncio.Event();executed=[]
        async def compress():
            async with st.compression_admission():entered.set();await release.wait()
        async def execute(_,event):executed.append(event)
        tree=ast.parse((Path(__file__).resolve().parents[1]/'adapters/astrbot/behavior.py').read_text(encoding='utf-8'))
        node=next(n for n in ast.walk(tree)if isinstance(n,ast.AsyncFunctionDef)and n.name=='guarded_execute')
        namespace={'setting':lambda e:lease,'current':lambda e:True,'store':lambda *args:st,
            'stores':{'member':st},'settings':{'member':lease},'care':NS(stamp=lambda root:st.slot_changed.set()),
            'execute':execute,'asyncio':asyncio,'bot_pipeline':bot_pipeline,'metrics':{}}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),'behavior.py','exec'),namespace)
        comp=asyncio.create_task(compress());await asyncio.sleep(0)
        notice=asyncio.create_task(namespace['guarded_execute'](None,event));await asyncio.sleep(0)
        self.assertEqual(st.ingress,0);self.assertFalse(notice.done())
        st.active=0;st.slot_changed.set()
        await asyncio.wait_for(entered.wait(),2)
        self.assertEqual(executed,[])
        release.set();await comp;await notice
        self.assertEqual(executed,[event]);self.assertEqual(st.ingress,0)

    async def test_local_reserved_crash_window_recovers_exact_checkpoint(self):
        r=self.st.reflection;db=self.st.db
        permit=r.reserve_context_reconstruction(fixture.SCOPE,'semantic-retire:dead-process',checkpoint_id=1)
        self.assertEqual(db.execute('SELECT state FROM memory_reconstruction_checkpoints').fetchone()[0],'reserved')
        # Reopen durable Journal, as a fresh owner does after process death.
        from readonly_journal import ReadonlyJournal
        self.st.model_journals[fixture.SCOPE]=ReadonlyJournal(db,fixture.SCOPE)
        result=finish_semantic_batches(self.st,{},fixture.SCOPE)
        self.assertEqual(result['retired'],1,result)
        self.assertEqual(db.execute('SELECT state FROM memory_reconstruction_checkpoints').fetchone()[0],'consumed')
        self.assertEqual(finish_semantic_batches(self.st,{},fixture.SCOPE)['retired'],0)

    async def test_generic_possibly_submitted_reservation_is_not_refunded(self):
        r=self.st.reflection;db=self.st.db
        self.assertTrue(r.reserve_context_reconstruction(fixture.SCOPE,'foreground-may-have-submitted',checkpoint_id=1))
        before=copy.deepcopy(self.st.model_journals[fixture.SCOPE].last.wire)
        self.assertEqual(finish_semantic_batches(self.st,{},fixture.SCOPE)['pending'],1)
        self.assertEqual(db.execute('SELECT state FROM memory_reconstruction_checkpoints').fetchone()[0],'reserved')
        self.assertEqual(self.st.model_journals[fixture.SCOPE].last.wire,before)

    async def test_oversized_cognitive_projection_cannot_block_committed_retirement(self):
        from unittest.mock import patch
        import json
        before=copy.deepcopy(self.st.model_journals[fixture.SCOPE].last.wire)
        candidate={'memory_foundation':{'relations':[{'impression':'x'*1100000}]}}
        with patch('semantic_runtime._fresh_state',return_value=candidate):
            result=finish_semantic_batches(self.st,{},fixture.SCOPE)
        self.assertEqual(result['pending'],0);self.assertEqual(result['retired'],1)
        self.assertNotEqual(self.st.model_journals[fixture.SCOPE].last.wire,before)
        self.assertEqual(self.st.db.execute('SELECT state FROM memory_reconstruction_checkpoints').fetchone()[0],'consumed')
        self.assertEqual(self.st.db.execute('SELECT state FROM memory_semantic_batches').fetchone()[0],'retired')
        self.assertIn('x'*1100000,json.dumps(self.st.model_journals[fixture.SCOPE].last.wire))
        self.assertEqual(self.st.db.execute("SELECT count(*) FROM memory_checkpoint_issues WHERE kind='compression_degradation'").fetchone()[0],0)
        self.assertEqual(finish_semantic_batches(self.st,{},fixture.SCOPE)['retired'],0)

    async def test_queued_burst_waits_for_checkpoint_without_draining_more_rounds(self):
        st=self.st;db=st.db
        db.executemany("INSERT INTO pipeline_work_inputs(scope,event,status) VALUES('private:12345678',?,'queued')",[(str(i),) for i in range(50)]);db.commit()
        async with st.compression_admission():
            self.assertTrue(st.compression_active);self.assertFalse(st.conversation_pending())
            self.assertEqual(db.execute("SELECT count(*) FROM pipeline_work_inputs WHERE status='queued'").fetchone()[0],50)
        self.assertIsNone(st.model_writer.owner)

    async def test_cancel_while_acquiring_writer_does_not_release_another_task(self):
        st=self.st;await st.model_writer.acquire();owner=st.model_writer.owner
        async def compress():
            async with st.compression_admission():self.fail('Writer belongs to test task')
        task=asyncio.create_task(compress());await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertIs(st.model_writer.owner,owner)
        self.assertFalse(st.compression_active);self.assertIsNone(st.compression_boundary)
        st.model_writer.release()

    async def test_capacity_before_30_is_visible_without_fabricating_rounds(self):
        r=self.st.reflection;db=self.st.db
        # Another scope's committed checkpoint is not authority for this one.
        scope='private:87654321'
        detail=r.record_capacity_wait(scope,{'textChars':123})
        self.assertFalse(detail['automaticCheckpointAvailable'])
        self.assertEqual(detail['completedRounds'],0)
        self.assertEqual(db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
        self.assertEqual(db.execute("SELECT status FROM memory_checkpoint_issues WHERE scope=? AND kind='capacity_before_checkpoint'",(scope,)).fetchone()[0],'open')
        self.assertTrue(r.record_capacity_wait(fixture.SCOPE,{})['automaticCheckpointAvailable'])

    async def test_committed_retirement_needs_no_provider_or_memory_switch(self):
        r=self.st.reflection
        r.binding=({'memory':False,'memorySummary':False},NS(),lambda:True,{},contextvars.ContextVar('recovery',default=None))
        r.admission=self.st.compression_admission
        r.checkpoint_callback=lambda scope:finish_semantic_batches(self.st,{},scope)
        self.assertTrue(r.retry());await r.task
        self.assertEqual(self.st.db.execute('SELECT state FROM memory_semantic_batches').fetchone()[0],'retired')
        self.assertFalse(r.retry())

    async def test_local_failure_uses_persisted_backoff_without_model_spin(self):
        r=self.st.reflection;calls=[]
        r.binding=({'memory':False},NS(),lambda:True,{},contextvars.ContextVar('recovery',default=None))
        r.admission=self.st.compression_admission
        def fail(scope):calls.append(scope);raise ValueError('local failure')
        r.checkpoint_callback=fail
        self.assertTrue(r.retry());await r.task
        self.assertFalse(r.retry());self.assertEqual(len(calls),1)
        self.st.db.execute("UPDATE memory_reflection_retry SET next_at=0 WHERE scope='__retirement__'");self.st.db.commit()
        self.assertTrue(r.retry());await r.task;self.assertEqual(len(calls),2)

    async def test_admin_separates_proven_prior_media_issues_from_this_checkpoint(self):
        from compression_admin import refresh_completion
        import semantic_media
        db=self.st.db
        semantic_media.initialize(db)
        db.execute("UPDATE memory_reconstruction_checkpoints SET state='consumed',scope='bot_shared'")
        db.execute("UPDATE memory_semantic_batches SET state='retired',scope='bot_shared'")
        db.execute("""INSERT INTO memory_reconstruction_checkpoints(scope,through_round_id,round_count,epoch,state,created)
                      VALUES('bot_shared',60,30,0,'consumed',2)""")
        db.execute("INSERT INTO memory_semantic_batches VALUES(2,'bot_shared','new','[]',2,'retired',2,2)")
        db.execute("INSERT INTO memory_semantic_purges VALUES(2,2,0)")
        db.execute("INSERT INTO semantic_media_protocol_issues VALUES('old','file','protocol_image_outside_bot_cache',1)")
        db.execute("INSERT INTO semantic_media_retired_events VALUES('old',1)")
        job={'state':'pending_cleanup','result':{'ok':True,'checkpointId':2}}
        refresh_completion(self.st,job);self.assertEqual(job['state'],'pending_cleanup')
        db.execute("INSERT INTO memory_semantic_purges VALUES(1,1,0)")
        prior={'state':'pending_cleanup','result':{'ok':True,'checkpointId':1}}
        refresh_completion(self.st,prior);self.assertEqual(prior['state'],'pending_cleanup')
        refresh_completion(self.st,job);self.assertEqual(job['state'],'completed')
        self.assertEqual(job['priorBatchMediaIssues'],1)
        self.assertEqual(db.execute('SELECT count(*) FROM semantic_media_protocol_issues').fetchone()[0],1)

    async def test_admin_requires_retirement_and_media_cleanup_proof(self):
        from compression_admin import refresh_completion
        db=self.st.db
        db.execute("UPDATE memory_reconstruction_checkpoints SET scope='bot_shared'")
        db.execute("UPDATE memory_semantic_batches SET scope='bot_shared'");db.commit()
        job={'state':'pending_cleanup','result':{'ok':True,'checkpoint':{'id':1}}}
        refresh_completion(self.st,job);self.assertEqual(job['state'],'pending_cleanup')
        db.execute("UPDATE memory_reconstruction_checkpoints SET state='consumed'")
        db.execute("UPDATE memory_semantic_batches SET state='retired'")
        db.execute("INSERT OR REPLACE INTO memory_semantic_purges VALUES(1,1,0)");db.commit()
        import semantic_media
        semantic_media.initialize(db);db.commit()
        db.execute("INSERT INTO semantic_media_protocol_issues VALUES('ambiguous','unresolved-file','unresolved',0)");db.commit()
        refresh_completion(self.st,job);self.assertEqual(job['state'],'pending_cleanup')
        db.execute('DELETE FROM semantic_media_protocol_issues');db.commit()
        refresh_completion(self.st,job);self.assertEqual(job['state'],'completed')


if __name__=='__main__':unittest.main()
