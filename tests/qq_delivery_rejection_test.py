import ast,asyncio,sqlite3,sys,time,unittest
from pathlib import Path
from types import SimpleNamespace as NS
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'adapters/astrbot'))
import bot_pipeline
class Failure(Exception):
 def __init__(self,result):self.result=result
class Delivery(unittest.IsolatedAsyncioTestCase):
 async def test_reply_dispatch_after_media_wait_keeps_review_and_real_receipt(self):
  import group_freshness
  tree=ast.parse((ROOT/'adapters/astrbot/behavior.py').read_text(encoding='utf-8'))
  node=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='dispatch')
  extra={'_hosted_lease':{'botId':'b','generation':1},'_hosted_freshness_cursors':{'group:12345':1}}
  event=NS(get_platform_id=lambda:'a',get_group_id=lambda:'12345',get_sender_id=lambda:'54321',get_self_id=lambda:'99999',message_obj=NS(message_id='101',timestamp=time.time()),get_extra=lambda k,d=None:extra.get(k,d),set_extra=lambda k,v:extra.__setitem__(k,v))
  db=sqlite3.connect(':memory:');pipeline=bot_pipeline.BotPipeline(db);work=pipeline.bind(event,extra['_hosted_lease']);work.planned_messages=1
  cursor=[1];current=[True];calls=[];store=NS(db=db,pipeline=pipeline,freshness=NS(cursor=lambda scope:cursor[0]))
  async def native(cls,*args,**kwargs):
   group_freshness.guard_dispatch(event,store,lambda:current[0],'send_group_msg',{'group_id':12345})
   calls.append('sent');extra['_hosted_protocol_receipt_count']=extra.get('_hosted_protocol_receipt_count',0)+1
   return {'message_id':789}
  ns={'current_message_event':NS(get=lambda:event),'delivery_current':lambda e:current[0],'stores':{'a':store},'dispatch_original':native,'group_freshness':group_freshness,'bot_pipeline':bot_pipeline}
  exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),'dispatch','exec'),ns)
  waiting=asyncio.Event();release=asyncio.Event()
  async def after_media():waiting.set();await release.wait();return await ns['dispatch'](object)
  try:
   pending=asyncio.create_task(after_media());await waiting.wait();cursor[0]=2;release.set()
   self.assertEqual(await pending,{'message_id':789});self.assertEqual(calls,['sent'])
   self.assertEqual((work.attempted,work.confirmed),(1,1));self.assertEqual(extra['_hosted_freshness_cursors']['group:12345'],1,'later input is not claimed as reviewed or handled')
   work.confirmed_messages=1;pipeline.finish(work,{})
   self.assertEqual(work.status,'sent','a permitted draft needs no retry and cannot become a partial receipt')
   current[0]=False
   self.assertIsNone(await ns['dispatch'](object));self.assertTrue(extra['_hosted_protocol_blocked']);self.assertEqual(calls,['sent'])
   current[0]=True;cursor[0]=0
   with self.assertRaises(group_freshness.PreDispatchRejected):await ns['dispatch'](object)
   self.assertEqual((work.attempted,work.confirmed),(1,1),'a lost observation owner retracts only its proven unsent attempt')
  finally:db.close()
 def test_precise_rejection_and_unknown(self):
  for error in [TimeoutError(),RuntimeError('Ban state forbit write req'),Failure({'status':'failed','retcode':1200,'message':'other error'}),Failure({'status':'ok','retcode':0,'message':'Ban state forbit write req'})]:
   self.assertEqual(bot_pipeline.protocol_send_failure(error)['status'],'unknown')
  f=bot_pipeline.protocol_send_failure(Failure({'status':'failed','retcode':1200,'message':'EventRet: result=-10203 errMsg=Ban state forbit write req'}))
  self.assertEqual(f,{'status':'rejected','reason':'qq_write_restricted','retcode':1200})
 def test_only_confirmed_receipt_clears_failure(self):
  tree=ast.parse((ROOT/'adapters/astrbot/behavior.py').read_text(encoding='utf-8'))
  node=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='note_message_receipt')
  extra={'_hosted_send_failure':{'reason':'qq_write_restricted'}};metrics={'a':{'lastDelivery':{'reason':'qq_write_restricted'}}}
  event=NS(get_platform_id=lambda:'a',get_extra=lambda k,d=None:extra.get(k,d),set_extra=lambda k,v:extra.__setitem__(k,v))
  ns={'bot_pipeline':bot_pipeline,'current':lambda e:True,'metrics':metrics,'time':time,'stores':{},'setting':lambda e:None}
  exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),'receipt','exec'),ns)
  with self.assertRaises(RuntimeError):ns['note_message_receipt'](event,{},'send_private_msg',{'user_id':1})
  self.assertEqual(metrics['a']['lastDelivery']['reason'],'qq_write_restricted')
  ns['note_message_receipt'](event,{'message_id':123},'send_private_msg',{'user_id':1})
  self.assertIsNone(extra['_hosted_send_failure']);self.assertEqual(metrics['a']['lastDelivery']['status'],'confirmed')
 async def test_boundary_preserves_error_and_fences_late_writes(self):
  tree=ast.parse((ROOT/'adapters/astrbot/behavior.py').read_text(encoding='utf-8'))
  node=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='action_original')
  extra={};client=object();lease={};live=[lease];metrics={}
  event=NS(bot=client,get_platform_id=lambda:'a',get_extra=lambda k,d=None:extra.get(k,d),set_extra=lambda k,v:extra.__setitem__(k,v))
  error=Failure({'status':'failed','retcode':1200,'message':'Ban state forbit write req'})
  stale=[False]
  async def native(*a,**kw):
   if stale[0]:live[0]={}
   raise error
  fake=NS(record_diagnostic=lambda *a:None)
  from unittest.mock import patch
  namespace={'current_message_event':NS(get=lambda:event),'setting':lambda e:live[0],'current':lambda e:True,'metrics':metrics,'protocol_action_original':native,'bot_pipeline':bot_pipeline,'time':time}
  exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),'boundary','exec'),namespace)
  with patch.dict(sys.modules,{'model_cache':fake}):
   with self.assertRaises(Failure) as caught:await namespace['action_original'](client,'send_private_msg')
   self.assertIs(caught.exception,error);self.assertEqual(metrics['a']['lastDelivery']['reason'],'qq_write_restricted');self.assertNotIn('b',metrics)
   metrics.clear();stale[0]=True
   with self.assertRaises(Failure):await namespace['action_original'](client,'send_private_msg')
   self.assertEqual(metrics,{})
   live[0]=lease;stale[0]=False
   with self.assertRaises(Failure):await namespace['action_original'](client,'get_status')
   self.assertEqual(metrics,{})
if __name__=='__main__':unittest.main()
