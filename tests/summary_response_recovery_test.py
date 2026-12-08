"""Paid response recovery in the original retry slot and checkpoint transaction."""
import json,sys,unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace as NS
sys.path[:0]=[str(Path(__file__).resolve().parents[1]/'adapters/astrbot'),str(Path(__file__).resolve().parent)]
from semantic_batch_summary_test import SemanticSummary
from summary_material_test import SCOPE
from summary_response import SummaryResponseSlot,SummaryPersistenceError,summary_request_digest,summary_model_output
class Recovery(unittest.IsolatedAsyncioTestCase):
 setUp=SemanticSummary.setUp
 tearDown=SemanticSummary.tearDown
 record=SemanticSummary.record
 chat=SemanticSummary.chat
 run_summary=SemanticSummary.run_summary
 checkpoint=SemanticSummary.checkpoint
 async def test_large_input_is_complete_and_saved_paid_response_is_not_rebought(self):
  calls=[]
  async def stream(**kw):
   calls.append(kw)
   yield NS(completion_text='{"summary":"full material received"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False)
  provider=NS(text_chat_stream=stream);request={'prompt':'large material'+'字'*1100000}
  paid=NS(completion_text='{"summary":"paid valid result"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False)
  result=await summary_model_output(provider,request,lambda:True,{},800,recovered=paid)
  self.assertEqual(result[2],'paid valid result');self.assertEqual(calls,[])
  result=await summary_model_output(provider,request,lambda:True,{},800)
  self.assertEqual(result[2],'full material received');self.assertEqual(len(calls),1)
  self.assertEqual(calls[0]['prompt'],request['prompt'])
 async def test_null_provider_text_repairs_and_commits_in_original_retry_slot(self):
  self.record();original=self.chat
  async def chat(**kw):
   response=await original(**kw)
   if len(self.calls)==1:response.completion_text=None
   return response
  self.chat=chat
  await self.run_summary()
  self.assertEqual(len(self.calls),2);self.assertIsNotNone(self.checkpoint())
  self.assertEqual(self.metrics['summaryValidationErrors'][0]['code'],'response_text_missing')
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reflection_retry').fetchone()[0],0)
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def test_repeated_null_output_degrades_at_checkpoint_without_early_delete(self):
  self.record();original=self.chat
  async def chat(**kw):
   response=await original(**kw);response.completion_text=None;return response
  self.chat=chat
  await self.run_summary()
  self.assertEqual(len(self.calls),2);self.assertEqual(self.checkpoint()[1],30)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],30)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reflection_retry').fetchone()[0],0)
  loss=self.db.execute("SELECT counts FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()
  self.assertEqual(json.loads(loss[0])['degradation']['rounds'],30)
 def test_response_digest_binds_sources_model_and_epoch_not_clock(self):
  provider=NS(provider_config={'model':'test','temperature':0})
  first={'prompt':json.dumps({'current_time':1,'turns':['real']}),'system_prompt':'stable'}
  later={**first,'prompt':json.dumps({'current_time':2,'turns':['real']})}
  digest=summary_request_digest(first,provider,1,'summary',{'materialsSha':'a'})
  with patch('summary_response.SUMMARY_JSON_INSTRUCTION','changed output contract'):
   self.assertNotEqual(digest,summary_request_digest(first,provider,1,'summary',{'materialsSha':'a'}))
  self.assertEqual(digest,summary_request_digest(later,provider,1,'summary',{'materialsSha':'a'}))
  self.assertNotEqual(digest,summary_request_digest(first,provider,2,'summary',{'materialsSha':'a'}))
  self.assertNotEqual(digest,summary_request_digest(first,provider,1,'summary',{'materialsSha':'b'}))
  provider.provider_config['temperature']=1
  self.assertNotEqual(digest,summary_request_digest(first,provider,1,'summary',{'materialsSha':'a'}))
 async def test_saved_response_survives_failed_commit_and_is_not_rebought(self):
  self.record();self.db.execute("CREATE TRIGGER reject_summary BEFORE INSERT ON memory_summaries BEGIN SELECT RAISE(ABORT,'injected crash boundary'); END");self.db.commit()
  await self.run_summary()
  self.assertEqual(len(self.calls),1);self.assertIsNone(self.checkpoint())
  row=self.db.execute('SELECT result FROM memory_reflection_retry WHERE scope=?',(self.scope if hasattr(self,'scope') else 'private:12345678',)).fetchone()
  self.assertEqual(json.loads(row[0])['phase'],'response_saved')
  # Reopen the real SQLite connection and original Reflection before retrying.
  from behavior import BehaviorStore
  self.store.close();self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.r=self.store.reflection;self.db=self.store.db
  self.r.shared_context=False  # Reopen the same deliberately local reflection fixture.
  self.r.binding=None;self.db.execute('DROP TRIGGER reject_summary');self.r.resume_on_dialogue(SCOPE);self.db.commit()
  await self.run_summary()
  self.assertIsNotNone(self.checkpoint());self.assertEqual(len(self.calls),1)
  self.assertEqual(self.metrics['summaryResponsesRecovered'],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reflection_retry').fetchone()[0],0)
 async def test_old_epoch_or_attempt_cannot_write_new_owner(self):
  epoch=self.r.epoch();self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,2,0)',('private:12345678',));self.db.commit()
  slot=SummaryResponseSlot(self.db,'private:12345678',1,epoch,'old')
  response=NS(completion_text='{"summary":"done"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False)
  with self.assertRaises(SummaryPersistenceError):slot.save(response)
  current=SummaryResponseSlot(self.db,'private:12345678',2,epoch,'new');current.dispatch();current.save(response)
  self.assertIsNone(slot.recover());self.assertIsNotNone(current.recover())
  self.db.execute('UPDATE memory_reflection_control SET epoch=epoch+1');self.db.commit()
  current.save(NS(completion_text='late',is_chunk=False))
  self.assertEqual(current.recover().completion_text,'{"summary":"done"}')
 async def test_partial_response_never_becomes_recoverable(self):
  epoch=self.r.epoch();self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',('private:12345678',));self.db.commit()
  slot=SummaryResponseSlot(self.db,'private:12345678',1,epoch,'digest');slot.dispatch()
  with self.assertRaises(SummaryPersistenceError):slot.save(NS(completion_text='partial',is_chunk=True))
  self.assertIsNone(slot.recover())
 async def test_validation_failure_survives_dispatch_save_and_reopen(self):
  from summary_response import SummaryValidationError
  scope='private:12345678';epoch=self.r.epoch()
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',(scope,));self.db.commit()
  slot=SummaryResponseSlot(self.db,scope,1,epoch,'same');slot.dispatch()
  slot.save(NS(completion_text='{}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False))
  slot.record_validation(SummaryValidationError('missing_required_field','$.summary'),1)
  slot.dispatch();slot.save(NS(completion_text='{"summary":"valid"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False))
  self.assertEqual(slot.validation_failures()[0]['path'],'$.summary')
  from behavior import BehaviorStore
  self.store.close();self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.db=self.store.db
  restored=SummaryResponseSlot(self.db,scope,1,epoch,'same')
  self.assertEqual(restored.recover().completion_text,'{"summary":"valid"}')
  self.assertEqual(restored.validation_failures()[0]['attempt'],1)
 async def test_corrupt_saved_shape_is_not_silently_rebought(self):
  scope='private:12345678';epoch=self.r.epoch()
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at,result) VALUES(?,1,0,?)',(scope,'[]'));self.db.commit()
  slot=SummaryResponseSlot(self.db,scope,1,epoch,'same')
  with self.assertRaisesRegex(SummaryPersistenceError,'invalid_shape'):slot.recover()
 async def test_database_failure_during_response_save_does_not_rebuy_model(self):
  from unittest.mock import patch
  scope='private:12345678';epoch=self.r.epoch();calls=[]
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',(scope,));self.db.commit()
  slot=SummaryResponseSlot(self.db,scope,1,epoch,'same')
  async def stream(**kw):calls.append(kw);yield NS(completion_text='{"summary":"paid"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False)
  import sqlite3
  real=slot.validation_failures
  def unavailable():
   self.db.close()
   return real()
  with patch.object(slot,'validation_failures',side_effect=unavailable):
   with self.assertRaises(SummaryPersistenceError):await summary_model_output(NS(text_chat_stream=stream),{},lambda:True,{},800,on_response=slot.save)
  self.assertEqual(len(calls),1)
  # Reopen for ordinary fixture cleanup; the closed-connection fault is local.
  from behavior import BehaviorStore
  self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.r=self.store.reflection;self.db=self.store.db
 async def test_corrupt_paid_response_fails_instead_of_silent_repurchase(self):
  scope='private:12345678';epoch=self.r.epoch()
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',(scope,));self.db.commit()
  slot=SummaryResponseSlot(self.db,scope,1,epoch,'same');slot.dispatch()
  slot.save(NS(completion_text='{"summary":"original"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False))
  raw=json.loads(self.db.execute('SELECT result FROM memory_reflection_retry').fetchone()[0]);raw['text']='tampered'
  self.db.execute('UPDATE memory_reflection_retry SET result=?',(json.dumps(raw),));self.db.commit()
  with self.assertRaisesRegex(SummaryPersistenceError,'integrity_failed'):slot.recover()
 async def test_transient_sqlite_write_lock_reuses_paid_response_without_model_retry(self):
  from unittest.mock import patch
  import sqlite3
  scope='private:12345678';epoch=self.r.epoch();calls=[]
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',(scope,));self.db.commit()
  slot=SummaryResponseSlot(self.db,scope,1,epoch,'same');slot.dispatch();real=slot.write;writes=[]
  self.db.execute('PRAGMA busy_timeout=10')
  locker=sqlite3.connect(Path(self.tmp.name)/'behavior.sqlite');locker.execute('BEGIN IMMEDIATE')
  def locked_once(data):
   writes.append(data)
   try:return real(data)
   except sqlite3.OperationalError:
    # The first UPDATE actually encounters another SQLite writer; release
    # that writer only after the engine has rejected this transaction.
    locker.rollback();raise
  async def stream(**kw):calls.append(kw);yield NS(completion_text='{"summary":"paid"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False)
  with patch.object(slot,'write',side_effect=locked_once):
   result=await summary_model_output(NS(text_chat_stream=stream),{},lambda:True,{},800,on_response=slot.save)
  self.assertEqual(len(calls),1);self.assertEqual(len(writes),2);self.assertEqual(writes[0],writes[1])
  self.assertEqual(slot.recover().completion_text,result[0].completion_text);locker.close()
 async def test_final_audit_retains_single_response_validation_failures(self):
  from summary_response import SummaryValidationError
  scope='private:12345678';epoch=self.r.epoch()
  self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',(scope,));self.db.commit()
  final=SummaryResponseSlot(self.db,scope,1,epoch,'digest');final.dispatch()
  final.record_validation(SummaryValidationError('expected_array','$.fact_operations'),1)
  final.save(NS(completion_text='{"summary":"done"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False))
  evidence=final.validation_evidence()
  self.assertEqual(evidence['total'],1);self.assertEqual(evidence['omitted'],0)
  self.assertEqual(evidence['errors'][0]['part'],'final');self.assertEqual(evidence['errors'][0]['path'],'$.fact_operations')
 async def test_final_is_saved_before_transport_close_failure_without_repurchase(self):
  epoch=self.r.epoch();self.db.execute('INSERT INTO memory_reflection_retry(scope,attempts,next_at) VALUES(?,1,0)',('private:12345678',));self.db.commit()
  slot=SummaryResponseSlot(self.db,'private:12345678',1,epoch,'digest');slot.dispatch()
  calls=[]
  async def stream(**kwargs):
   calls.append(1)
   yield NS(completion_text='{"summary":"complete"}',raw_completion={'choices':[{'finish_reason':'stop'}]},is_chunk=False)
   self.assertIsNotNone(slot.recover(),'final must be durable before transport cleanup')
   raise RuntimeError('late stream close failure')
  metrics={};result=await summary_model_output(NS(text_chat_stream=stream),{},lambda:True,metrics,800,on_response=slot.save)
  self.assertEqual(len(calls),1);self.assertEqual(result[2],'complete')
  self.assertEqual(metrics['summaryStreamErrorsAfterFinal'],1)
del SemanticSummary
if __name__=='__main__':unittest.main()
