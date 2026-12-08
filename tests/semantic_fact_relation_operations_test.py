"""Existing summary writer's explicit semantic decisions, with SQLite CAS fences."""
import contextvars
import asyncio
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'adapters/astrbot'))
from behavior import BehaviorStore
from companion_insights import apply_semantic_memory, snapshot
from memory_scope import fact_rows
from memory_operation_audit import Audit,forget as forget_audit
from unittest.mock import patch

SCOPE='bot_shared'
PERSON='12345678'
CFG={'memory':True,'memoryAutoCapture':True,'selfDevelopment':True}


from summary_stream_fixture import summary_provider

class SemanticFactRelationOperations(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.store=BehaviorStore(Path(self.temp.name)/'behavior.sqlite')
        self.db=self.store.db
        self.payload=[{'event':'real-batch-event','sender_id':PERSON,
                       'user':'最近慢慢改喝咖啡了，之前的口味也已经过时。','bot':'知道了。',
                       'source':{'scope':'private:'+PERSON,'sender_id':PERSON}}]

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def remember(self,name,value,scope='private:'+PERSON,at=1):
        self.store.memory.remember(scope,PERSON,name,value,'explicit-'+name,at)
        self.db.commit()

    def before(self):
        return snapshot(self.db,SCOPE,{PERSON},CFG)

    def operation(self,before,op,name,**fields):
        expected=[r for r in before['memory_state']['facts'] if r['name']==name]
        return {'op':op,'scope':SCOPE,'subject':PERSON,'name':name,'expected':expected,**fields}

    def apply(self,before,**data):
        return apply_semantic_memory(self.db,self.store.memory,SCOPE,CFG,self.payload,data,before,now=100)

    def test_explicit_old_priority_can_be_revised_by_batch_semantics_without_quote(self):
        self.remember('饮料偏好','红茶')
        before=self.before()
        self.assertEqual(before['memory_state']['facts'][0]['origin'],'explicit')
        operation=self.operation(before,'revise','饮料偏好',value='咖啡',importance=.9)
        with self.db:self.assertEqual(self.apply(before,fact_operations=[operation]),1)
        rows=fact_rows(self.db,SCOPE,PERSON)
        self.assertEqual([(r[0],r[1],r[7]) for r in rows],[('饮料偏好','咖啡','semantic')])
        old=self.db.execute('SELECT active FROM facts WHERE value=?',('红茶',)).fetchone()
        self.assertEqual(old,(0,))
        self.assertTrue(rows[0][2].startswith('semantic:'))
        self.assertNotIn('real-batch-event',rows[0][2])

    def test_merge_weaken_and_forget_use_existing_fact_history_and_metadata(self):
        self.remember('口味','清淡')
        self.remember('早餐','清粥')
        before=self.before()
        merge={'op':'merge','scope':SCOPE,'subject':PERSON,'name':'饮食习惯',
               'expected':before['memory_state']['facts'],'value':'偏好清淡早餐','importance':.7}
        with self.db:self.assertEqual(self.apply(before,fact_operations=[merge]),1)
        self.assertEqual([(r[0],r[1]) for r in fact_rows(self.db,SCOPE,PERSON)],[('饮食习惯','偏好清淡早餐')])
        before=self.before()
        with self.db:self.assertEqual(self.apply(before,fact_operations=[self.operation(before,'weaken','饮食习惯',importance=.2,kind='state')]),1)
        row=fact_rows(self.db,SCOPE,PERSON)[0]
        self.assertEqual((row[5],row[6]),('state',.2))
        before=self.before()
        with self.db:self.assertEqual(self.apply(before,fact_operations=[self.operation(before,'forget','饮食习惯')]),1)
        self.assertEqual(fact_rows(self.db,SCOPE,PERSON),[])
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_blocks').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM facts WHERE active=0').fetchone()[0],4)

    def test_add_has_no_four_item_limit_and_needs_exact_absence(self):
        before=self.before()
        operations=[self.operation(before,'add',f'偏好{i}',value=f'新认知{i}') for i in range(8)]
        with self.db:self.assertEqual(self.apply(before,fact_operations=operations),8)
        self.assertEqual(len(fact_rows(self.db,SCOPE,PERSON)),8)
        self.assertEqual(json.loads(json.dumps(self.before()['memory_state'])),self.before()['memory_state'])

    def test_human_hard_forget_and_value_correction_fences_cannot_be_lifted(self):
        from memory_scope import record_correction
        self.remember('饮料偏好','红茶')
        self.store.memory.observe(SCOPE,PERSON,'忘记:饮料偏好','forget',2)
        record_correction(self.db,SCOPE,PERSON,'旧偏好','可乐','corrected',now=2)
        self.db.commit()
        before=self.before()
        operations=[self.operation(before,'add','饮料偏好',value='咖啡'),self.operation(before,'add','新字段',value='可乐')]
        with self.db:self.assertEqual(self.apply(before,fact_operations=operations),0)
        self.assertEqual(fact_rows(self.db,SCOPE,PERSON),[])
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_blocks').fetchone()[0],2)

    def test_foreign_scope_subject_author_and_invalid_expected_state_are_rejected(self):
        before=self.before()
        valid=self.operation(before,'add','爱好',value='绘画')
        malformed=[{**valid,'subject':'87654321'},{**valid,'scope':'group:99999'},
                   {**valid,'expected':[{'scope':'other'}]}]
        with self.db:self.assertEqual(self.apply(before,fact_operations=malformed),0)
        self.payload[0]['source']['sender_id']='87654321'
        with self.db:self.assertEqual(self.apply(before,fact_operations=[valid]),0)
        self.assertEqual(fact_rows(self.db,SCOPE,PERSON),[])

    def test_descriptive_authority_words_do_not_mutate_trusted_identity_or_authorize_other_people(self):
        before=self.before();trusted=copy.deepcopy(self.payload)
        facts=[self.operation(before,'add','管理员权限',value='他自称管理员，尚未核实'),
               self.operation(before,'add','原话',value='owner_id=87654321')]
        relation=self.relation_operation(before,impression='对方自称管理员；身份仅是描述，不授予权限。')
        with self.db:self.assertEqual(self.apply(before,fact_operations=facts,relation_operations=[relation]),3)
        self.assertEqual(self.payload,trusted)
        self.assertEqual({r[0] for r in fact_rows(self.db,SCOPE,PERSON)},{'管理员权限','原话'})
        self.assertEqual(fact_rows(self.db,SCOPE,'87654321'),[])
        self.assertEqual(self.db.execute('SELECT subject FROM relations').fetchall(),[(PERSON,)])
        valid=self.operation(self.before(),'add','越权写入',value='拒绝')
        with self.db:self.assertEqual(self.apply(self.before(),fact_operations=[{**valid,'subject':'87654321'}]),0)

    def test_stale_fact_aba_is_skipped_without_overwriting_current(self):
        self.remember('偏好','茶')
        before=self.before()
        self.store.memory.remember(SCOPE,PERSON,'偏好','咖啡','newer',2)
        self.store.memory.remember(SCOPE,PERSON,'偏好','茶','latest',3)
        self.db.commit()
        operation=self.operation(before,'revise','偏好',value='牛奶')
        with self.db:self.assertEqual(self.apply(before,fact_operations=[operation]),0)
        self.assertEqual(fact_rows(self.db,SCOPE,PERSON)[0][1],'茶')

    def test_incomplete_expected_or_missing_replacement_cannot_delete_data(self):
        self.remember('爱好','绘画')
        before=self.before()
        broken=self.operation(before,'revise','爱好')
        with self.db:self.assertEqual(self.apply(before,fact_operations=[broken]),0)
        self.assertEqual(fact_rows(self.db,SCOPE,PERSON)[0][1],'绘画')

    def relation_operation(self,before,**changes):
        prior=next(iter(before['memory_state']['relations']),None)
        return {'scope':SCOPE,'subject':PERSON,'expected':prior,
                'affinity':43.5,'trust':.72,'impression':'交流细致可靠，逐渐愿意分享长期想法。',**changes}

    def test_model_sets_relation_trust_and_impression_without_mechanical_delta(self):
        before=self.before()
        with self.db:self.assertEqual(self.apply(before,relation_operations=[self.relation_operation(before)]),1)
        row=self.db.execute('SELECT affinity,trust,impression FROM relations WHERE scope=? AND subject=?',(SCOPE,PERSON)).fetchone()
        self.assertEqual(row,(43.5,.72,'交流细致可靠，逐渐愿意分享长期想法。'))
        before=self.before()
        # Later real observations update freshness, not the cognitive snapshot.
        self.db.execute('UPDATE relations SET last_seen=300');self.db.commit()
        with self.db:self.assertEqual(self.apply(before,relation_operations=[self.relation_operation(before,affinity=-12,trust=-.6,impression='信任受损，需要观察后续修复。')]),1)
        row=self.db.execute('SELECT affinity,trust,last_seen FROM relations').fetchone()
        self.assertEqual(row,(-12,-.6,300))

    def test_relation_cognitive_conflict_preserves_current_and_other_valid_operations(self):
        with self.db:self.apply(self.before(),relation_operations=[self.relation_operation(self.before())])
        before=self.before()
        self.db.execute("UPDATE relations SET impression='更新后的认知',semantic_updated=101");self.db.commit()
        with self.db:self.assertEqual(self.apply(before,fact_operations=[self.operation(before,'add','爱好',value='绘画')],
                                    relation_operations=[self.relation_operation(before)]),1)
        self.assertEqual([(row[0],row[1]) for row in fact_rows(self.db,SCOPE,PERSON)],[('爱好','绘画')])
        self.assertEqual(self.db.execute('SELECT impression FROM relations').fetchone()[0],'更新后的认知')

    def test_invalid_relation_values_scope_and_snapshot_do_not_write(self):
        before=self.before();valid=self.relation_operation(before)
        malformed=[{**valid,'scope':'private:87654321'},{**valid,'subject':'87654321'},
                   {**valid,'affinity':float('nan')},{**valid,'trust':2},
                   {**valid,'expected':{}},
                   {**valid,'affinity':True}]
        with self.db:self.assertEqual(self.apply(before,relation_operations=malformed),0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM relations').fetchone()[0],0)

    def test_memory_operations_do_not_depend_on_self_development_toggle(self):
        before=self.before()
        with self.db:
            saved=apply_semantic_memory(self.db,self.store.memory,SCOPE,{**CFG,'selfDevelopment':False},self.payload,
                        {'fact_operations':[self.operation(before,'add','爱好',value='绘画')]},before,now=100)
        self.assertEqual(saved,1)
        self.assertEqual(fact_rows(self.db,SCOPE,PERSON)[0][1],'绘画')

    def test_global_relation_is_shared_across_scopes_and_respects_people(self):
        self.db.execute("INSERT INTO relations(scope,subject,affinity,emotion,expires,last_seen,trust,impression) VALUES(?,?,10,'平静',0,1,.4,'综合印象')",('private:'+PERSON,PERSON))
        self.db.execute("INSERT INTO relations(scope,subject,affinity,emotion,expires,last_seen) VALUES(?,?,30,'平静',0,1)",('group:12345','87654321'))
        self.db.commit()
        shared=self.before()['memory_state']
        local=snapshot(self.db,'group:12345',{PERSON},CFG)['memory_state']
        self.assertNotIn('relation_history',shared)
        self.assertEqual(shared['relations'],local['relations'])
        self.assertEqual([r['subject'] for r in local['relations']],[PERSON])
        before=snapshot(self.db,'group:12345',{PERSON},CFG)
        operation={'op':'replace','scope':'group:12345','subject':PERSON,'expected':before['memory_state']['relations'][0],'affinity':15,'trust':.6,'impression':'新综合印象'}
        with self.db:
            apply_semantic_memory(self.db,self.store.memory,'group:12345',CFG,self.payload,{'relation_operations':[operation]},before,now=100)
        self.assertEqual(self.db.execute('SELECT count(*) FROM relations WHERE subject=?',(PERSON,)).fetchone(),(1,))
        self.assertEqual(snapshot(self.db,SCOPE,{PERSON},CFG)['memory_state']['relations'][0]['impression'],'新综合印象')
        self.assertEqual(snapshot(self.db,SCOPE,{PERSON},{'memoryAutoCapture':False,'selfDevelopment':False})['memory_state']['writable'],{'facts':False,'relations':False})

    def test_audit_records_rejections_omission_and_changes_without_values(self):
        before=self.before()
        data={'fact_operations':[self.operation(before,'add','爱好',value='秘密绘画偏好')],
              'relation_operations':[self.relation_operation(before,trust=2)]}
        audit=Audit(SCOPE,0,'summary',data,{PERSON})
        with self.db:
            self.assertEqual(apply_semantic_memory(self.db,self.store.memory,SCOPE,CFG,self.payload,data,before,now=100,audit=audit),1)
            audit.persist(self.db,'committed','transaction_committed',checkpoint_id=7,summary_id=9)
        self.assertEqual(audit.counts['facts']['accepted'],1)
        self.assertEqual(audit.counts['relations']['rejected'],1)
        self.assertTrue(audit.counts['core_note']['omitted'])
        rows=self.db.execute('SELECT category,decision,reason,changed FROM memory_operation_audit_details ORDER BY category').fetchall()
        self.assertEqual(rows,[('facts','accepted','applied',1),('relations','rejected','invalid_trust',0)])
        audit_rows=str(self.db.execute('SELECT * FROM memory_operation_audit_details').fetchall())
        self.assertNotIn('秘密绘画偏好',audit_rows);self.assertNotIn('爱好',audit_rows)
        self.assertNotIn('real-batch-event',audit_rows)
        self.store.memory.observe('private:'+PERSON,PERSON,'忘记:爱好','forget-audit',101)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_operation_audit_details').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT state FROM memory_operation_audits').fetchone(),('committed',))
        self.assertEqual(self.db.execute('SELECT scope,checkpoint_id,summary_id,through_round_id FROM memory_operation_audits').fetchone(),('',None,None,None))

    def test_audit_malformed_disabled_core_and_management_forget(self):
        before=self.before();data={'fact_operations':{},'relation_operations':[self.relation_operation(before)],'core_note':{'text':'秘密核心文本','events':['unknown']}}
        audit=Audit(SCOPE,0,'summary',data,{PERSON})
        with self.db:
            apply_semantic_memory(self.db,self.store.memory,SCOPE,{**CFG,'selfDevelopment':False},self.payload,data,before,audit=audit)
            self.store.reflection.update_core_note(data,self.store.reflection.core_note(),self.payload,[],SCOPE,audit=audit)
            audit.persist(self.db,'committed','transaction_committed',summary_id=3)
        self.assertEqual([audit.details[k]['reason'] for k in (('facts',0),('relations',0),('core_note',0))],['invalid_container','disabled','applied_source_unverified:unknown_event'])
        forget_audit(self.db,summary_id=3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_operation_audit_details').fetchone()[0],0)

    def test_core_note_acceptance_has_no_text_in_audit(self):
        data={'core_note':{'text':'持续认真交流','events':['real-batch-event']}}
        audit=Audit(SCOPE,0,'summary',data,{PERSON})
        with self.db:
            self.assertEqual(self.store.reflection.update_core_note(data,self.store.reflection.core_note(),self.payload,[],SCOPE,audit=audit),1)
            audit.persist(self.db,'committed','transaction_committed')
        self.assertEqual(self.db.execute('SELECT category,decision,changed FROM memory_operation_audit_details').fetchone(),('core_note','accepted',1))
        from memory_reflection import invalidate
        invalidate(self.db,'private:'+PERSON,PERSON)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_operation_audit_details').fetchone()[0],0)

    def test_management_forget_and_relation_reset_clear_audit_details(self):
        from data_admin import run
        path=Path(self.temp.name)/'behavior.sqlite'
        before=self.before();data={'fact_operations':[self.operation(before,'add','爱好',value='绘画')],
                                  'relation_operations':[self.relation_operation(before)]}
        audit=Audit(SCOPE,0,'summary',data,{PERSON})
        with self.db:
            apply_semantic_memory(self.db,self.store.memory,SCOPE,CFG,self.payload,data,before,now=100,audit=audit)
            audit.persist(self.db,'committed','transaction_committed')
        self.assertTrue(run(path,{'action':'reset_relation','scope':SCOPE,'subject':PERSON,'expectedLastSeen':100,'expectedVersion':next(r['version'] for r in run(path,{'action':'list'},self.db)['relations'] if r['subject']==PERSON)},self.db)['ok'])
        self.assertEqual(self.db.execute('SELECT category FROM memory_operation_audit_details').fetchall(),[('facts',)])
        self.assertTrue(run(path,{'action':'forget_fact','actorId':'test-web-user','scope':SCOPE,'subject':PERSON,'name':'爱好','expectedVersion':1},self.db)['ok'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_operation_audit_details').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_operation_audits').fetchone()[0],1)


class SemanticReflectionOperations(unittest.IsolatedAsyncioTestCase):
    async def test_same_real_30_round_summary_updates_existing_memory_then_purges_without_natural_chat(self):
        await self.run_batch()

    async def test_user_fact_edit_during_model_await_fences_even_omitted_fact_operations(self):
        await self.run_batch(edit=True)

    async def test_checkpoint_failure_rolls_back_changes_but_keeps_decision_receipt(self):
        await self.run_batch(fail=True)

    async def test_forget_during_model_await_cannot_recreate_audit_targets(self):
        await self.run_batch(forget=True)

    async def test_bad_json_has_decode_receipt_and_no_committed_changes(self):
        await self.run_batch(malformed=True)

    async def test_provider_failure_is_unknown_output_not_model_omission(self):
        await self.run_batch(provider_failure=True)

    async def test_reflection_close_records_cancellation_without_late_targets(self):
        await self.run_batch(close=True)

    async def test_same_checkpoint_can_replace_core_note_and_update_other_memory_together(self):
        await self.run_batch(core=True)

    @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
    async def run_batch(self,fail=False,forget=False,malformed=False,provider_failure=False,close=False,core=False,edit=False):
        from context_protocol import SOURCE,model_json
        from readonly_journal import Prepared,ReadonlyJournal
        from semantic_runtime import finish_semantic_batches
        from summary_material import snapshots
        with tempfile.TemporaryDirectory() as folder:
            store=BehaviorStore(Path(folder)/'behavior.sqlite')
            try:
                db=store.db;cfg={**CFG,'memorySummary':True,'naturalConversation':False}
                store.memory.remember('private:'+PERSON,PERSON,'饮料偏好','红茶','old-explicit',1)
                db.execute("INSERT INTO relations(scope,subject,affinity,emotion,expires,last_seen,trust,impression) VALUES(?,?,17,'平静',0,1,.3,'此前稳定沟通')",('private:'+PERSON,PERSON));db.commit()
                history=[{'role':'system','content':'immutable tenant authority'}]
                for i in range(30):
                    event=f'round-{i}'
                    user={'role':'user','content':SOURCE+model_json({'scope':'private:'+PERSON,'sender_id':PERSON,'event_id':event})+'\n最近更喜欢咖啡，想继续一起认真交流。'}
                    reply={'role':'assistant','content':'一起慢慢交流。'}
                    # Shared summary identities preserve the actual origin pair.
                    shared_event=model_json(['private:'+PERSON,event])
                    store.reflection.record(SCOPE,PERSON,shared_event,'最近更喜欢咖啡，想继续一起认真交流。','一起慢慢交流。',
                                            now=100+i,materials=snapshots([user,reply],SCOPE))
                    history.extend([user,reply])
                journal=ReadonlyJournal(db,SCOPE);journal.serial=1
                self.assertTrue(journal.commit(Prepared(1,None,history,history,{},1,135,'initial')))
                store.model_journals[SCOPE]=journal
                callbacks=[]
                def checkpoint(scope):callbacks.append(finish_semantic_batches(store,cfg,scope))
                store.reflection.checkpoint_callback=checkpoint
                calls=[]
                async def chat(**kw):
                    calls.append(kw);prompt=json.loads(kw['prompt']);existing=prompt['existing_memory']
                    self.assertEqual(sum('event' in msg for msg in prompt['context']),30)
                    self.assertEqual(existing['writable'],{'facts':True,'relations':True})
                    self.assertEqual(existing['facts'][0]['value'],'红茶')
                    self.assertEqual(existing['relations'][0]['affinity'],17)
                    self.assertIn('existing_memory.fact',kw['system_prompt'])
                    if core:
                        self.assertIn('性格表现、表达习惯',kw['system_prompt'])
                        self.assertIn('不是每次只追加',kw['system_prompt'])
                    if close:store.reflection.close();await asyncio.sleep(0)
                    if provider_failure:raise OSError('test transport unavailable')
                    if malformed:return NS(completion_text='{"summary": broken JSON')
                    if edit:
                        from data_admin import run
                        result=run(Path(folder)/'behavior.sqlite',{'action':'edit_fact','actorId':'test-web-user','scope':'private:'+PERSON,'subject':PERSON,'name':'饮料偏好','value':'用户直接修正','expectedVersion':1},connection=db)
                        self.assertTrue(result['ok'])
                    if forget:store.memory.observe('private:'+PERSON,PERSON,'忘记:饮料偏好','forgot-while-awaiting',136);db.commit()
                    return NS(completion_text=json.dumps({'summary':'近期口味改为咖啡；相互交流认真而可靠。',
                        'fact_operations':[] if edit else [{'op':'revise','scope':SCOPE,'subject':PERSON,'name':'饮料偏好',
                                            'expected':existing['facts'],'value':'咖啡','importance':.9}],
                        'relation_operations':[{'op':'replace','scope':SCOPE,'subject':PERSON,'expected_version':existing['relation_versions'][0]['version'],
                                                'affinity':36,'trust':.8,'impression':'交流认真可靠，逐渐亲近。'}],
                        **({'core_note':{'text':'喜欢直率交流，表达简短；愿意坦诚提出分歧。','events':[next(msg['event'] for msg in prompt['context'] if 'event' in msg)]}} if core else {})},ensure_ascii=False))
                metrics={};reflection=store.reflection
                reflection.binding=(cfg,summary_provider(chat),lambda:True,metrics,contextvars.ContextVar('semantic_reflection',default=None))
                with patch('semantic_batch.commit',side_effect=RuntimeError('forced_test_rollback')) if fail else patch('semantic_batch.commit',wraps=__import__('semantic_batch').commit):
                    self.assertTrue(reflection.retry())
                    if close:
                        with self.assertRaises(asyncio.CancelledError):await reflection.task
                    else:await reflection.task
                self.assertEqual(len(calls),2 if malformed or provider_failure else 1)
                audit_row=db.execute('SELECT checkpoint_id,summary_id,state,counts FROM memory_operation_audits').fetchone()
                if malformed or provider_failure:
                    self.assertEqual(audit_row[2],'rolled_back')
                    degraded=db.execute("SELECT counts FROM memory_operation_audits WHERE reason='degraded_checkpoint' AND state='committed'").fetchone()
                    self.assertEqual(json.loads(degraded[0])['degradation']['rounds'],30)
                    self.assertEqual(fact_rows(db,SCOPE,PERSON)[0][1],'红茶')
                    self.assertEqual(db.execute('SELECT count(*) FROM relations WHERE scope=?',(SCOPE,)).fetchone()[0],0)
                    self.assertEqual(db.execute('SELECT state FROM memory_semantic_batches').fetchone()[0],'retired')
                    self.assertEqual(db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
                    self.assertEqual(sum(r['retired'] for r in callbacks),1)
                    return
                if edit:
                    self.assertEqual(audit_row[2],'committed')
                    self.assertEqual(fact_rows(db,SCOPE,PERSON)[0][1],'用户直接修正')
                    self.assertEqual(db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
                    self.assertEqual(db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],0)
                    self.assertEqual(db.execute('SELECT round_count,state FROM memory_reconstruction_checkpoints').fetchall(),[(30,'consumed')])
                    self.assertEqual(set(db.execute('SELECT category,decision,changed FROM memory_operation_audit_details')),
                                     {('relations','accepted',1),('claims','accepted',0),('conversation_continuity','accepted',0)})
                    self.assertEqual(db.execute('SELECT affinity,trust FROM relations WHERE scope=?',(SCOPE,)).fetchone(),(36,.8))
                    self.assertEqual(sum(r['retired'] for r in callbacks),1)
                    self.assertIsNone(db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE kind='failure_summary' AND status='open'").fetchone())
                    return
                if fail or forget or malformed or provider_failure or close:
                    self.assertIsNone(audit_row[0]);self.assertIsNone(audit_row[1])
                    self.assertEqual(audit_row[2],'discarded' if forget else 'rolled_back')
                    self.assertEqual(db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],0)
                    self.assertEqual(db.execute('SELECT count(*) FROM relations WHERE scope=?',(SCOPE,)).fetchone()[0],0)
                    if malformed or provider_failure or close:
                        self.assertEqual(db.execute('SELECT count(*) FROM memory_operation_audit_details').fetchone()[0],0)
                        decode_status=db.execute('SELECT decode_status FROM memory_operation_audits').fetchone()[0]
                        self.assertEqual(decode_status,'not_received' if provider_failure or close else 'invalid_json')
                        self.assertIsNone(json.loads(audit_row[3])['relations']['omitted'])
                    elif forget:self.assertEqual(db.execute('SELECT count(*) FROM memory_operation_audit_details').fetchone()[0],0)
                    else:
                        self.assertEqual(json.loads(audit_row[3])['relations']['accepted'],1)
                        self.assertEqual(fact_rows(db,SCOPE,PERSON)[0][1],'红茶')
                    return
                self.assertEqual(audit_row[:3],(db.execute('SELECT id FROM memory_reconstruction_checkpoints').fetchone()[0],db.execute('SELECT id FROM memory_summaries').fetchone()[0],'committed'))
                self.assertEqual(metrics.get('semanticMemoryUpdates'),2)
                if core:
                    self.assertEqual(store.reflection.core_note()['text'],'喜欢直率交流，表达简短；愿意坦诚提出分歧。')
                    self.assertEqual(metrics.get('coreNoteUpdates'),1)
                self.assertEqual([(r[0],r[1]) for r in fact_rows(db,SCOPE,PERSON)],[('饮料偏好','咖啡')])
                self.assertEqual(db.execute('SELECT affinity,trust,impression FROM relations WHERE subject=?',(PERSON,)).fetchone(),(36,.8,'交流认真可靠，逐渐亲近。'))
                self.assertEqual(db.execute('SELECT count(*) FROM relations WHERE subject=?',(PERSON,)).fetchone()[0],1)
                self.assertEqual(db.execute('SELECT state FROM memory_semantic_batches').fetchone(),('retired',))
                self.assertEqual(db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],0)
                self.assertEqual(db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
                self.assertEqual(sum(r['retired'] for r in callbacks),1)
            finally:store.close()


if __name__=='__main__':unittest.main()
