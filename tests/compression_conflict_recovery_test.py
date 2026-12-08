"""A valid SDK result survives stale ingress bookkeeping without replay."""
import copy,json,sys,unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parent))
import compression_catchup_20261113_test as fixture
from context_protocol import event_message,model_json
from summary_stream_fixture import commit_journal


class ConflictCheckpoint(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.Catchup.asyncSetUp
    asyncTearDown=fixture.Catchup.asyncTearDown
    populate=fixture.Catchup.populate
    summarize=fixture.Catchup.summarize

    async def test_seen_deferred_and_unsettled_adopted_inputs_cannot_veto_sdk_checkpoint(self):
        self.populate(30);db=self.store.db
        channel='group:1125847171';person='87654321'
        journal=self.store.model_journals['bot_shared']
        original=copy.deepcopy(journal.last.wire)
        observations=[]
        for index in range(19):
            event='observed-'+str(index)
            observations.append(event_message({'scope':channel,'sender_id':person,'event_id':event,'at':100+index},'OBSERVATION_'+str(index)))
            db.execute('''INSERT INTO pipeline_work_inputs(scope,event,subject,payload,payload_sha,identity,status,created,observed_at,addressed_self,seen)
                VALUES(?,?,?,?,?,?,'deferred',?,?,0,3)''',(channel,event,person,'original group input','hash','{}',100+index,100+index))
        # A real unresolved receipt is kept independently from raw retirement.
        db.execute("UPDATE pipeline_work_inputs SET status='waiting_compression' WHERE event='observed-0'")
        db.execute("INSERT INTO pipeline_action_effects VALUES('observed-0',1,'send_group_msg','1125847171','unknown','original unknown receipt',100)")
        db.execute("INSERT INTO pipeline_work_inputs(scope,event,subject,payload,payload_sha,identity,status,created,observed_at) VALUES(?,?,?,?,?,?,'pending',200,200)",
                   (channel,'future-input',person,'NEW_UNADOPTED_INPUT','hash','{}'))
        db.commit()
        before_effects=db.execute('SELECT * FROM pipeline_action_effects').fetchall()
        commit_journal(self.store,'bot_shared',original[:-2]+observations+original[-2:])
        await self.summarize()
        self.assertEqual(len(self.requests),1)
        self.assertEqual(db.execute('SELECT round_count,state FROM memory_reconstruction_checkpoints').fetchall(),[(30,'consumed')])
        self.assertEqual(db.execute('SELECT count(*) FROM memory_rounds').fetchone(),(0,))
        self.assertEqual(db.execute('SELECT * FROM pipeline_action_effects').fetchall(),before_effects)
        self.assertEqual(db.execute("SELECT DISTINCT status,payload FROM pipeline_work_inputs WHERE event LIKE 'observed-%'").fetchall(),[('settled_retired_observation',None)])
        self.assertEqual(db.execute("SELECT status,payload FROM pipeline_work_inputs WHERE event='future-input'").fetchone(),('pending','NEW_UNADOPTED_INPUT'))
        status,detail=db.execute("SELECT status,detail FROM memory_checkpoint_issues WHERE kind='input_retirement_conflicts'").fetchone()
        self.assertEqual(status,'resolved');self.assertEqual(json.loads(detail)['inputs'],1)
        self.assertTrue(json.loads(detail)['effectReceiptsUnchanged'])
        request=model_json(self.requests[0])
        self.assertNotIn('NEW_UNADOPTED_INPUT',request)
        for index in range(19):self.assertIn('OBSERVATION_'+str(index),request)
        final=model_json(self.store.model_journals['bot_shared'].last.wire)
        for index in range(19):self.assertNotIn('OBSERVATION_'+str(index),final)
        self.assertEqual(db.execute("SELECT count(*) FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone(),(0,))


if __name__=='__main__':unittest.main()
