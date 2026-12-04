"""Shared collection includes all old pools without manufacturing rounds."""
import contextvars,copy,hashlib,json,sys,tempfile,unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot'),str(ROOT/'tests')]
from behavior import BehaviorStore
from context_protocol import event_message,model_json
import journal_storage,semantic_collection,summary_material
from semantic_batch import event_key
from summary_stream_fixture import summary_provider,commit_journal


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=BehaviorStore(Path(self.tmp.name)/'one.sqlite');self.db=self.store.db
        self.channel='private:12345678'
        self.db.executescript('''CREATE TABLE memory_checkpoint_archives(scope,version,payload,sha);
          CREATE TABLE IF NOT EXISTS fishbot_readonly_journal_blobs(scope,sha,data,PRIMARY KEY(scope,sha));''')
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def message(self,event='old',at=50,body='完整原文',scope=None,image=False):
        parts=[{'type':'text','text':body}]
        if image:parts.append({'type':'image_url','image_url':{'url':'data:image/png;base64,'+'A'*9000}})
        return event_message({'scope':scope or self.channel,'sender_id':'12345678','event_id':event,'at':at},parts)
    def old(self,event='old',at=50,scope=None,material=True):
        scope=scope or self.channel;message=self.message(event,at,scope=scope,image=True)
        self.db.execute('INSERT INTO memory_rounds(scope,subject,event,question,answer,at) VALUES(?,?,?,?,?,?)',(scope,'12345678',event,'display','真实已发回复',at))
        if material:
            item=summary_material.snapshots([message,{'role':'assistant','content':'真实已发回复'}],scope)[0]
            summary_material.remember(self.db,scope,[item])
        return message
    def archive(self,messages,scope=None):
        key=model_json(scope or self.channel);value={'scope':key,'base':messages,'wire':messages,'state':{}}
        payload,blobs=journal_storage.encode(value)
        for digest,raw in blobs.items():self.db.execute('INSERT OR IGNORE INTO fishbot_readonly_journal_blobs VALUES(?,?,?)',(key,digest,raw))
        self.db.execute('INSERT INTO memory_checkpoint_archives VALUES(?,?,?,?)',(key,2,payload,hashlib.sha256(payload.encode()).hexdigest()))
        return payload
    def collect(self,payload=None):return semantic_collection.collect(self.db,'bot_shared',100,payload or [])
    def test_missing_original_stamp_tracks_its_physical_block_not_unrelated_journal_appends(self):
        message=self.old(material=False)
        missing=semantic_collection.collect(self.db,'bot_shared',100,[],discard_unavailable=True).discarded
        initial=semantic_collection.unavailable_stamp(self.db,missing)
        self.archive([self.message('unrelated',60)])
        self.assertEqual(semantic_collection.unavailable_stamp(self.db,missing),initial)
        self.archive([message])
        self.assertNotEqual(semantic_collection.unavailable_stamp(self.db,missing),initial)
    def test_owner_staging_keeps_unsubmitted_inputs_outside_the_batch(self):
        from journal_cutover import collect_owner_history
        from readonly_journal import ReadonlyJournal
        message=self.old('submitted')
        key=model_json(self.channel)
        payload,blobs=journal_storage.encode({'scope':key,'wire':[message],'base':[message],'state':{},'at':80})
        sha=hashlib.sha256(payload.encode()).hexdigest()
        self.db.commit()
        ReadonlyJournal(self.db,None)
        self.db.execute("INSERT INTO fishbot_readonly_journals VALUES(?,?,'ready',?,?,80)",(key,journal_storage.VERSION,payload,sha))
        for identifier,raw in blobs.items():
            self.db.execute('INSERT INTO fishbot_readonly_journal_blobs VALUES(?,?,?)',(key,identifier,raw))
        self.db.execute("INSERT INTO social_samples(scope,event,subject,text,created) VALUES(?,?,?,?,?)",
                        (self.channel,'unsubmitted','12345678','protected waiting input',49))
        self.db.commit();self.db.execute('BEGIN')
        staged=collect_owner_history(self.db,{self.channel:sha})
        self.assertEqual([(row['event'],row['at']) for row in staged],[(model_json([self.channel,'submitted']),50)])
        self.assertEqual(self.db.execute("SELECT event FROM memory_round_material WHERE scope='bot_shared'").fetchall(),[(model_json([self.channel,'submitted']),)])
        self.assertEqual(self.db.execute('SELECT event FROM social_samples').fetchall(),[('unsubmitted',)])
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT count(*) FROM memory_round_material WHERE scope='bot_shared'").fetchone(),(0,))

    def test_credential_redacted_store_and_original_journal_collect_same_material(self):
        secret='sk-abcdefghijklmnop'
        reply='reply Bearer fixture_token'
        messages=[self.message(body='input '+secret),
            {'role':'assistant','content':None,'tool_calls':[{'id':'c','type':'function','function':{'name':'read','arguments':json.dumps({'key':secret})}}]},
            {'role':'tool','tool_call_id':'c','content':'result '+secret},
            {'role':'assistant','content':reply}]
        item=summary_material.snapshots(messages,'bot_shared',db=self.db)[0]
        item['reply']=reply;before=copy.deepcopy(item)
        self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',('bot_shared',item['subject'],item['event'],'display',reply,50))
        self.archive(messages,'bot_shared')
        # The first collection must survive remember's sanitizing insert;
        # repeating it then joins the saved sanitized capture with raw wire.
        rows=self.collect();self.assertEqual(len(rows),1)
        self.assertEqual(self.collect(),rows)
        saved=json.loads(self.db.execute('SELECT material FROM memory_round_material').fetchone()[0])
        self.assertEqual(saved,summary_material.material_storage_view(item))
        self.assertNotIn(secret,model_json(saved));self.assertNotIn('fixture_token',model_json(saved))
        self.assertEqual(rows[0]['user'],saved['text']);self.assertEqual(rows[0]['bot'],saved['reply'])
        self.assertEqual(item,before);self.assertEqual(saved['digest'],before['digest'])
        # The collector itself never retires evidence or mints rounds.
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone(),(0,))
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_checkpoint_archives').fetchone(),(1,))

    def test_storage_normalization_does_not_hide_real_capture_conflicts(self):
        item=summary_material.snapshots([self.message(),{'role':'assistant','content':'original reply'}],'bot_shared',db=self.db)[0]
        item['reply']='confirmed reply'
        item['tools']=[{'id':'c','name':'read','arguments':'{}','result':'original result'}]
        for field in ('text','reply','tools'):
            with self.subTest(field=field):
                changed=copy.deepcopy(item)
                if field=='tools':changed[field][0]['result']='different result'
                else:changed[field]+=' different'
                captures=[summary_material.material_storage_view(m) for m in (item,changed)]
                with self.assertRaisesRegex(ValueError,'semantic_collection_.*conflict'):semantic_collection._select(captures)

    def test_service_feedback_without_subject_does_not_invent_a_second_sender(self):
        message=event_message({'scope':self.channel,'sender_id':'87654321','event_id':'service','at':50,
                               'kind':'platform_service_not_user'},'trusted service input')
        items=summary_material.snapshots([message,{'role':'assistant','content':'actual draft'}],'bot_shared')
        # This fixture has a confirmed reply; a bare shared native draft is
        # intentionally not sufficient evidence of a completed material.
        items[0]['reply']='actual draft'
        key=model_json([self.channel,'service'])
        self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',('bot_shared','87654321',key,'trusted service input','',50))
        summary_material.remember(self.db,'bot_shared',items)
        self.db.execute('INSERT INTO dialogue_feedback(scope,event,subject,reply,at,state) VALUES(?,?,?,?,?,?)',(self.channel,'service','','actual draft',50,'observing'))
        result=self.collect()
        self.assertEqual(len(result),1);self.assertEqual(result[0]['sender_id'],'87654321')
        self.assertEqual(result[0]['source']['kind'],'platform_service_not_user')
        self.assertEqual(self.db.execute('SELECT subject FROM dialogue_feedback').fetchone(),('',))
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone(),(0,))

    def test_nonempty_conflicting_feedback_subject_still_refuses_sender_rewrite(self):
        self.old()
        for person in ('87654321',0,' 12345678 '):
            with self.subTest(person=person):
                self.db.execute('INSERT OR REPLACE INTO dialogue_feedback(scope,event,subject,reply,at,state) VALUES(?,?,?,?,?,?)',(self.channel,'old',person,'真实已发回复',50,'observing'))
                with self.assertRaisesRegex(ValueError,'semantic_collection_sender_conflict'):self.collect()
                self.assertEqual(self.db.execute('SELECT subject FROM dialogue_feedback').fetchone(),(str(person),))

    def test_missing_observation_authors_preserve_material_and_observation_rows(self):
        self.old()
        for pool in ('social_samples','dialogue_feedback'):
            for person in (None,'',' \t '):
                with self.subTest(pool=pool,person=person):
                    self.db.execute('SAVEPOINT missing_author_test')
                    try:
                        if pool=='social_samples':
                            self.db.execute('INSERT INTO social_samples(scope,event,subject,text,created) VALUES(?,?,?,?,?)',(self.channel,'old',person,'actual observed quote',50))
                        else:
                            self.db.execute('INSERT INTO dialogue_feedback(scope,event,subject,reply,at,state) VALUES(?,?,?,?,?,?)',(self.channel,'old',person,'真实已发回复',50,'observing'))
                        result=self.collect()
                        self.assertEqual(len(result),1);self.assertEqual(result[0]['sender_id'],'12345678')
                        self.assertEqual(self.db.execute('SELECT subject FROM '+pool).fetchone(),(person,))
                    finally:self.db.execute('ROLLBACK TO missing_author_test');self.db.execute('RELEASE missing_author_test')
    def test_orphan_observation_pools_join_existing_batch_without_forged_original(self):
        self.db.execute("INSERT INTO social_samples(scope,event,subject,text,created) VALUES('group:55555','sample-only','87654321','ACTUAL_ORPHAN_TEXT',50)")
        self.db.execute("INSERT INTO companion_seen VALUES('private:12345678','seen-only',60)")
        calls=[]
        rows=semantic_collection.collect(self.db,'bot_shared',100,[],lambda scope,events:calls.append((scope,events)),discard_unavailable=True)
        self.assertEqual(len(rows),0);self.assertEqual(len(rows.discarded),2)
        self.assertIn('ACTUAL_ORPHAN_TEXT',model_json(rows.discarded))
        self.assertIn('group:55555',{scope for scope,events in calls})
        before=semantic_collection.unavailable_stamp(self.db,rows.discarded)
        self.db.execute("UPDATE social_samples SET text='NEW_RECOVERED_TEXT' WHERE event='sample-only'")
        self.assertNotEqual(before,semantic_collection.unavailable_stamp(self.db,rows.discarded))
        self.assertIsNone(self.db.execute('SELECT 1 FROM memory_round_material').fetchone())
    def test_oversized_real_tool_result_uses_full_trusted_journal_not_bounded_schema(self):
        body='REAL_TOOL_RESULT_BEGIN_'+('x'*33930)+'_REAL_TOOL_RESULT_END'
        self.archive([self.message(event='tool-size',at=50),
            {'role':'assistant','content':None,'tool_calls':[{'id':'call','type':'function','function':{'name':'read','arguments':'{}'}}]},
            {'role':'tool','tool_call_id':'call','content':body},
            {'role':'assistant','content':'real final response'}])
        rows=semantic_collection.collect(self.db,'bot_shared',100,[],discard_unavailable=True)
        self.assertEqual(len(rows),1);self.assertEqual(rows.discarded,[])
        saved=json.loads(self.db.execute('SELECT material FROM memory_round_material').fetchone()[0])
        self.assertEqual(saved['tools'][0]['result'],body)
        self.assertTrue(saved['complete'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
    def test_unknown_occurrence_time_uses_real_later_order_bound_only(self):
        first=event_message({'scope':self.channel,'sender_id':'12345678','event_id':'unknown-time'},'real old text')
        self.archive([first,self.message(event='next',at=90)])
        rows=self.collect();old=next(r for r in rows if 'unknown-time' in r['event'])
        self.assertIsNone(old['at']);self.assertEqual(old['observed_before'],90)
        self.assertEqual(len(rows),2)

    def test_future_order_bound_cannot_retire_undated_message(self):
        first=event_message({'scope':self.channel,'sender_id':'12345678','event_id':'unknown-time'},'real new text')
        self.archive([first,self.message(event='future',at=150)])
        self.assertEqual(self.collect(),[])

    def test_operator_evidence_without_journal_is_not_lost(self):
        self.old();evidence={}
        for table in ('memory_rounds','memory_round_material'):
            columns=[r[1] for r in self.db.execute('PRAGMA table_info('+table+')')]
            rows=self.db.execute('SELECT * FROM '+table).fetchall()
            evidence[table]={'columns':columns,'rows':rows}
        self.db.execute('DELETE FROM memory_rounds');self.db.execute('DELETE FROM memory_round_material')
        self.db.execute('CREATE TABLE fishbot_operator_session_archives(scope,archive,sha)')
        raw=model_json({'journal':None,'evidence':evidence})
        self.db.execute('INSERT INTO fishbot_operator_session_archives VALUES(?,?,?)',(model_json(self.channel),raw,hashlib.sha256(raw.encode()).hexdigest()))
        rows=self.collect();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['sender_id'],'12345678')
        item=json.loads(self.db.execute("SELECT material FROM memory_round_material WHERE scope='bot_shared'").fetchone()[0])
        self.assertEqual(len(item['images']),1)

    def test_old_scope_under_30_is_full_shared_input_without_new_rounds(self):
        self.old();before=self.db.execute('SELECT * FROM memory_rounds').fetchall()
        rows=self.collect();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['event'],model_json([self.channel,'old']))
        self.assertEqual(rows[0]['sender_id'],'12345678');self.assertEqual(rows[0]['bot'],'真实已发回复')
        self.assertEqual(self.db.execute('SELECT * FROM memory_rounds').fetchall(),before)
        item=json.loads(self.db.execute("SELECT material FROM memory_round_material WHERE scope='bot_shared'").fetchone()[0])
        self.assertEqual(item['images'],[self.message(image=True)['content'][-1]['image_url']['url']]);self.assertTrue(item['complete'])
    def test_archive_only_original_tools_and_images_and_other_bot_isolation(self):
        messages=[self.message(image=True),{'role':'assistant','content':None,'tool_calls':[{'id':'c','type':'function','function':{'name':'look','arguments':'{}'}}]},
                  {'role':'tool','tool_call_id':'c','content':'完整工具结果'},{'role':'assistant','content':'模型原稿'}]
        encoded=self.archive(messages);other=BehaviorStore(Path(self.tmp.name)/'other.sqlite')
        try:
            other.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(self.channel,'12345678','foreign','其他bot原文','',20));other.db.commit()
            rows=self.collect();self.assertEqual(len(rows),1)
            item=json.loads(self.db.execute("SELECT material FROM memory_round_material WHERE scope='bot_shared'").fetchone()[0])
            self.assertEqual(item['tools'][0]['result'],'完整工具结果');self.assertEqual(item['native_reply'],'模型原稿')
            self.assertEqual(self.db.execute('SELECT payload FROM memory_checkpoint_archives').fetchone()[0],encoded)
            self.assertEqual(other.db.execute('SELECT question FROM memory_pending').fetchone()[0],'其他bot原文')
        finally:other.close()
    def test_cutoff_active_work_and_retired_archive_cannot_reenter(self):
        self.old('eligible',30);self.old('later',101);self.old('owned',40)
        self.db.execute('INSERT INTO pipeline_scope_work(scope,subject,event,runtime,pid) VALUES(?,?,?,?,?)',(self.channel,'12345678','owned','runtime',999))
        # A retired native identity also fences the canonical shared archive.
        self.archive([self.message('retired',20)])
        self.db.execute('INSERT INTO memory_semantic_batches VALUES(?,?,?,?,?,?,?,?)',(999,self.channel,'digest',model_json([event_key(self.channel,'retired')]),20,'retired',20,20))
        rows=self.collect();self.assertEqual([json.loads(r['event'])[1] for r in rows],['eligible'])
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_pending WHERE scope='bot_shared' AND event=?",(model_json([self.channel,'later']),)).fetchone())

    def test_pending_capture_after_completed_anchor_is_not_an_event_time_conflict(self):
        self.old('anchor',101)
        key=model_json([self.channel,'anchor'])
        self.db.execute('INSERT INTO memory_rounds(scope,subject,event,question,answer,at) VALUES(?,?,?,?,?,?)',
            ('bot_shared','12345678',key,'display','真实已发回复',100))
        self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',
            (self.channel,'12345678','anchor','display','真实已发回复',102))
        result=self.collect([{'sender_id':'12345678','event':key,'user':'display','bot':'真实已发回复','at':100}])
        self.assertEqual([json.loads(r['event'])[1] for r in result],['anchor'])
        self.assertEqual(self.db.execute('SELECT at FROM memory_pending WHERE scope=? AND event=?',
            (self.channel,'anchor')).fetchone(),(102,))
        self.assertEqual(self.db.execute("SELECT at FROM memory_rounds WHERE scope='bot_shared'").fetchone(),(100,))

    def test_pending_bound_does_not_retire_a_later_original_or_hide_source_conflict(self):
        self.old('later',101)
        self.assertEqual(self.collect(),[])
        # A real source timestamp and completed round across the cutoff remain
        # an explicit conflict; this fix only distinguishes collection time.
        self.db.execute('UPDATE memory_rounds SET at=99')
        with self.assertRaisesRegex(ValueError,'semantic_collection_time_conflict'):self.collect()
    def test_missing_material_is_explicit_and_atomic(self):
        self.old('good');self.old('missing',material=False)
        with self.assertRaisesRegex(ValueError,'material_missing'):self.collect()
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_pending WHERE scope='bot_shared'").fetchone())
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],2)
    def test_conflicting_originals_do_not_pick_convenient_archive(self):
        self.old();self.archive([self.message(body='冲突原文')])
        with self.assertRaisesRegex(ValueError,'material_conflict'):self.collect()
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_pending WHERE scope='bot_shared'").fetchone())
    def test_same_transport_id_in_different_scopes_is_distinct(self):
        self.old('same',scope=self.channel);self.old('same',scope='group:55555')
        rows=self.collect();self.assertEqual(len(rows),2);self.assertEqual(len({r['event'] for r in rows}),2)
    def test_bad_archive_checksum_and_missing_timestamp_fail(self):
        self.archive([self.message()]);self.db.execute("UPDATE memory_checkpoint_archives SET sha='bad'")
        with self.assertRaisesRegex(ValueError,'integrity'):self.collect()
        self.db.execute('DELETE FROM memory_checkpoint_archives');message=self.message();o=json.loads(message['content'][0]['text'].split('\n')[0].split(']',1)[1]);o.pop('at')
        from context_protocol import SOURCE
        message['content'][0]['text']=SOURCE+model_json(o)+'\n原始正文';self.archive([message])
        with self.assertRaisesRegex(ValueError,'time_missing'):self.collect()
    def test_recapture_runs_before_selection_and_no_helper_commit(self):
        self.old(material=False);self.db.commit();calls=[]
        def recapture(scope,events):
            calls.append((scope,events))
            if scope==self.channel:
                item=summary_material.snapshots([self.message(image=True),{'role':'assistant','content':'真实已发回复'}],scope)[0]
                summary_material.remember(self.db,scope,[item])
        rows=semantic_collection.collect(self.db,'bot_shared',100,[],recapture)
        self.assertEqual(len(rows),1);self.assertTrue(calls)
        self.db.rollback();self.assertIsNone(self.db.execute("SELECT 1 FROM memory_pending WHERE scope='bot_shared'").fetchone())


class SharedSummaryIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=BehaviorStore(Path(self.tmp.name)/'shared.sqlite');self.db=self.store.db
        self.reflection=self.store.reflection;self.reflection.shared_context=True;self.metrics={};self.calls=[]
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def populate(self,count=30):
        wire=[{'role':'system','content':'immutable platform'}]
        for i in range(count):
            message=event_message({'scope':'private:12345678','sender_id':'12345678','event_id':str(i),'at':100+i},'本批真实正文'+str(i))
            event=model_json(['private:12345678',str(i)])
            materials=summary_material.snapshots([message,{'role':'assistant','content':'已发回复'}],'bot_shared',db=self.db)
            materials[0]['reply']='已发回复'
            self.reflection.record('bot_shared','12345678',event,'显示文本','已发回复',now=100+i,materials=materials)
            wire.extend([message,{'role':'assistant','content':'已发回复'}])
        commit_journal(self.store,'bot_shared',wire)
        old=self.db.execute('INSERT INTO memory_summaries(scope,text,sources,updated) VALUES(?,?,?,?)',('group:55555','旧摘要完整正文_人物一起在海边画画',model_json(['raw_old_id']*173),50)).lastrowid
        self.db.execute("INSERT INTO memory_summary_levels VALUES(?,'small')",(old,));self.db.execute('INSERT INTO memory_summary_origins VALUES(?,?)',(old,'group:55555'))
        self.db.execute('INSERT INTO memory_summary_people VALUES(?,?)',(old,'87654321'))
        claims=[{'id':'claimlegacy01','kind':'human_statement','text':'正文外真实语义：更喜欢水彩画',
                 'speaker':{'role':'human','id':'87654321'},'status':'active','visibility':'group:55555',
                 'sourceRefs':[{'scope':'group:55555','event':'RAW_CLAIM_EVENT_NOT_LONG_TERM','role':'user','digest':'RAW_DIGEST_NOT_LONG_TERM'}]}]
        self.db.execute('UPDATE memory_summaries SET schema_version=2,claims=? WHERE id=?',(model_json(claims),old))
        self.db.execute("INSERT INTO memory_reconstruction_checkpoints(scope,through_round_id,round_count,epoch,state,created,summary_id) VALUES(?,1,30,?,'consumed',50,?)",('group:55555',self.reflection.epoch(),old))
        self.db.commit();return old
    async def run_summary(self,mutate=False):
        from types import SimpleNamespace as NS
        async def chat(**kwargs):
            self.calls.append(json.loads(kwargs['prompt']))
            if mutate:
                self.db.execute("UPDATE memory_summaries SET text=text||'并发修订' WHERE scope='group:55555'");self.db.commit()
            return NS(completion_text=model_json({'summary':'新的有损共享摘要'}))
        self.reflection.binding=({'memory':True,'memorySummary':True,'naturalConversation':False},summary_provider(chat),lambda:True,self.metrics,contextvars.ContextVar('shared_collection',default=None))
        self.assertTrue(self.reflection.retry());await self.reflection.task
    async def test_same_call_consumes_legacy_product_relinks_checkpoint_and_keeps_30_rounds(self):
        old=self.populate();await self.run_summary();self.assertEqual(len(self.calls),1)
        prompt=self.calls[0];self.assertEqual(sum('event' in msg for msg in prompt['context']),30)
        self.assertEqual(prompt['previous_summaries'][0]['text'],'旧摘要完整正文_人物一起在海边画画')
        self.assertNotIn('raw_old_id',model_json(prompt['previous_summaries']))
        self.assertIn('正文外真实语义：更喜欢水彩画',model_json(prompt['previous_summaries']))
        self.assertNotIn('RAW_CLAIM_EVENT_NOT_LONG_TERM',model_json(prompt['previous_summaries']))
        self.assertNotIn('RAW_DIGEST_NOT_LONG_TERM',model_json(prompt['previous_summaries']))
        self.assertIsNone(self.db.execute('SELECT 1 FROM memory_summaries WHERE id=?',(old,)).fetchone())
        new=self.db.execute("SELECT id FROM memory_summaries WHERE scope='bot_shared'").fetchone()[0]
        self.assertEqual(self.db.execute("SELECT summary_id,state FROM memory_reconstruction_checkpoints WHERE scope='group:55555'").fetchone(),(new,'consumed'))
        self.assertIn(('group:55555',),self.db.execute('SELECT scope FROM memory_summary_origins WHERE summary_id=?',(new,)).fetchall())
        self.assertIn(('87654321',),self.db.execute('SELECT subject FROM memory_summary_people WHERE summary_id=?',(new,)).fetchall())
        self.assertEqual(self.db.execute("SELECT round_count FROM memory_reconstruction_checkpoints WHERE scope='bot_shared'").fetchone()[0],30)
    async def test_concurrent_product_edit_aborts_replacement(self):
        old=self.populate();await self.run_summary(mutate=True)
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM memory_summaries WHERE id=?',(old,)).fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_summaries WHERE scope='bot_shared'").fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM memory_semantic_batches').fetchone())

    async def test_idle_boundary_includes_37_completed_rounds(self):
        self.populate(37);await self.run_summary()
        self.assertEqual(sum('event' in msg for msg in self.calls[0]['context']),37)
        self.assertEqual(self.db.execute("SELECT round_count FROM memory_reconstruction_checkpoints WHERE scope='bot_shared'").fetchone(),(37,),str(self.db.execute('SELECT kind,detail FROM memory_checkpoint_issues').fetchall()))

    async def test_previous_checkpoint_originals_are_cleanup_only_not_model_material(self):
        self.populate();scope='bot_shared';channel='group:55555'
        checkpoint=self.db.execute("INSERT INTO memory_reconstruction_checkpoints(scope,through_round_id,round_count,epoch,state,created) VALUES(?,0,30,?,'consumed',110)",(scope,self.reflection.epoch())).lastrowid
        retired=[event_key(scope,model_json([channel,'prior-retired']))]
        self.db.execute('INSERT INTO memory_semantic_batches VALUES(?,?,?,?,?,?,?,?)',(checkpoint,scope,'prior',model_json(retired),110,'retired',110,110))
        for event,at,status in [('old',70,'deferred'),('old-terminal',80,'settled'),('fresh',115,'deferred')]:
            raw={'post_type':'message','message_type':'group','group_id':55555,'user_id':87654321,'message_id':event,'message':[{'type':'text','data':{'text':'ORIGINAL_'+event}}]}
            encoded=json.dumps(raw,ensure_ascii=False,sort_keys=True,separators=(',',':'))
            self.db.execute('INSERT INTO pipeline_work_inputs(scope,event,subject,status,payload,payload_sha,identity,addressed_self,created,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (channel,event,'87654321',status,encoded,hashlib.sha256(encoded.encode()).hexdigest(),'{}',0,at,at))
        self.db.commit();await self.run_summary()
        self.assertEqual(len(self.calls),1)
        request=model_json(self.calls[0]);self.assertNotIn('ORIGINAL_old',request);self.assertNotIn('ORIGINAL_fresh',request)
        self.assertEqual(sum('event' in msg for msg in self.calls[0]['context']),30)
        self.assertIsNotNone(self.db.execute("SELECT payload FROM pipeline_work_inputs WHERE event='old'").fetchone()[0],'no cleanup before Journal replacement')
        latest=self.db.execute('SELECT checkpoint_id,members FROM memory_semantic_batches ORDER BY checkpoint_id DESC LIMIT 1').fetchone()
        self.assertIn(event_key(scope,model_json([channel,'old-terminal'])),json.loads(latest[1]))
        audit=json.loads(self.db.execute("SELECT detail FROM memory_checkpoint_issues WHERE kind='semantic_material_recovery'").fetchone()[0])
        self.assertEqual(audit['not_adopted'],3)
        from semantic_runtime import finish_semantic_batches
        self.assertEqual(finish_semantic_batches(self.store,{},scope)['pending'],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM pipeline_work_inputs WHERE payload IS NOT NULL').fetchone()[0],0)

    async def test_checkpoint_retires_ambient_input_and_leaves_outstanding_ingress_usable(self):
        import time
        from readonly_journal import Prepared,ReadonlyJournal
        from semantic_runtime import finish_semantic_batches
        self.populate();scope='bot_shared';channel='group:55555';subject='12345678'
        cases=(('ambient','deferred',0),('mention','deferred',1),('presence','deferred',0),
               ('capacity','waiting_compression',0),('pending','pending',0))
        messages=copy.deepcopy(self.store.model_journals[scope].last.wire)
        for event,status,addressed in cases:
            msg=event_message({'scope':channel,'sender_id':subject,'event_id':event,'at':90},'raw '+event)
            self.db.execute('INSERT INTO pipeline_work_inputs(scope,event,subject,owner,status,payload,identity,addressed_self,created,observed_at) VALUES(?,?,?,?,?,?,?,?,90,90)',
                            (channel,event,subject,event,status,'raw '+event,'{}',addressed))
        self.db.execute('INSERT INTO autonomy_group_inbox VALUES(?,?,?,?,0)',(channel,'presence','raw presence',90))
        self.db.execute("INSERT INTO pipeline_events(scope,subject,event,status,reason) VALUES(?,?,?,'blocked',?)",
                        (channel,subject,'capacity','context_capacity_waiting:'+model_json([scope,0])))
        self.db.commit()
        journal=ReadonlyJournal(self.db,scope);journal.serial=1
        self.assertTrue(journal.commit(Prepared(1,None,copy.deepcopy(messages),copy.deepcopy(messages),{},1,time.time(),'original')))
        self.store.model_journals[scope]=journal
        await self.run_summary()
        prompt=model_json(self.calls[0])
        for event,_,_ in cases:self.assertNotIn('raw '+event,prompt)
        result=finish_semantic_batches(self.store,{},scope)
        self.assertEqual((result['retired'],result['pending']),(1,0),result)
        self.assertEqual(dict((event,(status,payload)) for event,status,payload in self.db.execute('SELECT event,status,payload FROM pipeline_work_inputs')),
                         {'ambient':('settled_retired_observation',None),'mention':('deferred','raw mention'),
                          'presence':('deferred','raw presence'),'capacity':('pending','raw capacity'),'pending':('pending','raw pending')})
        self.assertEqual(ReadonlyJournal(self.db,scope).last.base,messages[:1])

    async def test_compression_waits_for_accepted_dialogue_then_blocks_new_execution(self):
        import asyncio
        st=self.store;self.populate();st.active=1
        entered=asyncio.Event();finish=asyncio.Event();order=[]
        async def compress():
            async with st.compression_admission():
                order.append('compress');entered.set();await finish.wait()
        task=asyncio.create_task(compress());await asyncio.sleep(0)
        self.assertFalse(entered.is_set());self.assertFalse(st.compression_active)
        st.active=0;st.slot_changed.set();await entered.wait()
        async def later():await st.wait_compression();order.append('later')
        late=asyncio.create_task(later());await asyncio.sleep(0)
        self.assertEqual(order,['compress']);finish.set();await task;await late
        self.assertEqual(order,['compress','later']);self.assertIsNone(st.model_writer.owner)

    async def test_cancelled_compression_releases_existing_writer_and_wakes_ingress(self):
        import asyncio
        st=self.store;entered=asyncio.Event()
        async def compress():
            async with st.compression_admission():entered.set();await asyncio.Event().wait()
        task=asyncio.create_task(compress());await entered.wait();task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertFalse(st.compression_active);self.assertIsNone(st.model_writer.owner)

    async def test_existing_native_queue_waits_after_due_compression_without_losing_input(self):
        import asyncio
        st=self.store;entered=asyncio.Event()
        self.db.execute("INSERT INTO pipeline_work_inputs(scope,event,status,payload) VALUES('private:12345678','queued','queued','reliable queued input')");self.db.commit()
        async def compress():
            async with st.compression_admission():entered.set()
        task=asyncio.create_task(compress());await asyncio.sleep(0)
        await task;self.assertTrue(entered.is_set())
        self.assertEqual(self.db.execute("SELECT status,payload FROM pipeline_work_inputs WHERE event='queued'").fetchone(),('queued','reliable queued input'))

    async def test_autonomous_receipt_settlement_remains_owned_after_model_release(self):
        import asyncio
        from autonomous_runtime import AutonomousRuntime
        st=self.store;runtime=AutonomousRuntime.__new__(AutonomousRuntime)
        runtime.settings={'bot':{}};runtime.store=lambda *_:st
        finishing=asyncio.Event();release=asyncio.Event();compressed=asyncio.Event()
        async def settle(*_):
            finishing.set();await release.wait()
            await st.wait_compression() # nested boundary of the already admitted Work
            return {'status':'completed'}
        runtime._execute_admitted=settle
        owner=asyncio.create_task(runtime.execute('bot',{'work':{},'action':{}}))
        await finishing.wait();self.assertEqual(st.active,0);self.assertIsNone(st.model_writer.owner)
        async def compress():
            async with st.compression_admission():compressed.set()
        compression=asyncio.create_task(compress());await asyncio.sleep(0)
        self.assertFalse(compressed.is_set())
        release.set();await asyncio.wait_for(asyncio.gather(owner,compression),2)
        self.assertTrue(compressed.is_set());self.assertEqual(st.execution_tasks,set())

    async def test_manual_request_queues_after_existing_native_reflection(self):
        import asyncio
        self.populate();gate=asyncio.Event()
        async def preceding():await gate.wait();raise RuntimeError('preceding recorded failure')
        self.reflection.task=asyncio.create_task(preceding())
        self.reflection.binding=({'memory':True,'memorySummary':True,'naturalConversation':False},summary_provider(lambda **kw: None),lambda:True,self.metrics,contextvars.ContextVar('queued',default=None))
        async def chat(**kwargs):
            from types import SimpleNamespace as NS
            return NS(completion_text=model_json({'summary':'正常完成'}))
        self.reflection.binding=(self.reflection.binding[0],summary_provider(chat),*self.reflection.binding[2:])
        result=self.reflection.force_compress_once(request_id='queued-after-native',administrator='operator',allow_partial=True)
        self.assertEqual(result,{'started':True,'reason':'queued'})
        queued=self.reflection.task;await asyncio.sleep(0);self.assertFalse(queued.done());gate.set()
        self.assertTrue((await queued)['ok'])
    def test_dependency_ignores_indexes_but_fences_semantic_people(self):
        old=self.populate();before=self.reflection.context_dependency([old],'bot_shared')
        self.db.execute("UPDATE memory_summaries SET sources='[]' WHERE id=?",(old,))
        self.assertEqual(self.reflection.context_dependency([old],'bot_shared'),before)
        self.db.execute('INSERT INTO memory_summary_people VALUES(?,?)',(old,'11111111'))
        self.assertNotEqual(self.reflection.context_dependency([old],'bot_shared'),before)


class SharedCollectionProviderWire(unittest.IsolatedAsyncioTestCase):
    # Use the existing pinned real SDK/HTTP fixture, without inheriting its
    # unrelated test methods or replacing Provider serialization with a stub.
    from semantic_provider_wire_test import SemanticProviderWire as _Fixture
    asyncSetUp=_Fixture.asyncSetUp
    asyncTearDown=_Fixture.asyncTearDown
    summarize=_Fixture.summarize
    async def test_full_shared_collection_reaches_actual_provider_http_once(self):
        db=self.store.db;r=self.store.reflection;r.shared_context=True;r.checkpoint_callback=None
        wire=[{'role':'system','content':'immutable platform'}]
        for i in range(30):
            message=event_message({'scope':'private:12345678','sender_id':'12345678','event_id':str(i),'at':100+i},'新批正文'+str(i))
            key=model_json(['private:12345678',str(i)]);items=summary_material.snapshots([message,{'role':'assistant','content':'已发'}],'bot_shared',db=db)
            r.record('bot_shared','12345678',key,'显示文本','已发',now=100+i,materials=items)
            wire.extend([message,{'role':'assistant','content':'已发'}])
        # This message was actually adopted by the main request. The separate
        # archive below must never become an alternative compression source.
        original='LEGACY_FULL_TEXT_BEGIN_'+('不可截断的旧会话原始材料'*130)+'_LEGACY_FULL_TEXT_END'
        message=event_message({'scope':'group:55555','sender_id':'87654321','event_id':'old-group','at':50},[
            {'type':'text','text':original},{'type':'image_url','image_url':{'url':self.image}},
            {'type':'future_content','value':{'opaque':'EXACT_UNKNOWN_CONTENT'}}])
        wire[1:1]=[message]
        commit_journal(self.store,'bot_shared',wire)
        value={'scope':model_json('group:55555'),'base':[message],'wire':[message],'state':{}}
        encoded,blobs=journal_storage.encode(value)
        db.executescript('CREATE TABLE memory_checkpoint_archives(scope,version,payload,sha); CREATE TABLE IF NOT EXISTS fishbot_readonly_journal_blobs(scope,sha,data,PRIMARY KEY(scope,sha));')
        for digest,raw in blobs.items():db.execute('INSERT INTO fishbot_readonly_journal_blobs VALUES(?,?,?)',(value['scope'],digest,raw))
        db.execute('INSERT INTO memory_checkpoint_archives VALUES(?,?,?,?)',(value['scope'],2,encoded,hashlib.sha256(encoded.encode()).hexdigest()))
        db.execute('INSERT INTO memory_summaries(scope,text,sources,updated) VALUES(?,?,?,?)',('group:55555','LEGACY_SUMMARY_BODY_FULL','["OBSOLETE_SOURCE_INDEX"]',60));db.commit()
        db.execute("INSERT INTO social_samples(scope,event,subject,text,created) VALUES('group:55555','orphan-sample','87654321','ACTUAL_ORPHAN_SAMPLE_NOT_A_COMPLETE_ORIGINAL',55)")
        db.commit()
        await self.summarize();self.assertEqual(len(self.requests),1)
        wire=model_json(self.requests[0]['messages']);self.assertIn(original,wire);self.assertIn('LEGACY_SUMMARY_BODY_FULL',wire);self.assertNotIn('OBSOLETE_SOURCE_INDEX',wire)
        images=[p['image_url']['url'] for m in self.requests[0]['messages'] if isinstance(m.get('content'),list) for p in m['content'] if p.get('type')=='image_url']
        self.assertEqual(images,[self.image])
        self.assertEqual(model_json(self.requests[0]).count(self.image),1,'no duplicate base64 in JSON text')
        self.assertIn('image_ref',wire);self.assertIn('EXACT_UNKNOWN_CONTENT',wire)
        self.assertEqual(db.execute('SELECT payload,sha FROM memory_checkpoint_archives').fetchone(),(encoded,hashlib.sha256(encoded.encode()).hexdigest()))
        self.assertNotIn('ACTUAL_ORPHAN_SAMPLE_NOT_A_COMPLETE_ORIGINAL',wire)
        self.assertEqual(db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone()[0],30)


if __name__=='__main__':unittest.main()
