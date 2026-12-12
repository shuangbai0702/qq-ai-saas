"""A lawful checkpoint reviews old cognition and replaces summaries once."""
import asyncio,contextvars,json,sys,tempfile,unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace as NS
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot'),str(ROOT/'tests')]
from behavior import BehaviorStore
from summary_material_test import message,SCOPE
import summary_material as material
from summary_stream_fixture import summary_provider,commit_journal
from person_memory import expand


class CheckpointFoundation(unittest.IsolatedAsyncioTestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'behavior.sqlite'
  self.store=BehaviorStore(self.path);self.r=self.store.reflection;self.db=self.store.db;self.r.shared_context=False
  self.var=contextvars.ContextVar('checkpoint_test',default=None);self.callbacks=[];self.calls=[]
  self.notified=set();self.r.checkpoint_callback=self.notify
  self.mode='ok';self.entered=asyncio.Event();self.release=asyncio.Event();self.live=True
 def tearDown(self):self.store.close();self.tmp.cleanup()
 def notify(self,scope):
  # Retirement recovery may notify an already published checkpoint again.
  # Count newly published checkpoints, not idempotent wake-ups.
  for identifier, in self.db.execute("SELECT id FROM memory_reconstruction_checkpoints WHERE scope=? AND state='available'",(scope,)):
   if identifier not in self.notified:self.notified.add(identifier);self.callbacks.append(scope)
 async def chat(self,**kw):
  self.calls.append(expand(json.loads(kw['prompt'])))
  self.entered.set()
  if self.mode=='blocked':await self.release.wait()
  if self.mode=='fail':raise OSError('provider unavailable')
  return NS(completion_text=json.dumps({'summary':'持续记忆'+str(len(self.calls))}))
 async def batch(self,start,scope=SCOPE):
  history=[{'role':'system','content':'fixture platform'}]
  for i in range(start,start+30):
   event=json.dumps([SCOPE,str(i)],separators=(',',':')) if scope=='bot_shared' else str(i)
   block=[message(str(i)),{'role':'assistant','content':'已回复'}];history.extend(block)
   self.r.record(scope,'12345678',event,'看这个','已回复',materials=material.snapshots(block,scope))
  commit_journal(self.store,scope,history)
  self.r.binding=({'memory':True,'memorySummary':True},summary_provider(self.chat),lambda:self.live,{},self.var)
  self.assertTrue(self.r.retry());await self.r.task;await asyncio.sleep(0)
 async def first_two(self):
  await self.batch(0);await self.batch(30)
  self.assertEqual(len(self.r.foundation(SCOPE)),1)
 async def test_every_checkpoint_rolls_up_once_and_keeps_all_prior_sources(self):
  await self.first_two();await self.batch(70)
  self.assertEqual(len(self.calls),3)
  self.assertEqual(self.calls[0]['previous_summaries'],[])
  self.assertEqual(self.calls[1]['previous_summaries'][0]['text'],'持续记忆1')
  self.assertEqual(self.calls[2]['previous_summaries'][0]['text'],'持续记忆2')
  self.assertEqual([r['level'] for r in self.r.foundation(SCOPE)],['big'])
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
  self.assertEqual(self.db.execute("SELECT count(*) FROM memory_reconstruction_checkpoints WHERE state='available'").fetchone()[0],3)
  self.assertEqual(self.callbacks,[SCOPE]*3)
  # Semantic commit alone does not authorize deleting originals before Journal adoption.
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_round_material').fetchone()[0],90)
 async def test_inflight_request_does_not_publish_new_foundation_early(self):
  await self.first_two();before=self.r.foundation(SCOPE);self.mode='blocked';self.entered.clear()
  task=asyncio.create_task(self.batch(70));await self.entered.wait()
  self.assertEqual(self.r.foundation(SCOPE),before)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],2)
  self.assertEqual(self.callbacks,[SCOPE]*2)
  self.release.set();await task
  self.assertEqual(len(self.calls),3);self.assertEqual(self.callbacks,[SCOPE]*3)
 @patch('summary_fallback.LOSSY_FALLBACK_ENABLED',True)
 async def test_failure_preserves_old_summary_then_next_legal_cut_converges_after_restart(self):
  await self.first_two();self.mode='fail';await self.batch(70)
  self.assertEqual(len(self.calls),2+3+1)  # Two checkpoints, three streams and one nonstream.
  before=self.r.foundation(SCOPE)
  self.assertEqual(before[0]['summary'],'持续记忆2')
  self.assertEqual(self.db.execute("SELECT count(*) FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()[0],1)
  self.store.close();self.store=BehaviorStore(self.path);self.r=self.store.reflection;self.db=self.store.db;self.r.shared_context=False
  self.assertEqual(self.r.foundation(SCOPE),before)
  self.r.checkpoint_callback=self.notify;self.mode='ok';await self.batch(105)
  self.assertEqual(len(self.calls),7)
  self.assertEqual(len(self.calls[-1]['previous_summaries']),2)
  self.assertEqual([r['level'] for r in self.r.foundation(SCOPE)],['big'])
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_summaries').fetchone()[0],1)
 async def test_stale_configuration_cannot_publish_or_notify(self):
  await self.first_two();before=self.r.foundation(SCOPE);self.mode='blocked';self.entered.clear()
  task=asyncio.create_task(self.batch(70));await self.entered.wait();self.live=False;self.release.set();await task
  self.assertEqual(self.r.foundation(SCOPE),before)
  self.assertEqual(self.callbacks,[SCOPE]*2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],2)
 async def test_prior_summary_changed_while_awaiting_never_commits_stale_result(self):
  await self.first_two();self.mode='blocked';self.entered.clear()
  task=asyncio.create_task(self.batch(70));await self.entered.wait()
  self.db.execute("UPDATE memory_summaries SET text='并发的新认知'");self.db.commit()
  self.release.set();await task
  self.assertEqual(self.db.execute('SELECT text FROM memory_summaries').fetchall(),[('并发的新认知',)])
  self.assertEqual(self.db.execute('SELECT count(*) FROM memory_reconstruction_checkpoints').fetchone()[0],2)
  self.assertEqual(self.db.execute("SELECT count(*) FROM memory_operation_audits WHERE reason='degraded_checkpoint'").fetchone()[0],0)
 async def test_old_products_join_first_shared_checkpoint_without_extra_call_or_fake_rounds(self):
  for scope,text in [('self','研究来源'),(SCOPE,'人物来源')]:
   identifier=self.db.execute('INSERT INTO memory_summaries(scope,text,sources,updated) VALUES(?,?,?,0)',(scope,text,'[]')).lastrowid
   self.db.execute("INSERT INTO memory_summary_levels VALUES(?,'big')",(identifier,))
   self.db.execute('INSERT INTO memory_summary_origins VALUES(?,?)',(identifier,scope))
   self.db.execute("INSERT INTO memory_reconstruction_checkpoints(scope,through_round_id,round_count,epoch,state,created,summary_id) VALUES(?,30,30,0,'pending_coverage',0,?)",(scope,identifier))
  self.db.commit();self.r.shared_context=True;await self.batch(0,scope='bot_shared')
  self.assertEqual(len(self.calls),1)
  self.assertEqual({p['text'] for p in self.calls[0]['previous_summaries']},{'研究来源','人物来源'})
  self.assertEqual([r['level'] for r in self.r.foundation('bot_shared')],['big'])
  self.assertEqual(self.db.execute("SELECT round_count,state FROM memory_reconstruction_checkpoints WHERE scope='bot_shared'").fetchall(),[(30,'available')])
  self.assertEqual(self.db.execute("SELECT state FROM memory_reconstruction_checkpoints WHERE scope<>'bot_shared'").fetchall(),[('pending_coverage',),('pending_coverage',)])


if __name__=='__main__':unittest.main()
