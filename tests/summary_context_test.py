"""A checkpoint sees the adopted Journal; raw queue size cannot expand it."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot'),str(ROOT/'tests')]
from behavior import BehaviorStore
from context_protocol import event_message,model_json,FOUNDATION_CURRENT
from summary_context import read,verify,model_view,cognition_view
from summary_stream_fixture import commit_journal
from semantic_batch import cleanup_inputs

SCOPE='bot_shared'
GROUP='group:12345'
PERSON='12345678'


class SummaryContext(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.store=BehaviorStore(Path(self.temp.name)/'behavior.sqlite')
        self.db=self.store.db
        self.wire=[{'role':'system','content':'PLATFORM_MUST_NOT_BECOME_MEMORY'}]
        for i in range(30):
            message=event_message({'scope':GROUP,'sender_id':PERSON,'event_id':str(i),'at':100+i},'ADOPTED_'+str(i))
            reply={'role':'assistant','content':'REPLY_'+str(i)}
            self.wire.extend([message,reply])
            self.store.reflection.record(SCOPE,PERSON,model_json([GROUP,str(i)]),'ADOPTED_'+str(i),'REPLY_'+str(i),now=100+i)
        self.journal=commit_journal(self.store,SCOPE,self.wire)
        self.rows=self.db.execute('SELECT id,subject,event,question,answer,at FROM memory_rounds ORDER BY id').fetchall()
        self.cfg={'memory':True,'memorySummary':True,'naturalConversation':False}

    def tearDown(self):
        self.store.close();self.temp.cleanup()

    def raw_inputs(self,count=11006):
        raw=json.dumps({'message':'UNADOPTED_PROTOCOL_'+'x'*500})
        sha=hashlib.sha256(raw.encode()).hexdigest()
        self.db.executemany('''INSERT INTO pipeline_work_inputs(scope,event,subject,payload,payload_sha,identity,status,created,observed_at,addressed_self)
            VALUES(?,?,?,?,?,?,'deferred',120,120,0)''',[
                (GROUP,'unseen-'+str(i),PERSON,raw,sha,'{}') for i in range(count)])
        self.db.commit()

    def test_11006_unadopted_inputs_change_only_cleanup_not_a_model_character(self):
        reflection=self.store.reflection
        before=reflection._build_summary_request(SCOPE,self.rows,self.cfg,False)
        self.raw_inputs()
        after=reflection._build_summary_request(SCOPE,self.rows,self.cfg,False)
        self.assertEqual(model_json(before['prompt']),model_json(after['prompt']))
        self.assertEqual(len(after['materials']),30)
        self.assertEqual(len(after['discarded']),11006)
        self.assertTrue(all(item['missing']=='not_adopted' and not item['available_observations'] for item in after['discarded']))
        self.assertNotIn('UNADOPTED_PROTOCOL_',model_json(after['prompt']))
        self.assertNotIn('observed_requests',after['prompt'])
        self.assertNotIn('turns',after['prompt'])
        self.assertNotIn('incomplete_material',after['prompt'])

    def test_missing_journal_never_recovers_a_transcript_from_raw_pools(self):
        self.db.execute("UPDATE fishbot_readonly_journals SET payload=NULL WHERE scope=?",(model_json(SCOPE),))
        with self.assertRaisesRegex(ValueError,'semantic_journal_context_unavailable'):
            read(self.db,SCOPE,self.rows)

    def test_actual_journal_cas_rejects_a_late_completion(self):
        prepared=read(self.db,SCOPE,self.rows)
        self.journal.append_completion({'role':'assistant','content':'LATE_REAL_REPLY'})
        with self.assertRaisesRegex(ValueError,'semantic_journal_snapshot_changed'):
            verify(self.db,prepared['journal_proof'])

    def test_changed_derived_capture_cannot_replace_journal_truth(self):
        prepared=read(self.db,SCOPE,self.rows)
        self.db.execute("UPDATE memory_rounds SET question='WRONG_DERIVED_COPY' WHERE event=?",(self.rows[0][2],))
        result=read(self.db,SCOPE,self.rows)
        self.assertEqual(result['wire'],prepared['wire'])
        self.assertNotIn('WRONG_DERIVED_COPY',model_json(result['wire']))

    def test_last_reply_tools_images_and_unknown_content_keep_order_without_touching_journal(self):
        image='data:image/png;base64,YQ=='
        self.wire[-2]['content'].extend([
            {'type':'image_url','image_url':{'url':image,'detail':'high'}},
            {'type':'image_url','image_url':{'url':image}},
            {'type':'future','value':{'opaque':'KEEP_UNKNOWN'}}])
        tools=[{'role':'assistant','content':None,'tool_calls':[{'id':'exact','type':'function','function':{'name':'lookup','arguments':'{}'}}]},
               {'role':'tool','tool_call_id':'exact','content':'EXACT_TOOL_RECEIPT'}]
        self.wire[-1:-1]=tools
        future=event_message({'scope':GROUP,'sender_id':PERSON,'event_id':'future','at':130},'NEXT_BATCH')
        commit_journal(self.store,SCOPE,self.wire+[future])
        prepared=read(self.db,SCOPE,self.rows)
        before=copy.deepcopy(prepared['wire'])
        view,images=model_view(prepared['wire'],SCOPE)
        self.assertEqual(prepared['wire'],before)
        self.assertEqual(view[-3:-1],tools)
        self.assertEqual(view[-1]['content'],'REPLY_29')
        self.assertNotIn('NEXT_BATCH',model_json(view))
        self.assertNotIn('PLATFORM_MUST_NOT_BECOME_MEMORY',model_json(view))
        self.assertEqual(images,[image])
        self.assertEqual(sum(part.get('type')=='image_ref' for message in view for part in message.get('content') or [] if isinstance(part,dict)),2)
        self.assertIn('KEEP_UNKNOWN',model_json(view))

    def test_unseen_cognition_is_supplemented_visible_prose_is_not_repeated(self):
        fact={'subject':PERSON,'name':'喜好','value':'VISIBLE_FACT','kind':'profile'}
        relation={'subject':PERSON,'affinity':2,'trust':.3,'impression':'VISIBLE_RELATION'}
        claim={'id':'prior-claim','text':'VISIBLE_CLAIM'}
        summary={'id':7,'text':'VISIBLE_SUMMARY','claims':[claim]}
        hint={'source_scope':GROUP,'expression':'有趣','situation':'VISIBLE_SITUATION','updated':1}
        foundation={'region':'long_term_facts','facts':[fact],'relations':[relation],'conversation_summaries':[summary],'expression_hints':[hint]}
        note={'region':'core_note','core_note':{'text':'VISIBLE_NOTE'}}
        wire=[{'role':'user','content':FOUNDATION_CURRENT+'\n'+model_json(note)},
              {'role':'user','content':FOUNDATION_CURRENT+'\n'+model_json(foundation)}]
        state={'facts':[{**fact,'importance':.9},{**fact,'name':'另一项','value':'UNSHOWN_FACT'}],'relations':[relation],
               'products':{'interest':[{'target':{'topic':'UNSHOWN_INTEREST'},'value':{'weight':0}}],
                           'expression':[{'target':{'scope':GROUP,'expression':'有趣'},'version':'v','value':{'situation':'VISIBLE_SITUATION','weight':2,'updated':1}}]}}
        original=copy.deepcopy(state)
        existing,products,core,claims=cognition_view(wire,state,[summary],{'text':'VISIBLE_NOTE','source_verification':'verified'},[claim])
        self.assertEqual(state,original)
        self.assertEqual(existing['facts'],[{'subject':PERSON,'name':'喜好','importance':.9,'in_context':True},state['facts'][1]])
        self.assertEqual(existing['relations'],[])
        self.assertEqual(core,{'source_verification':'verified','in_context':True})
        self.assertEqual(products,[{'id':7,'in_context':True}])
        self.assertEqual(claims,[{'id':'prior-claim','in_context':True}])
        self.assertEqual(existing['products']['expression'][0]['value'],{'weight':2})
        self.assertIn('UNSHOWN_INTEREST',model_json(existing))

    def test_real_foundation_names_and_private_reasoning_in_compression_only(self):
        from memory_scope import summary_item
        basis=summary_item((7,'EXISTING_TEXT',[],100,GROUP),'checkpoint_foundation')
        claim={'id':'one','text':'OLD_PROMISE'}
        basis['protected_claims']=[claim]
        data={'region':'small_summaries','conversation_summaries':[basis]}
        wire=[{'role':'user','content':FOUNDATION_CURRENT+'\n'+model_json(data)},
              {'role':'assistant','content':'ANSWER','reasoning_content':'PRIVATE_REASONING'},
              {'role':'tool','tool_call_id':'one','content':'RECEIPT'}]
        before=copy.deepcopy(wire)
        current={'id':7,'text':basis['summary'],'claims':[claim],'source_scopes':[GROUP]}
        unseen={'id':8,'text':basis['summary'],'claims':[]}
        _,products,_,commitments=cognition_view(wire,{},[current,unseen],{},[claim])
        self.assertEqual(products,[{'id':7,'source_scopes':[GROUP],'in_context':True},unseen])
        self.assertEqual(commitments,[{'id':'one','in_context':True}])
        changed={**current,'text':'UPDATED'}
        extra={**current,'claims':[dict(claim,delivery='confirmed')]}
        self.assertEqual(cognition_view(wire,{},[changed],{},[])[1],[changed])
        self.assertEqual(cognition_view(wire,{},[extra],{},[])[1][0]['claims'],extra['claims'])
        view,_=model_view(wire,SCOPE)
        self.assertEqual(view,[wire[0],{'role':'assistant','content':'ANSWER'},wire[2]])
        self.assertEqual(wire,before)

    def test_cleanup_keeps_new_pending_owned_custody_and_unknown_receipt(self):
        self.raw_inputs(4)
        for index,status in enumerate(('pending','owned','blocked_unknown')):
            self.db.execute('UPDATE pipeline_work_inputs SET status=? WHERE event=?',(status,'unseen-'+str(index)))
        self.db.execute("UPDATE pipeline_work_inputs SET observed_at=140,created=140 WHERE event='unseen-3'")
        self.db.execute("INSERT INTO pipeline_action_effects VALUES('unseen-2',1,'send_group_msg','12345','unknown','{}',120)")
        effects=self.db.execute('SELECT * FROM pipeline_action_effects').fetchall()
        cleanup=cleanup_inputs(self.db,SCOPE,129,known={row[2] for row in self.rows})
        self.assertEqual([item['event'] for item in cleanup],[model_json([GROUP,'unseen-2'])])
        self.assertEqual(self.db.execute('SELECT * FROM pipeline_action_effects').fetchall(),effects)


if __name__=='__main__':unittest.main()
