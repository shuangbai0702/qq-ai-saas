"""Whole-cognition review in the single checkpoint request and transaction."""
import contextvars,json,sys,unittest
from pathlib import Path
from types import SimpleNamespace as NS
sys.path[:0]=[str(Path(__file__).resolve().parents[1]/'adapters/astrbot')]
import semantic_batch_summary_test as fixture
from summary_stream_fixture import summary_provider
from memory_scope import fact_rows
from person_memory import expand


class Review(unittest.IsolatedAsyncioTestCase):
 setUp=fixture.SemanticSummary.setUp
 tearDown=fixture.SemanticSummary.tearDown

 def populate(self):
  self.cfg={'memory':True,'memoryAutoCapture':True,'memorySummary':True,'selfDevelopment':True,'naturalConversation':False}
  for i in range(39):self.store.memory.remember(fixture.SCOPE,'12345678','事实'+str(i),'既有内容'+str(i),'old'+str(i),1)
  fixture.SemanticSummary.record(self)
  self.db.commit()

 async def chat(self,**kw):
  prompt=expand(json.loads(kw['prompt']));state=prompt['existing_memory'];self.calls.append(prompt)
  output={'summary':'旧认知与本批经历已在同次整理中核对修订，未知没有推断。',
   'fact_operations':[{'op':'replace','scope':fixture.SCOPE,'subject':'12345678','name':v['name'],'expected_version':v['version'],'value':'已经修正'} for v in state['fact_versions']]}
  return NS(completion_text=json.dumps(output,ensure_ascii=False))

 async def run_review(self):
  self.r.binding=(self.cfg,summary_provider(self.chat),lambda:True,self.metrics,contextvars.ContextVar('review',default=None))
  self.assertTrue(self.r.retry());await self.r.task

 async def test_all_old_cognition_and_summary_commit_in_one_request(self):
  self.populate();await self.run_review()
  self.assertEqual(len(self.calls),1)
  self.assertEqual(len(self.calls[0]['existing_memory']['facts']),39)
  self.assertNotIn('memory_review_coverage',self.calls[0])
  self.assertNotIn('reviewed_memory_changes',self.calls[0])
  self.assertTrue(all(r[1]=='已经修正' for r in fact_rows(self.db,fixture.SCOPE,'12345678')))
  self.assertEqual(self.db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone(),(30,))
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
  counts=json.loads(self.db.execute("SELECT counts FROM memory_operation_audits WHERE state='committed'").fetchone()[0])
  self.assertEqual(counts['facts']['input_coverage'],{'eligible':39,'offered':39,'omitted':0,'boundary':'current_snapshot_authority'})

 async def test_optional_forged_edit_is_rejected_without_vetoing_valid_edits(self):
  self.populate();original=self.chat
  async def mixed(**kw):
   value=json.loads((await original(**kw)).completion_text)
   value['fact_operations']+=[12,{'op':'delete','scope':'private:99999999','subject':'12345678','name':'事实0','expected_version':'forged'}]
   return NS(completion_text=json.dumps(value,ensure_ascii=False))
  self.chat=mixed;await self.run_review()
  self.assertEqual(len(self.calls),1)
  self.assertTrue(all(r[1]=='已经修正' for r in fact_rows(self.db,fixture.SCOPE,'12345678')))
  counts=json.loads(self.db.execute("SELECT counts FROM memory_operation_audits WHERE state='committed'").fetchone()[0])
  self.assertGreater(counts['facts']['rejected'],0)
  self.assertEqual(self.db.execute('SELECT round_count FROM memory_reconstruction_checkpoints').fetchone(),(30,))

 async def test_failed_transaction_rolls_back_all_edits_then_recovers_same_paid_result(self):
  self.populate()
  self.db.execute("CREATE TRIGGER reject_summary BEFORE INSERT ON memory_summaries BEGIN SELECT RAISE(ABORT,'injected storage failure'); END");self.db.commit()
  await self.run_review()
  self.assertEqual(len(self.calls),1)
  self.assertTrue(all(r[1].startswith('既有内容') for r in fact_rows(self.db,fixture.SCOPE,'12345678')))
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],0)
  saved=json.loads(self.db.execute('SELECT result FROM memory_reflection_retry').fetchone()[0])
  self.assertEqual(saved['phase'],'response_saved');self.assertNotIn('parts',saved)
  from behavior import BehaviorStore
  self.store.close();self.store=BehaviorStore(Path(self.tmp.name)/'behavior.sqlite');self.r=self.store.reflection;self.db=self.store.db;self.r.shared_context=False
  self.db.execute('DROP TRIGGER reject_summary');self.db.execute('UPDATE memory_reflection_retry SET next_at=0');self.db.commit()
  await self.run_review()
  self.assertEqual(len(self.calls),1);self.assertEqual(self.metrics['summaryResponsesRecovered'],1)
  self.assertTrue(all(r[1]=='已经修正' for r in fact_rows(self.db,fixture.SCOPE,'12345678')))
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)


if __name__=='__main__':unittest.main()
