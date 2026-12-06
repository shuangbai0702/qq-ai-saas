"""The user's whole-batch lossy semantic compression contract."""
import asyncio,contextvars,copy,json,sys,tempfile,unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace as NS
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot'),str(ROOT/'tests')]
from behavior import BehaviorStore
from summary_material_test import message,SCOPE
import summary_material
import semantic_batch

from summary_stream_fixture import summary_provider,commit_journal

class SemanticSummary(unittest.IsolatedAsyncioTestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.r=self.store.reflection;self.db=self.store.db;self.calls=[];self.mode='ok';self.live=True;self.metrics={}
  self.r.shared_context=False  # This fixture deliberately records private local rounds.
  self.wire=[{'role':'system','content':'平台规则'}]
 def tearDown(self):self.store.close();self.tmp.cleanup()
 def record(self,count=30,image=False):
  for i in range(count):
   event=str(i);messages=[message(event,image=image),{'role':'assistant','content':'完整真实回复'}];m=summary_material.snapshots(messages,SCOPE)
   self.wire.extend(messages)
   self.r.record(SCOPE,'12345678',event,'看这个','完整真实回复',now=100+i,materials=m)
  commit_journal(self.store,SCOPE,self.wire)
 async def chat(self,**kw):
  self.calls.append(copy.deepcopy(kw))
  if self.mode=='failed':raise RuntimeError('provider unavailable')
  if self.mode=='truncated':return NS(completion_text='{"summary":"截断"}',raw_completion={'choices':[{'finish_reason':'length'}]})
  if self.mode=='stale':self.live=False
  if self.mode=='oversized':return NS(completion_text=json.dumps({'summary':'记'*1501}))
  if self.mode=='claims_overflow':return NS(completion_text=json.dumps({'summary':'选择的事实','evidence':[{'event':str(i%30),'who':'user','quote':'看这个'} for i in range(97)]}))
  return NS(completion_text=json.dumps({'summary':'记住人物关系和重要经历，普通寒暄自主遗忘。'}))
 async def run_summary(self):
  self.r.binding=({'memory':True,'memorySummary':True,'naturalConversation':False},summary_provider(self.chat),lambda:self.live,self.metrics,contextvars.ContextVar('semantic_test',default=None))
  if not self.r.retry():return False
  await self.r.task;return True
 def checkpoint(self):return self.db.execute('SELECT id,round_count,state,pending_events FROM memory_reconstruction_checkpoints ORDER BY id DESC LIMIT 1').fetchone()
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def test_actual_provider_context_rejection_commits_explicit_lossy_checkpoint(self):
  self.record()
  async def capacity(**kw):
   self.calls.append(kw)
   raise ValueError('context_length_exceeded')
  self.chat=capacity;await self.run_summary()
  self.assertEqual(len(self.calls),1);self.assertEqual(self.checkpoint()[1],30)
  detail=json.loads(self.db.execute("SELECT detail FROM memory_checkpoint_issues WHERE kind='compression_degradation'").fetchone()[0])
  self.assertEqual(detail['cause_type'],'ValueError')
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],30)
 async def test_local_previous_checkpoint_fragments_are_not_offered_again_but_new_rounds_survive(self):
  self.record()
  checkpoint=self.db.execute("INSERT INTO memory_reconstruction_checkpoints(scope,through_round_id,round_count,epoch,state,created) VALUES(?,0,30,0,'consumed',110)",(SCOPE,)).lastrowid
  self.db.execute('INSERT INTO memory_semantic_batches VALUES(?,?,?,?,?,?,?,?)',(checkpoint,SCOPE,'prior','[]',110,'retired',110,110))
  self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(SCOPE,'12345678','old-pending','PREVIOUS_ORIGINAL','old reply',80));self.db.commit()
  await self.run_summary()
  self.assertEqual(len(self.calls),1);prompt=json.loads(self.calls[0]['prompt'])
  self.assertEqual(sum('event' in msg for msg in prompt['context']),30);self.assertNotIn('PREVIOUS_ORIGINAL',self.calls[0]['prompt'])
  self.assertNotIn('incomplete_material',prompt)
  self.assertEqual(self.metrics['semanticMaterialRecovery']['not_adopted'],1)
  members=json.loads(self.db.execute('SELECT members FROM memory_semantic_batches WHERE checkpoint_id=?',(self.checkpoint()[0],)).fetchone()[0])
  self.assertIn(semantic_batch.event_key(SCOPE,'old-pending'),members)
 async def test_invalid_agreement_slot_retires_only_inside_legal_summary(self):
  import agreement_state
  row,error=agreement_state.apply_update(self.db,'propose','旧的单方投影','bot',['bot'],SCOPE,'old')
  self.assertEqual(error,'');self.db.commit();self.record(29)
  self.r.binding=({'ownerUin':'12345678','memory':True,'memorySummary':True,'naturalConversation':False},summary_provider(self.chat),lambda:self.live,self.metrics,contextvars.ContextVar('agreement_checkpoint',default=None))
  self.assertFalse(self.r.retry())
  self.assertEqual(self.db.execute('SELECT status FROM memory_agreements WHERE id=?',(row['id'],)).fetchone()[0],'proposed')
  material=summary_material.snapshots([message('29'),{'role':'assistant','content':'完整真实回复'}],SCOPE)
  self.r.record(SCOPE,'12345678','29','看这个','完整真实回复',now=134,materials=material)
  self.wire.extend([message('29'),{'role':'assistant','content':'完整真实回复'}]);commit_journal(self.store,SCOPE,self.wire)
  self.assertTrue(self.r.retry());await self.r.task
  self.assertEqual(self.checkpoint()[1],30)
  self.assertEqual(self.db.execute('SELECT status FROM memory_agreements WHERE id=?',(row['id'],)).fetchone()[0],'expired')
  self.assertEqual(self.metrics['invalidAgreementSlotsRetired'],1)
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def test_expired_deadline_survives_restart_and_skips_new_model_attempt(self):
  import time
  self.record();deadline=time.time()-1
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at,deadline) VALUES(?,4,0,?)',(SCOPE,deadline));self.db.commit()
  path=Path(self.tmp.name)/'behavior.sqlite';self.store.close();self.store=BehaviorStore(path);self.r=self.store.reflection;self.db=self.store.db;self.r.shared_context=False
  self.assertEqual(self.db.execute('SELECT deadline FROM memory_reflection_retry WHERE scope=?',(SCOPE,)).fetchone()[0],deadline)
  await self.run_summary()
  self.assertEqual(self.calls,[]);self.assertEqual(self.checkpoint()[1],30)
  audit=self.db.execute("SELECT counts FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()
  self.assertEqual(json.loads(audit[0])['degradation']['cause'],'semantic_summary_deadline_exceeded')
 async def test_29_does_not_trigger_30_submits_whole_batch_without_coverage(self):
  self.record(29);self.assertFalse(await self.run_summary());self.r.binding=None
  m=summary_material.snapshots([message('29'),{'role':'assistant','content':'完整真实回复'}],SCOPE)
  self.r.record(SCOPE,'12345678','29','看这个','完整真实回复',now=134,materials=m)
  self.wire.extend([message('29'),{'role':'assistant','content':'完整真实回复'}]);commit_journal(self.store,SCOPE,self.wire)
  self.assertTrue(await self.run_summary());self.assertEqual(len(self.calls),1)
  cp=self.checkpoint();self.assertEqual(cp[1:],(30,'available',None));self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='memory_summary_coverage'").fetchone())
  members=json.loads(self.db.execute('SELECT members FROM memory_semantic_batches').fetchone()[0]);self.assertEqual(len(members),30);self.assertTrue(all(len(x)==64 for x in members))
  permit=self.r.reserve_context_reconstruction(SCOPE,'real-rebuild');self.assertTrue(permit['semanticBatch'])
  self.assertNotIn('retire_media_events',self.calls[0]['system_prompt'])
 async def test_unadopted_pending_above_600_are_cleanup_only_in_one_model_request(self):
  self.record(30,image=True)
  for i in range(601):
   event='passive-'+str(i);m=summary_material.snapshots([message(event,image=i==600)],SCOPE)[0]
   self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(SCOPE,'12345678',event,'看这个','',120+i/10000))
   self.db.execute('INSERT INTO memory_round_material VALUES(?,?,?,?)',(SCOPE,event,'12345678',json.dumps(m)))
  self.db.commit();await self.run_summary();self.assertIsNotNone(self.checkpoint());self.assertEqual(len(self.calls),1)
  prompt=json.loads(self.calls[0]['prompt']);self.assertEqual(sum('event' in msg for msg in prompt['context']),30)
  self.assertNotIn('passive-',self.calls[0]['prompt']);self.assertNotIn('turns',prompt);self.assertNotIn('observed_requests',prompt)
  self.assertEqual(self.calls[0]['image_urls'],['data:image/png;base64,YQ=='])
  self.assertEqual(self.metrics['semanticMaterialRecovery']['not_adopted'],601)
 async def test_97_inputs_capacity_retry_keeps_identical_material_and_one_legal_commit(self):
  self.record(30)
  for i in range(67):
   event='passive-'+str(i);material=summary_material.snapshots([message(event)],SCOPE)[0]
   self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(SCOPE,'12345678',event,'看这个','',120+i/1000))
   self.db.execute('INSERT INTO memory_round_material VALUES(?,?,?,?)',(SCOPE,event,'12345678',json.dumps(material)))
  self.db.commit();ordinary=self.chat
  async def first_oversized(**kw):
   result=await ordinary(**kw)
   if len(self.calls)==1:result.completion_text=json.dumps({'summary':'记'*1501})
   return result
  self.chat=first_oversized;await self.run_summary()
  self.assertEqual(len(self.calls),2);self.assertEqual(self.calls[0]['prompt'],self.calls[1]['prompt'])
  self.assertEqual(sum('event' in msg for msg in json.loads(self.calls[0]['prompt'])['context']),30)
  self.assertNotIn('passive-',self.calls[0]['prompt'])
  self.assertEqual(self.metrics.get('summaryCapacityRetries'),1);self.assertEqual(self.checkpoint()[1:],(30,'available',None))
  audit=json.loads(self.db.execute('SELECT counts FROM memory_operation_audits').fetchone()[0])
  self.assertEqual(audit['response_validation']['errors'][0]['code'],'summary_output_capacity_exceeded_material_retained')
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],97)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_pending').fetchone()[0],97)
 async def test_all_39_existing_fact_candidates_are_offered_without_a_character_window(self):
  for i in range(39):self.store.memory.remember(SCOPE,'12345678','字段'+str(i),'已有事实'+str(i)+'甲'*40,'old-'+str(i),1)
  self.record();self.r.binding=({'memory':True,'memoryAutoCapture':True,'memorySummary':True},summary_provider(self.chat),lambda:True,self.metrics,contextvars.ContextVar('candidates',default=None))
  self.assertTrue(self.r.retry());await self.r.task
  from person_memory import expand
  state=expand(json.loads(self.calls[0]['prompt']))['existing_memory']
  self.assertEqual(len(state['facts']),39);self.assertGreater(len(json.dumps(state,ensure_ascii=False)),1200)
  self.assertEqual({r['name'] for r in state['facts']},{'字段'+str(i) for i in range(39)})
  counts=json.loads(self.db.execute('SELECT counts FROM memory_operation_audits').fetchone()[0])
  self.assertEqual(counts['facts']['input_coverage'],{'eligible':39,'offered':39,'omitted':0,'boundary':'current_snapshot_authority'})
 async def test_stale_configuration_never_commits_even_a_degraded_product(self):
  self.record(30,image=True);self.mode='stale';await self.run_summary()
  deadline=self.db.execute('SELECT deadline FROM memory_reflection_retry WHERE scope=?',(SCOPE,)).fetchone()[0]
  self.assertGreater(deadline,0)
  self.assertEqual(self.db.execute('SELECT next_at FROM memory_reflection_retry WHERE scope=?',(SCOPE,)).fetchone()[0],0)
  self.assertIsNone(self.checkpoint());self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],30)
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def assert_degraded(self,mode):
  self.record(30,image=True);self.mode=mode;await self.run_summary()
  self.assertEqual(self.checkpoint()[1:],(30,'available',None))
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30,'No retirement before Journal replacement')
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],30)
  audit=self.db.execute("SELECT counts FROM memory_operation_audits WHERE reason='degraded_checkpoint' AND state='committed'").fetchone()
  loss=json.loads(audit[0])['degradation'];self.assertEqual(loss['rounds'],30);self.assertGreater(loss['images_not_interpreted'],0)
  self.assertIsNotNone(self.db.execute("SELECT 1 FROM memory_checkpoint_issues WHERE kind='compression_degradation' AND status='open'").fetchone())
  self.assertFalse(self.db.execute('SELECT 1 FROM memory_reflection_retry').fetchone())
 async def test_failed_provider_commits_honest_lossy_checkpoint(self):await self.assert_degraded('failed')
 async def test_truncated_output_commits_honest_lossy_checkpoint(self):await self.assert_degraded('truncated')
 async def test_oversized_output_commits_honest_lossy_checkpoint(self):await self.assert_degraded('oversized')
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def test_total_request_deadline_falls_back_and_releases_writer(self):
  from unittest.mock import patch
  entered=asyncio.Event();released=asyncio.Event()
  async def hung(**kw):
   entered.set()
   try:await asyncio.Event().wait()
   finally:released.set()
  self.record();self.chat=hung
  with patch('model_cache.SUMMARY_REQUEST_TIMEOUT_SECONDS',.05):await asyncio.wait_for(self.run_summary(),2)
  self.assertTrue(entered.is_set());self.assertTrue(released.is_set())
  self.assertEqual(self.checkpoint()[1],30)
  self.assertEqual(self.metrics['summaryDegradedCheckpoints'],1)
  self.assertIsNone(self.store.model_writer.owner);self.assertFalse(self.store.compression_active)
 async def test_missing_derived_capture_does_not_hide_real_journal_or_block_summary(self):
  self.record();self.db.execute("DELETE FROM memory_round_material WHERE event='4'");self.db.commit();await self.run_summary()
  self.assertEqual(self.checkpoint()[1:],(30,'available',None));self.assertEqual(len(self.calls),1)
  prompt=json.loads(self.calls[0]['prompt'])
  self.assertIn('4',[msg['event'] for msg in prompt['context'] if 'event' in msg]);self.assertNotIn('incomplete_material',prompt)
  self.assertNotIn('missing部分未提供',self.calls[0]['system_prompt'])
  self.assertEqual(self.metrics.get('summaryFailures',0),0)
  # Commit is not Journal replacement: all remaining hot material is protected.
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],29)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)
 async def test_concurrent_journal_change_rejects_semantic_commit(self):
  self.record();original=self.chat
  async def changed(**kw):
   reply=await original(**kw);self.store.model_journals[SCOPE].append_completion({'role':'assistant','content':'迟到的新回复'});return reply
  self.chat=changed;await self.run_summary();self.assertIsNone(self.checkpoint());self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)
  self.assertIsNotNone(self.db.execute('SELECT deadline FROM memory_reflection_retry WHERE scope=?',(SCOPE,)).fetchone()[0])
  self.chat=original;self.db.execute('UPDATE memory_reflection_retry SET next_at=0');self.db.commit()
  await self.run_summary();self.assertEqual(self.checkpoint()[1],30)
  self.assertIn('迟到的新回复',self.calls[-1]['prompt'])
 async def test_derived_capture_change_cannot_replace_journal_authority(self):
  self.record();original=self.chat
  async def changed(**kw):
   reply=await original(**kw);row=self.db.execute("SELECT material FROM memory_round_material WHERE event='0'").fetchone();m=json.loads(row[0]);m['reply']='迟到的新回复';self.db.execute("UPDATE memory_round_material SET material=? WHERE event='0'",(json.dumps(m),));self.db.commit();return reply
  self.chat=changed;await self.run_summary();self.assertEqual(self.checkpoint()[1],30);self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)
  self.assertNotIn('迟到的新回复',self.calls[0]['prompt'])
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def test_failure_after_journal_append_uses_fresh_proof_for_lossy_deadline(self):
  self.record()
  async def failed(**kw):
   self.calls.append(kw);self.store.model_journals[SCOPE].append_completion({'role':'assistant','content':'最后的真实答复'});raise RuntimeError('provider failed')
  self.chat=failed;await self.run_summary();self.assertEqual(self.checkpoint()[1],30)
  self.assertEqual(self.metrics['summaryDegradedCheckpoints'],1)
 async def test_core_note_exposes_no_sources_and_update_does_not_accumulate(self):
  self.db.execute("INSERT INTO memory_core_notes(slot,text,scopes,people,sources,updated,schema_version,claims) VALUES(1,'提炼事实','[\"private:12345678\"]','[\"12345678\"]','[\"old-original-id\"]',1,1,NULL)");self.db.commit()
  prior=self.r.core_note();self.assertNotIn('sources',prior)
  changed=self.r.update_core_note({'core_note':{'text':'新的提炼事实','events':['new'],'summaries':[]}},prior,[{'event':'new','sender_id':'12345678'}],[],SCOPE)
  self.assertEqual(changed,1);self.assertEqual(self.db.execute('SELECT sources FROM memory_core_notes').fetchone()[0],'[]')
 async def test_merge_waits_for_committed_batch_journal_retirement(self):
  self.record();await self.run_summary();self.r.binding=None
  checkpoint=self.checkpoint()[0]
  legacy=summary_material.snapshots([message('legacy'),{'role':'assistant','content':'完整真实回复'}],SCOPE)[0]
  self.db.execute('INSERT INTO memory_round_material VALUES(?,?,?,?)',(SCOPE,'legacy','12345678',json.dumps(legacy)))
  self.db.execute('INSERT INTO memory_pending VALUES(?,?,?,?,?,?)',(SCOPE,'12345678','legacy','看这个','完整真实回复',90))
  for i in range(2):
   sid=self.db.execute("INSERT INTO memory_summaries(scope,text,sources,updated) VALUES(?,?,'[]',1)",(SCOPE,'此前提炼记忆'+str(i))).lastrowid
   self.db.execute("INSERT INTO memory_summary_levels VALUES(?,'small')",(sid,))
  self.db.commit()
  originals={table:self.db.execute('SELECT * FROM '+table+' WHERE scope=? AND event<>? ORDER BY event',(SCOPE,'legacy')).fetchall() for table in ('memory_rounds','memory_round_material','memory_pending')}
  self.mode='failed';await self.run_summary()
  self.assertEqual(len(self.calls),1,'unretired batch recovery precedes another merge request')
  self.assertIsNotNone(self.db.execute('SELECT 1 FROM memory_round_material WHERE event=?',('legacy',)).fetchone())
  self.mode='ok';self.db.execute("DELETE FROM memory_reflection_retry WHERE scope='self'");self.db.commit();await self.run_summary()
  self.assertEqual(len(self.calls),1)
  self.assertEqual(self.metrics.get('bigSummariesSaved',0),0)
  self.assertEqual(self.db.execute('SELECT state FROM memory_semantic_batches WHERE checkpoint_id=?',(checkpoint,)).fetchone()[0],'committed')
  self.assertEqual(self.checkpoint()[2],'available')
  for table,before in originals.items():
   self.assertEqual(self.db.execute('SELECT * FROM '+table+' WHERE scope=? AND event<>? ORDER BY event',(SCOPE,'legacy')).fetchall(),before,table)
  self.assertIsNotNone(self.db.execute('SELECT 1 FROM memory_round_material WHERE event=?',('legacy',)).fetchone())
  self.assertIsNotNone(self.db.execute('SELECT 1 FROM memory_pending WHERE event=?',('legacy',)).fetchone())

if __name__=='__main__':unittest.main()
