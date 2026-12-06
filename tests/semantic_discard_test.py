"""Shared recovery at legal checkpoints; actual Provider wire and rollback."""
import contextvars,hashlib,json,sys,unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace as NS
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'adapters/astrbot'),str(ROOT/'references/astrbot'),str(ROOT/'tests')]
from context_protocol import event_message,model_json
import summary_material,semantic_batch,semantic_collection


from summary_stream_fixture import summary_provider,commit_journal
from semantic_runtime import finish_semantic_batches

class DiscardTests(unittest.IsolatedAsyncioTestCase):
    from semantic_provider_wire_test import SemanticProviderWire as Fixture
    asyncSetUp=Fixture.asyncSetUp
    asyncTearDown=Fixture.asyncTearDown

    def prepare(self,count=2):
        db=self.store.db;r=self.store.reflection;r.shared_context=True;r.checkpoint_callback=None
        wire=[{'role':'system','content':'immutable platform'}]
        for i in range(count):
            msg=event_message({'scope':'private:12345678','sender_id':'12345678','event_id':str(i),'at':100+i},'actual complete text')
            material=summary_material.snapshots([msg,{'role':'assistant','content':'sent'}],'bot_shared')
            wire.extend([msg,{'role':'assistant','content':'sent'}])
            r.record('bot_shared','12345678',material[0]['event'],'display','sent',now=100+i,materials=material)
        db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',('group:55555','87654321','lost','ACTUAL_REMAINING_FRAGMENT','',50))
        db.commit()
        commit_journal(self.store,'bot_shared',wire)
        r.binding=(self.cfg,self.provider,lambda:True,self.metrics,contextvars.ContextVar('discard_test',default=None))
        return r,db

    def blocked(self,db,event,status='blocked_recovery',scope='group:66666',at=40):
        value={'post_type':'message','message_type':'group','group_id':int(scope.split(':')[1]),
               'user_id':87654321,'message_id':event,'message':[{'type':'text','data':{'text':'BLOCKED_ORIGINAL_'+event}}]}
        raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))
        db.execute('INSERT INTO pipeline_work_inputs(scope,event,subject,payload,payload_sha,status,observed_at,created,identity) VALUES(?,?,?,?,?,?,?,?,?)',
                   (scope,event,'87654321',raw,hashlib.sha256(raw.encode()).hexdigest(),status,at,at,'{}'))

    async def test_blocked_originals_are_cleanup_only_without_replaying_unknown(self):
        r,db=self.prepare(30)
        self.blocked(db,'recovery');self.blocked(db,'unknown','blocked_unknown');self.blocked(db,'future',at=500)
        db.execute("INSERT INTO pipeline_events(scope,subject,event,at,source,stage,status,attempted,confirmed) VALUES('group:66666','87654321','unknown',40,'foreground','send','unknown',1,0)")
        db.commit();receipt=db.execute("SELECT * FROM pipeline_events WHERE event='unknown'").fetchall()
        self.assertTrue(r.retry());await r.task
        self.assertEqual(len(self.requests),1)
        wire=model_json(self.requests[0]['messages'])
        self.assertNotIn('BLOCKED_ORIGINAL_recovery',wire);self.assertNotIn('BLOCKED_ORIGINAL_unknown',wire)
        self.assertNotIn('BLOCKED_ORIGINAL_future',wire)
        self.assertEqual(db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone(),(30,))
        checkpoint=db.execute('SELECT checkpoint_id FROM memory_semantic_batches').fetchone()[0]
        self.assertIsNotNone(db.execute("SELECT payload FROM pipeline_work_inputs WHERE event='recovery'").fetchone()[0])
        self.assertEqual(finish_semantic_batches(self.store,{},'bot_shared')['pending'],0)
        self.assertEqual(db.execute("SELECT status,payload FROM pipeline_work_inputs WHERE event='recovery'").fetchone(),('settled_retired_observation',None))
        self.assertEqual(db.execute("SELECT status,payload FROM pipeline_work_inputs WHERE event='unknown'").fetchone(),('blocked_unknown',None))
        self.assertEqual(db.execute("SELECT * FROM pipeline_events WHERE event='unknown'").fetchall(),receipt)
        self.assertIsNotNone(db.execute("SELECT payload FROM pipeline_work_inputs WHERE event='future'").fetchone()[0])

    async def test_blocked_input_with_live_scope_owner_is_not_retirement_evidence(self):
        r,db=self.prepare(30);self.blocked(db,'live')
        db.execute("INSERT INTO pipeline_scope_work(scope,event) VALUES('group:66666','active-work')");db.commit()
        self.assertTrue(r.retry());await r.task
        self.assertEqual(len(self.requests),1);self.assertNotIn('BLOCKED_ORIGINAL_live',model_json(self.requests))
        self.assertIsNotNone(db.execute("SELECT payload FROM pipeline_work_inputs WHERE event='live'").fetchone()[0])

    async def test_unadopted_ambient_original_joins_checkpoint_and_deadline_fallback(self):
        from input_reconciliation import checkpoint_inputs
        from summary_fallback import context
        r,db=self.prepare(30)
        for event in ('ambient','directed','latest','effect','future'):
            self.blocked(db,event,'deferred',at=500 if event=='future' else 40)
        db.execute("UPDATE pipeline_work_inputs SET addressed_self=0 WHERE status='deferred'")
        db.execute("UPDATE pipeline_work_inputs SET addressed_self=1 WHERE event='directed'")
        db.execute("INSERT INTO autonomy_group_inbox VALUES('group:66666','latest','INBOX_KEEP',40,0)")
        db.execute("INSERT INTO pipeline_action_effects VALUES('effect',1,'test','group:66666','unknown','{}',40)")
        db.commit()
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual([row[1] for row in checkpoint_inputs(db,tables,129)],['ambient'])
        rows=db.execute("SELECT scope,subject,event,question,answer,at FROM memory_rounds WHERE scope='bot_shared' ORDER BY at").fetchall()
        fallback=context(db,'bot_shared',rows)
        self.assertIn(model_json(['group:66666','ambient']),[item['event'] for item in fallback['discarded']])
        self.assertNotIn('BLOCKED_ORIGINAL',model_json(fallback['discarded']),'fallback cannot pretend to have interpreted originals')
        self.assertTrue(r.retry());await r.task
        self.assertEqual(db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone(),(30,))
        wire=model_json(self.requests[0]['messages']);self.assertNotIn('BLOCKED_ORIGINAL_ambient',wire)
        for event in ('directed','latest','effect','future'):self.assertNotIn('BLOCKED_ORIGINAL_'+event,wire)
        checkpoint=db.execute('SELECT checkpoint_id FROM memory_semantic_batches').fetchone()[0]
        self.assertEqual(finish_semantic_batches(self.store,{},'bot_shared')['pending'],0)
        self.assertEqual(db.execute("SELECT status,payload FROM pipeline_work_inputs WHERE event='ambient'").fetchone(),('settled_retired_observation',None))
        self.assertEqual(db.execute("SELECT count(*) FROM pipeline_work_inputs WHERE payload IS NOT NULL").fetchone()[0],4)

    async def test_damaged_blocked_original_is_audited_as_missing_without_stalling_summary(self):
        r,db=self.prepare(30);self.blocked(db,'broken')
        db.execute("UPDATE pipeline_work_inputs SET payload='not-json' WHERE event='broken'");db.commit()
        self.assertTrue(r.retry());await r.task
        self.assertEqual(db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone(),(30,))
        self.assertNotIn('not-json',model_json(self.requests))
        self.assertEqual(self.metrics['semanticMaterialRecovery']['not_adopted'],2)

    async def test_resolving_failure_retains_content_free_cause(self):
        r,db=self.prepare()
        detail={'reason':'semantic_discard_material_changed','type':'RuntimeError'}
        r.checkpoint_issue('bot_shared',0,'failure_summary',detail)
        r.checkpoint_issue('bot_shared',0,'failure_summary',{},resolved=True)
        status,raw=db.execute("SELECT status,detail FROM memory_checkpoint_issues WHERE kind='failure_summary'").fetchone()
        self.assertEqual(status,'resolved');self.assertEqual(json.loads(raw),detail)
        changes=db.total_changes
        r.checkpoint_issue('bot_shared',0,'failure_summary',{},resolved=True)
        self.assertEqual(db.total_changes,changes,'Repeated recovery must not churn the resolved diagnostic')

    async def test_admin_fragment_cleanup_does_not_claim_model_interpretation(self):
        r,db=self.prepare()
        started=r.force_compress_once(allow_partial=True,administrator='admin',request_id='grant',discard_unavailable=True)
        self.assertTrue(started['started']);result=await r.task;self.assertTrue(result['ok'],result)
        self.assertEqual(len(self.requests),1)
        wire=model_json(self.requests[0]['messages'])
        self.assertNotIn('ACTUAL_REMAINING_FRAGMENT',wire);self.assertNotIn('incomplete_material',wire)
        self.assertIsNone(db.execute("SELECT 1 FROM memory_round_material WHERE scope='group:55555' AND event='lost'").fetchone())
        self.assertEqual(db.execute('SELECT missing_count,incomplete_count,conflict_count FROM memory_semantic_discard_audit').fetchone(),(0,0,0))
        self.assertEqual(result['discarded']['not_adopted'],1)
        cp,members=db.execute('SELECT checkpoint_id,members FROM memory_semantic_batches').fetchone()
        self.assertIn(semantic_batch.event_key('bot_shared',model_json(['group:55555','lost'])),json.loads(members))
        self.assertIsNotNone(db.execute("SELECT 1 FROM memory_pending WHERE scope='group:55555'").fetchone(),'do not delete before Journal replacement')
        self.assertEqual(finish_semantic_batches(self.store,{},'bot_shared')['pending'],0)
        self.assertIsNone(db.execute("SELECT 1 FROM memory_pending WHERE scope='group:55555'").fetchone())

    async def test_ordinary_admin_force_uses_shared_material_recovery(self):
        r,db=self.prepare();r.force_compress_once(allow_partial=True,administrator='admin',request_id='strict')
        result=await r.task;self.assertTrue(result['ok'],result);self.assertEqual(len(self.requests),1)
        self.assertNotIn('ACTUAL_REMAINING_FRAGMENT',model_json(self.requests[0]['messages']))
        self.assertEqual(result['discarded']['not_adopted'],1)

    async def test_normal_30_round_checkpoint_recovers_without_admin_or_extra_call(self):
        r,db=self.prepare(30);self.assertTrue(r.retry());await r.task
        self.assertEqual(len(self.requests),1)
        wire=model_json(self.requests[0]['messages'])
        self.assertNotIn('ACTUAL_REMAINING_FRAGMENT',wire);self.assertNotIn('incomplete_material',wire)
        self.assertEqual(wire.count('existing_memory是本次开始时平台提供的长期记忆快照'),1)
        self.assertNotIn('missing部分未提供',wire);self.assertNotIn('管理员已授权',wire)
        self.assertEqual(db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone(),(30,))
        self.assertEqual(db.execute('SELECT administrator,missing_count FROM memory_semantic_discard_audit').fetchone(),('automatic:30_round_checkpoint',0))
        self.assertEqual(self.metrics['semanticMaterialRecovery']['not_adopted'],1)
        self.assertIsNotNone(db.execute("SELECT 1 FROM memory_pending WHERE scope='group:55555'").fetchone(),'keep material until Journal replacement')

    async def test_normal_recovery_does_not_bypass_30_round_boundary(self):
        r,db=self.prepare(29);self.assertFalse(r.retry());self.assertEqual(self.requests,[])
        self.assertIsNone(db.execute('SELECT 1 FROM memory_semantic_batches').fetchone())

    async def test_orphan_pool_is_cleanup_only_and_purge_protects_future(self):
        r,db=self.prepare()
        db.execute("INSERT INTO social_samples(scope,event,subject,text,created) VALUES('group:55555','orphan','87654321','ORPHAN_REAL_TEXT',50)")
        db.execute("INSERT INTO social_samples(scope,event,subject,text,created) VALUES('group:55555','future','87654321','NEW_BATCH_KEEP',500)")
        db.commit();r.force_compress_once(allow_partial=True,administrator='admin',request_id='orphan')
        outcome=await r.task;self.assertTrue(outcome['ok'],outcome)
        wire=model_json(self.requests[0]['messages']);self.assertNotIn('ORPHAN_REAL_TEXT',wire);self.assertNotIn('NEW_BATCH_KEEP',wire)
        checkpoint=outcome['checkpoint']['id']
        self.assertEqual(finish_semantic_batches(self.store,{},'bot_shared')['pending'],0)
        self.assertIsNone(db.execute("SELECT 1 FROM social_samples WHERE event='orphan'").fetchone())
        self.assertIsNotNone(db.execute("SELECT 1 FROM social_samples WHERE event='future'").fetchone())

    @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
    async def test_partial_force_requires_administrator_and_failure_records_loss_before_retirement(self):
        r,db=self.prepare()
        with self.assertRaises(PermissionError):r.force_compress_once(discard_unavailable=True)
        async def fail(**kwargs):raise RuntimeError('upstream unavailable')
        r.binding=(self.cfg,summary_provider(fail),lambda:True,self.metrics,contextvars.ContextVar('discard_fail',default=None))
        r.force_compress_once(allow_partial=True,administrator='admin',request_id='fail',discard_unavailable=True)
        result=await r.task;self.assertTrue(result['ok']);self.assertTrue(result['lossy'])
        self.assertIsNotNone(db.execute("SELECT 1 FROM memory_pending WHERE scope='group:55555'").fetchone())
        self.assertEqual(db.execute('SELECT state FROM memory_semantic_batches').fetchone(),('committed',))
        self.assertIsNotNone(db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE kind='compression_degradation'").fetchone())

    async def test_unadopted_raw_edit_does_not_invalidate_actual_journal_snapshot(self):
        r,db=self.prepare()
        async def changed(**kwargs):
            db.execute("UPDATE memory_pending SET question='newly recovered actual content' WHERE scope='group:55555'");db.commit()
            return NS(completion_text='{"summary":"actual summary"}')
        r.binding=(self.cfg,summary_provider(changed),lambda:True,self.metrics,contextvars.ContextVar('discard_cas',default=None))
        r.force_compress_once(allow_partial=True,administrator='admin',request_id='changed',discard_unavailable=True)
        result=await r.task;self.assertTrue(result['ok']);self.assertNotIn('newly recovered actual content',model_json(self.requests))
        self.assertIsNotNone(db.execute('SELECT 1 FROM memory_semantic_batches').fetchone())


if __name__=='__main__':unittest.main()
