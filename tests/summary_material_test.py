"""Real SQLite reflection and model-history projection; no live API or QQ sends."""
import asyncio,contextvars,copy,json,sys,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]
import summary_material as material
from behavior import BehaviorStore
from semantic_batch import event_key
from semantic_runtime import finish_semantic_batches
from readonly_journal import ReadonlyJournal,Prepared

SCOPE='private:12345678'
def message(event='1',scope=SCOPE,image=False):
    parts=[{'type':'text','text':material.SOURCE+json.dumps({'scope':scope,'sender_id':'12345678','event_id':event})+'\n看这个'},
           {'type':'text','text':'<Quoted Message>其他人: 喜欢红茶</Quoted Message>'}]
    if image:parts.append({'type':'image_url','image_url':{'url':'data:image/png;base64,YQ=='}})
    return {'role':'user','content':parts}

from summary_stream_fixture import summary_provider

class ProjectionTests(unittest.TestCase):
    def test_incomplete_view_references_only_attached_images_without_changing_original_blocks(self):
        image='data:image/png;base64,YQ=='
        items=[{'event':'source','images':[image],'available_observations':[[{'role':'user','content':[
            {'type':'image_url','image_url':{'url':image,'detail':'high'},'future':'preserved'},
            {'type':'image_url','image_url':{'url':'https://not-attached.invalid/image'}},
            {'type':'image_url','image_url':'unknown-shape'},
            {'type':'future_content','value':{'opaque':'exact'}}]}]]}]
        original=copy.deepcopy(items);view=material.incomplete_view(items)
        self.assertEqual(items,original);self.assertNotIn('images',view[0])
        content=view[0]['available_observations'][0][0]['content']
        self.assertEqual(content[0],{'type':'image_ref','id':material.hashlib.sha256(image.encode()).hexdigest(),'image_url':{'detail':'high'},'future':'preserved'})
        self.assertEqual(content[1:],items[0]['available_observations'][0][0]['content'][1:])
        self.assertNotIn(image,material.model_json(view))

    def test_storage_view_is_detached_idempotent_and_preserves_provenance(self):
        item=material.snapshots([message(image=True)],'bot_shared')[0]
        secret='sk-abcdefghijklmnop'
        settlement={'status':'sent','attempted':1,'confirmed':1,'planned':1,'confirmed_messages':1}
        owner={'source_scope':SCOPE,'event_id':'1','sender_id':'12345678','settlement':settlement}
        item.update(version=3,text=item['text']+' '+secret,reply='Bearer fixture_token',native_reply=secret,
            tools=[{'id':'c','name':'read','arguments':secret,'result':'Bearer fixture_token'}],
            native_outputs=[{'role':'assistant','owner':owner,'text':secret}],input_settlement=settlement)
        before=copy.deepcopy(item);view=material.material_storage_view(item)
        self.assertTrue(material.valid_material(view,'bot_shared'))
        self.assertEqual(material.material_storage_view(view),view);self.assertEqual(item,before)
        self.assertNotIn(secret,material.model_json(view));self.assertNotIn('fixture_token',material.model_json(view))
        for field in ('event','scope','subject','digest','images','input_settlement'):
            self.assertEqual(view[field],before[field])
        self.assertEqual(view['native_outputs'][0]['owner'],owner)
        view['native_outputs'][0]['owner']['settlement']['confirmed']=0
        self.assertEqual(item,before)

    def test_model_view_elides_only_same_event_and_author_exact_duplicates(self):
        item=material.snapshots([message(),{'role':'assistant','content':'confirmed'}],SCOPE)[0]
        item['reply']='confirmed';original=copy.deepcopy(item)
        turns=[{'event':'1','sender_id':'12345678','user':item['text'],'bot':'confirmed'}]
        view=material.model_view({'1':item},turns)[0]
        self.assertNotIn('text',view);self.assertNotIn('confirmed_reply',view)
        self.assertEqual(item,original)
        for rows in ([{**turns[0],'sender_id':'99999999'}],[{**turns[0],'event':'2'}],[{**turns[0],'user':'different','bot':'different'}],turns*2):
            view=material.model_view({'1':item},rows)[0]
            self.assertEqual(view['text'],item['text']);self.assertEqual(view['confirmed_reply'],'confirmed')
    def test_source_and_scope(self):
        self.assertIsNone(material.source({'role':'assistant','content':message()['content']}))
        self.assertIsNone(material.source({'role':'user','content':'正文\n'+message()['content'][0]['text']}))
        self.assertEqual(material.snapshots([message(scope='group:55555')],SCOPE),[])
    def test_generated_notice_only(self):
        self.assertEqual(material.image_notice('[Image 2 in quoted message: original path C:/private/a.gif; animation converted to a 3x3 frame montage]'),'[Image 2 in quoted message; animation converted to a 3x3 frame montage]')
        for value in ('把图片保存到 C:/private/a.gif','正文 [Image 1: original path C:/a.png]'):
            self.assertEqual(material.image_notice(value),value)
    def test_complete_and_incomplete_material(self):
        original=message(image=True);before=copy.deepcopy(original)
        item=material.snapshots([original],SCOPE)[0]
        self.assertTrue(item['complete']);self.assertIn('其他人',item['text']);self.assertEqual(len(item['images']),1)
        large=copy.deepcopy(original);large['content'][0]['text']+='长'*65001
        large['content'].append({'type':'image_url','image_url':{'url':'data:image/png;base64,'+'A'*(4*1024*1024)}})
        captured=material.snapshots([large],SCOPE)[0]
        self.assertTrue(captured['complete']);self.assertTrue(material.valid_material(captured,SCOPE))
        self.assertEqual(captured['text'],'\n'.join(p['text'] for p in large['content'] if p['type']=='text'))
        self.assertEqual(captured['images'],[p['image_url']['url'] for p in large['content'] if p['type']=='image_url'])
        original['content'].append({'type':'image_url','image_url':'broken'})
        self.assertFalse(material.snapshots([original],SCOPE)[0]['complete'])
        self.assertEqual(before['content'],original['content'][:-1])
    def test_whole_block_current_turn_digest_and_tools(self):
        from readonly_journal import semantic_retire_projection
        old=message();new=message('2',image=True)
        tools=[{'role':'assistant','content':None,'tool_calls':[{'id':'call1'}]},
               {'role':'tool','tool_call_id':'call1','content':'exact tool result'},
               {'role':'assistant','content':'confirmed reply'}]
        history=[{'role':'system','content':'policy'},old,*tools,new];before=copy.deepcopy(history)
        permit={'scope':SCOPE,'semanticBatch':True,'batchMembers':[event_key(SCOPE,'1')]}
        self.assertEqual(semantic_retire_projection(history,permit),[history[0],new])
        self.assertEqual(semantic_retire_projection(history,{**permit,'scope':'group:55555'}),history)
        self.assertEqual(semantic_retire_projection(history,{**permit,'batchMembers':[event_key(SCOPE,'2')]}),history[:-1])
        self.assertEqual(history,before,'member projection cannot mutate the supplied Journal or media')
        self.assertFalse(hasattr(material,'project_history'),'retired per-event Coverage cannot become an alternate history editor')

class ReflectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.db=self.store.db
        self.var=contextvars.ContextVar('summary_test',default=None)
        self.journal=ReadonlyJournal(self.db,SCOPE)
        self.store.model_journals[SCOPE]=self.journal
        self.history=[{'role':'system','content':'unchanged tenant System'}]
    def tearDown(self):self.store.close();self.tmp.cleanup()
    async def test_old_pending_is_cleanup_only_without_counting_as_new_round(self):
        self.add()
        held=material.snapshots([message('old-held')],SCOPE)[0]
        self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(SCOPE,'12345678','old-held',held['text'],'',0))
        self.db.execute('INSERT INTO memory_round_material VALUES(?,?,?,?)',(SCOPE,'old-held','12345678',json.dumps(held)))
        self.db.commit()
        seen=[]
        async def chat(**kw):
            seen.append(json.loads(kw['prompt']))
            return NS(completion_text=json.dumps({'summary':'本批经历'}))
        self.start(chat);await self.drain()
        self.assertTrue(seen)
        self.assertNotIn('old-held',json.dumps(seen[0]))
        self.assertEqual(sum('event' in msg for msg in seen[0]['context']),30)
        self.assertIsNotNone(self.db.execute('SELECT material FROM memory_round_material WHERE event=?',('old-held',)).fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_hold_rounds'").fetchone())
        self.assertEqual(self.db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone()[0],30)
        self.assert_member('old-held')
        self.finish()
        self.assertIsNone(self.db.execute('SELECT material FROM memory_round_material WHERE event=?',('old-held',)).fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_hold_rounds'").fetchone())
    def add(self,image=False,start=0):
        for i in range(start,start+30):
            msg=message(str(i),image=image)
            self.record(SCOPE,'12345678',str(i),'看这个','已回复',materials=material.snapshots([msg],SCOPE))
    def record(self,scope,person,event,question,answer,*,materials):
        from summary_stream_fixture import commit_journal
        item=materials[0]
        content=[{'type':'text','text':item['text']}]+[{'type':'image_url','image_url':{'url':image}} for image in item['images']]
        self.history.extend([{'role':'user','content':content},{'role':'assistant','content':item.get('native_reply') or answer}])
        self.store.reflection.record(scope,person,event,question,answer,materials=materials)
        self.journal=commit_journal(self.store,scope,self.history)
    async def drain(self):
        for _ in range(8):
            task=self.store.reflection.task
            if task:await task
            await asyncio.sleep(0)
            if self.store.reflection.task is task:break
    def start(self,chat):
        return self.store.reflection.maybe_start(SCOPE,{'memory':True,'memorySummary':True,'summaryRounds':30},summary_provider(chat),lambda:True,{},self.var)
    def assert_member(self,event):
        rows=self.db.execute('SELECT members FROM memory_semantic_batches WHERE scope=?',(SCOPE,)).fetchall()
        self.assertTrue(any(event_key(SCOPE,event) in json.loads(raw) for raw, in rows),event)
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone(),'semantic replacement uses a batch permit, never per-event Coverage')
    def finish(self):
        history=[{'role':'system','content':'unchanged tenant System'}]
        for event,raw in self.db.execute('SELECT event,material FROM memory_round_material WHERE scope=? ORDER BY rowid',(SCOPE,)):
            item=json.loads(raw);history.append({'role':'user','content':item['text']})
            if item.get('native_reply') or item.get('reply'):history.append({'role':'assistant','content':item.get('native_reply') or item['reply']})
        current=message('not-compressed-current-'+str(self.journal.serial));history.append(current)
        self.journal.serial+=1
        prepared=Prepared(self.journal.serial,None,copy.deepcopy(history),copy.deepcopy(history),{},1,time.time(),'fixture')
        self.assertTrue(self.journal._persist(prepared));self.journal.last=prepared
        result=finish_semantic_batches(self.store,{},SCOPE)
        self.assertEqual(result['pending'],0,result)
        self.assertEqual(self.journal.last.base[0],history[0]);self.assertIn(current,self.journal.last.base)
        self.history=copy.deepcopy(self.journal.last.base)
        return result
    async def test_success_batch_permits_persist_rollup_retirement_and_forget(self):
        prompts=[]
        async def chat(**kw):
            prompts.append(json.loads(kw['prompt']));return NS(completion_text=json.dumps({'summary':'长期背景：12345678喜欢红茶'}) if '最多1500' in kw['system_prompt'] else json.dumps({'summary':'引用中其他人喜欢红茶，不是12345678。'}))
        for start in (0,30,60):
            self.add(start=start)
            if start==0:self.start(chat)
            else:self.store.reflection.retry()
            await self.drain()
            self.finish()
        batches=self.db.execute('SELECT members,state FROM memory_semantic_batches').fetchall()
        self.assertEqual(len(batches),3);self.assertEqual([len(json.loads(raw)) for raw,_ in batches],[30,31,31]);self.assertTrue(all(state=='retired' for _,state in batches))
        self.assertEqual(self.db.execute('SELECT round_count FROM memory_reconstruction_checkpoints ORDER BY id').fetchall(),[(30,),(30,),(30,)])
        self.assert_member('0');self.assert_member('89')
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],0)
        self.assertIn('其他人',json.dumps(prompts[0]['context'],ensure_ascii=False))
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
        self.store.close();self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.db=self.store.db
        self.assertEqual(self.db.execute("SELECT count(*) FROM memory_semantic_batches WHERE state='retired'").fetchone()[0],3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],0)
        from memory_reflection import invalidate
        invalidate(self.db,SCOPE,'12345678');self.db.commit()
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())

    async def test_only_exact_successful_30_round_summary_mints_single_use_permit(self):
        async def summarize(**kw):return NS(completion_text=json.dumps({'summary':'30轮已成功整理的真实摘要'}))
        for index in range(30):
            self.record(SCOPE,'12345678',f'checkpoint-{index}',f'真实问题{index}',f'已确认回复{index}',materials=material.snapshots([message(f'checkpoint-{index}')],SCOPE))
        self.assertTrue(self.store.reflection.maybe_start(SCOPE,{'memorySummary':True,'summaryRounds':30,'naturalConversation':False},summary_provider(summarize),lambda:True,{},self.var))
        await self.drain()
        row=self.db.execute('SELECT round_count,state,summary_id FROM memory_reconstruction_checkpoints WHERE scope=?',(SCOPE,)).fetchone()
        self.assertEqual(row[:2],(30,'available'));self.assertIsNotNone(row[2])
        permit=self.store.reflection.reserve_context_reconstruction(SCOPE,'failed-candidate',[row[2]])
        self.assertIsNotNone(permit);self.assertTrue(self.store.reflection.settle_context_reconstruction(permit,False))
        self.assertTrue(permit['semanticBatch']);self.assertEqual(len(permit['batchMembers']),30)
        retry=self.store.reflection.reserve_context_reconstruction(SCOPE,'successful-candidate',[row[2]])
        self.assertIsNotNone(retry);self.assertTrue(self.store.reflection.settle_context_reconstruction(retry,True))
        self.assertEqual(self.db.execute('SELECT state FROM memory_reconstruction_checkpoints WHERE scope=?',(SCOPE,)).fetchone()[0],'consumed')
        self.assertIsNone(self.store.reflection.reserve_context_reconstruction(SCOPE,'replay',[row[2]]))
        self.assertIsNone(self.store.reflection.reserve_context_reconstruction('private:87654321','unrelated-scope',[row[2]]))
        self.assertIsNone(self.store.reflection.reserve_context_reconstruction(SCOPE,'unshown-summary',[row[2]+1000]))

    async def test_summary_commit_fences_inflight_scope_even_if_prior_rows_survive(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def summarize(**kw):
            entered.set();await release.wait()
            return NS(completion_text=json.dumps({'summary':'本会话30轮完成的新摘要'}))
        for index in range(30):self.record(SCOPE,'12345678',f'fence-{index}','真实问题','已确认答复',materials=material.snapshots([message(f'fence-{index}')],SCOPE))
        before=self.store.reflection.context_dependency([],SCOPE)
        unrelated=self.store.reflection.context_dependency([],'private:87654321')
        self.assertTrue(self.store.reflection.maybe_start(SCOPE,{'memorySummary':True,'summaryRounds':30,'naturalConversation':False},summary_provider(summarize),lambda:True,{},self.var))
        await asyncio.wait_for(entered.wait(),2)
        self.assertEqual(before,self.store.reflection.context_dependency([],SCOPE))
        release.set();await self.drain()
        self.assertNotEqual(before,self.store.reflection.context_dependency([],SCOPE))
        self.assertEqual(unrelated,self.store.reflection.context_dependency([],'private:87654321'))

    def test_foreign_summary_never_selects_its_scope_for_the_request_checkpoint(self):
        foreign='group:55555'
        identifier=self.db.execute('INSERT INTO memory_summaries(scope,text,sources,updated) VALUES(?,?,?,?)',(foreign,'跨会话有来源记忆','[]',1)).lastrowid
        self.db.commit()
        with_scope=self.store.reflection.context_dependency([identifier],SCOPE)
        without_scope=self.store.reflection.context_dependency([identifier])
        self.db.execute('INSERT INTO memory_reflection_progress(scope,summary_watermark,insight_watermark) VALUES(?,30,30)',(foreign,));self.db.commit()
        self.assertEqual(with_scope,self.store.reflection.context_dependency([identifier],SCOPE))
        self.assertEqual(without_scope,self.store.reflection.context_dependency([identifier]))
        self.db.execute('INSERT INTO memory_reflection_progress(scope,summary_watermark,insight_watermark) VALUES(?,30,30)',(SCOPE,));self.db.commit()
        self.assertNotEqual(with_scope,self.store.reflection.context_dependency([identifier],SCOPE))
        self.assertEqual(without_scope,self.store.reflection.context_dependency([identifier]))

    async def test_web_save_never_mints_a_journal_license(self):
        # R1: an authenticated config save proves who saved configuration,
        # never a mandate to retire committed model history. A web save mints
        # no permit at all — no kind, no scope binding, no replay semantics.
        proof={'permitId':'audit-123','revision':19,'contextScope':'private:12345678'}
        self.assertIsNone(self.store.reflection.reserve_context_reconstruction('private:12345678','first',[],proof))
        self.assertIsNone(self.store.reflection.reserve_context_reconstruction('private:12345678','retry',[],proof))
        other_scope={**proof,'contextScope':'private:99999999'}
        self.assertIsNone(self.store.reflection.reserve_context_reconstruction('private:12345678','other-scope',[],other_scope))
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_web_context_permits'").fetchone())

    @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
    async def test_29_round_does_not_mint_and_failure_degrades_only_at_a_legal_checkpoint(self):
        async def summarize(**kw):return NS(completion_text=json.dumps({'summary':'ordinary summary'}))
        # The converged contract: a 29-round batch is not even scheduled, and
        # it certainly never mints (B package).
        for index in range(29):self.record(SCOPE,'12345678',f'ordinary-{index}',f'真问题{index}',f'已确认{index}',materials=material.snapshots([message(f'ordinary-{index}')],SCOPE))
        self.assertFalse(self.store.reflection.maybe_start(SCOPE,{'memorySummary':True,'summaryRounds':30,'naturalConversation':False},summary_provider(summarize),lambda:True,{},self.var))
        await self.drain()
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],0)
        for index in range(30):self.record(SCOPE,'12345678',f'failed-{index}',f'问题{index}',f'回复{index}',materials=material.snapshots([message(f'failed-{index}')],SCOPE))
        calls=[]
        async def fail(**kw):calls.append(kw);raise RuntimeError('offline fixture failure')
        self.assertTrue(self.store.reflection.maybe_start(SCOPE,{'memorySummary':True,'summaryRounds':30,'naturalConversation':False},summary_provider(fail),lambda:True,{},self.var))
        await self.drain()
        self.assertEqual(len(calls),1,'a generic non-transport failure must not repeat an identical request')
        self.assertEqual(self.db.execute('SELECT round_count,state FROM memory_reconstruction_checkpoints').fetchone(),(59,'available'))
        audit=json.loads(self.db.execute("SELECT counts FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()[0])
        self.assertEqual(audit['degradation']['rounds'],59)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],59,'originals remain until licensed Journal replacement')
    async def test_failed_vision_keeps_rounds_and_no_coverage(self):
        self.add(image=True)
        async def chat(**kw):raise RuntimeError('vision failed')
        self.start(chat);await self.drain()
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)
    async def test_unadopted_private_material_is_only_retired_at_next_checkpoint(self):
        self.add(start=100)
        old=material.snapshots([message('old')],SCOPE)[0]
        self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(SCOPE,'12345678','old','旧引用','旧的确认回复',time.time()-60))
        self.db.execute('INSERT INTO memory_round_material VALUES(?,?,?,?)',(SCOPE,'old','12345678',json.dumps(old)));self.db.commit()
        prompts=[]
        async def chat(**kw):prompts.append(json.loads(kw['prompt']));return NS(completion_text=json.dumps({'summary':'旧引用及本批真实对话一起整理'}))
        self.start(chat);await self.drain()
        self.assertNotIn('old',{r['event'] for r in prompts[0]['context'] if 'event' in r})
        self.assertNotIn('旧引用',json.dumps(prompts[0],ensure_ascii=False))
        self.assert_member('old')
        self.assertEqual(len(json.loads(self.db.execute('SELECT members FROM memory_semantic_batches').fetchone()[0])),31)
        self.finish()
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_pending').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],0)
    async def test_deduplicated_vision_and_late_epoch(self):
        self.add(image=True);calls=[];images=[]
        async def chat(**kw):
            data=json.loads(kw['prompt']);calls.append(data);images.append(kw.get('image_urls',[]))
            return NS(completion_text=json.dumps({'summary':'图中有红茶，引用来自其他人。'}))
        self.start(chat);await self.drain()
        self.assertEqual(len(calls),1);self.assertEqual(images[0],['data:image/png;base64,YQ=='])
        self.assertEqual(sum(part.get('type')=='image_ref' for msg in calls[0]['context'] for part in msg.get('content') or [] if isinstance(part,dict)),30)
        self.assert_member('0');self.finish()
        self.add(image=True,start=30)
        entered=asyncio.Event();release=asyncio.Event()
        async def delayed(**kw):entered.set();await release.wait();return await chat(**kw)
        self.store.reflection.binding=None;self.start(delayed)
        await entered.wait()
        # Advance only the configuration epoch. Explicit forgetting also
        # deletes source material and would mask whether a stale job kept it.
        self.db.execute('UPDATE memory_reflection_control SET epoch=epoch+1 WHERE id=1');self.db.commit();release.set()
        # A stale unified summary result is discarded before its transaction;
        # cancellation is an implementation detail, not retirement evidence.
        await self.drain()
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_semantic_batches').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],30)
    def test_redaction_and_budget_never_create_false_proof(self):
        msg=message();msg['content'][1]['text']='key sk-abcdefghijklmnop'
        self.record(SCOPE,'12345678','1','q','a',materials=material.snapshots([msg],SCOPE))
        raw=self.db.execute('SELECT material FROM memory_round_material').fetchone()[0]
        self.assertNotIn('sk-abcdefghijklmnop',raw)
        self.assertEqual(json.loads(raw)['digest'],material.digest(msg))
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())
    async def test_full_confirmed_reply_is_not_silently_cut_to_800(self):
        long_reply='真实内容。'*200+'这是末尾的重要更正'
        self.record(SCOPE,'12345678','long','问题',long_reply,materials=material.snapshots([message('long')],SCOPE))
        self.add(start=100)
        prompts=[]
        async def chat(**kw):prompts.append(json.loads(kw['prompt']));return NS(completion_text=json.dumps({'summary':'保留末尾的重要更正'}))
        self.start(chat);await self.drain()
        self.assertIn({'role':'assistant','content':long_reply},prompts[0]['context'])
        self.assertEqual(json.dumps(prompts[0],ensure_ascii=False).count(long_reply),1)
        self.assert_member('long');self.finish()
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_round_material WHERE event='long'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_round_material WHERE event='129'").fetchone())

    async def test_stale_before_background_start_never_calls_provider(self):
        self.add();calls=[];current=True
        async def chat(**kw):calls.append(kw);return NS(completion_text='must not be called')
        self.store.reflection.maybe_start(SCOPE,{'memory':True,'memorySummary':True,'summaryRounds':30},summary_provider(chat),lambda:current,{},self.var)
        current=False
        await self.drain()
        self.assertEqual(calls,[]);self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)

    async def test_material_contract_rejects_wrong_scope_shape_and_future_version(self):
        self.add();item=json.loads(self.db.execute('SELECT material FROM memory_round_material LIMIT 1').fetchone()[0])
        self.assertTrue(material.valid_material(item,SCOPE))
        legacy=dict(item);legacy.pop('version');self.assertTrue(material.valid_material(legacy,SCOPE))
        for key,value in [('complete','yes'),('version',2),('version',999),('subject','87654321'),('scope','group:55555'),('images',['file:///private/file']),('digest','not-a-digest'),('native_reply',22),('unexpected','hidden unhandled content')]:
            invalid={**item,key:value};self.assertFalse(material.valid_material(invalid,SCOPE))
        # Unknown capture formats cannot become trusted complete originals.
        # Their scope-bound pending fragments can still enter a lawful batch.
        event=item['event'];self.db.execute('UPDATE memory_round_material SET material=? WHERE scope=? AND event=?',(json.dumps({**item,'version':999}),SCOPE,event));self.db.commit()
        calls=[]
        async def chat(**kw):calls.append(kw);return NS(completion_text=json.dumps({'summary':'按现存片段整理，原文格式不可读取'}))
        self.start(chat);await self.drain()
        self.assertEqual(len(calls),1);self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())
        prompt=json.loads(calls[0]['prompt'])
        self.assertEqual(sum('event' in msg for msg in prompt['context']),30)
        self.assertNotIn('incomplete_material',prompt)
        self.assert_member(event)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)

    async def test_native_view_and_confirmed_delivery_are_distinct_in_complete_batch(self):
        old=message('native-difference')
        self.record(SCOPE,'12345678','native-difference','看这个','协议实际投递文本',materials=material.snapshots([old],SCOPE))
        native=[old,{'role':'assistant','content':'模型历史原文，包含后续被格式处理的内容'}]
        material.remember(self.db,SCOPE,material.snapshots(native,SCOPE));self.db.commit()
        saved=json.loads(self.db.execute('SELECT material FROM memory_round_material WHERE event=?',('native-difference',)).fetchone()[0])
        self.assertEqual(saved['reply'],'协议实际投递文本');self.assertEqual(saved['native_reply'],native[1]['content'])
        self.history[-1]=native[1]
        self.add(start=100);prompts=[]
        async def chat(**kw):prompts.append(json.loads(kw['prompt']));return NS(completion_text=json.dumps({'summary':'按各自来源整理投递文本和模型历史'}))
        self.start(chat);await self.drain()
        self.assertIn(native[1],prompts[0]['context'])
        self.assertNotIn('协议实际投递文本',json.dumps(prompts[0],ensure_ascii=False))
        self.assert_member('native-difference');self.finish()
        self.assertNotIn(native[1],self.journal.last.base)
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_round_material WHERE event='native-difference'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM memory_round_material WHERE event='129'").fetchone())

if __name__=='__main__':unittest.main()
