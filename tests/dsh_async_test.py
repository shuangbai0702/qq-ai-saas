"""Accepted tasks outlive foreground turns; no real QQ or paid model calls."""
import asyncio,copy,hashlib,json,sqlite3,sys,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,patch
sys.path[:0]=[str(Path('references/astrbot').resolve()),str(Path('adapters/astrbot').resolve())]
from aiohttp import web
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.astrbot_message import AstrBotMessage,MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.message.components import Plain
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from behavior_store import BehaviorStore
from bot_pipeline import Work
from context_protocol import event_message,scoped_event_hash
from history_sources_test import seed,png
from group_actions import tool_action_id
import dsh_tools,dsh_work,dsh_runtime,pipeline_tools,tool_completion


class AsyncDelegation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder=tempfile.TemporaryDirectory();self.settings={'botId':'bot','tenantId':'tenant','generation':1,'revision':1,'root':self.folder.name,'expectedUin':'99999','config':{'behavior':{'ownerUin':'12345'}}}
        self.store=BehaviorStore(Path(self.folder.name)/'behavior.sqlite');self.db=self.store.db;self.all={'bot':self.settings}
        self.entered={};self.releases={};self.requests=[];self.enqueued=[]
        async def delegate(request):
            body=await request.json();self.requests.append(body);call=body['delegationId']
            self.entered[call].set();await self.releases[call].wait()
            return web.Response(text=json.dumps({'type':'final','text':'result '+call})+'\n',content_type='application/x-ndjson')
        async def completion(request):
            job=pipeline_tools.completion(self.store.pipeline,self.settings,{'enabled':False,'settingsRevision':999})
            return web.json_response({'completion':{**job,'workId':job['work_id'],'scope':job['origin_scope'],'senderId':job['sender_id'],'eventId':job['origin_event'],'revision':job['config_revision'],'objective':job['input']['goal']} if job else None})
        async def acknowledge(request):
            data=await request.json();return web.json_response(pipeline_tools.acknowledge(self.store.pipeline,data['id'],data['owner'],data['status']))
        app=web.Application();app.router.add_post('/delegate',delegate);app.router.add_post('/internal/v1/bots/bot/tools/completion',completion);app.router.add_post('/internal/v1/bots/bot/tools/completion-ack',acknowledge)
        self.runner=web.AppRunner(app);await self.runner.setup();site=web.TCPSite(self.runner,'127.0.0.1',0);await site.start()
        url='http://127.0.0.1:'+str(site._server.sockets[0].getsockname()[1]);self.bridge={**{k:self.settings[k] for k in ('botId','tenantId','generation','revision')},'version':2,'mode':'production','url':url+'/delegate','token':'a'*64}
        folder=Path(self.folder.name)/'ai';folder.mkdir();(folder/'dsh-bridge.json').write_text(json.dumps(self.bridge),encoding='utf8')
        (folder/'bilibili-bridge.json').write_text(json.dumps({**self.bridge,'version':1,'url':url,'hasCompletions':True}),encoding='utf8')
        self.meta=PlatformMetadata('aiocqhttp','fixture','bot');bot=NS(get_status=AsyncMock(return_value={'online':True}),get_login_info=AsyncMock(return_value={'user_id':99999}))
        self.platform=NS(meta=lambda:self.meta,bot=bot,create_event=lambda msg:AiocqhttpMessageEvent(msg.message_str,msg,self.meta,msg.session_id,bot),commit_event=self.enqueued.append)
        self.core=NS(platform_manager=NS(get_insts=lambda:[self.platform]),event_bus=NS(stopped_platforms=[]),star_context=None)
        msg=AstrBotMessage();msg.type=MessageType.FRIEND_MESSAGE;msg.self_id='99999';msg.session_id='12345';msg.message_id='origin';msg.sender=MessageMember(user_id='12345',nickname='owner');msg.message=[Plain('task')];msg.message_str='task'
        self.event=self.platform.create_event(msg);self.event.set_extra('_hosted_lease',self.settings);self.event.set_extra('_hosted_journal_scope','bot_shared')
        self.work=Work('bot','private:12345','12345','99999','origin','message',time.time(),self.settings);self.event.set_extra('_hosted_pipeline',self.work)
        self.db.execute("INSERT INTO pipeline_events(scope,subject,event,at,source,stage,status,reason) VALUES(?,?,?,?,'message','model','received','')",(self.work.scope,self.work.subject,'origin',time.time()));self.db.commit()
        self.context=ContextWrapper(context=NS(event=self.event))
    async def asyncTearDown(self):
        for release in self.releases.values():release.set()
        for task in tuple(self.store.dsh_tasks.values()):task.cancel()
        await asyncio.gather(*tuple(self.store.dsh_tasks.values()),return_exceptions=True)
        await self.runner.cleanup();self.store.close();self.folder.cleanup()
    async def admit(self,call,goal='unique objective sentinel'):
        self.entered[call]=asyncio.Event();self.releases[call]=asyncio.Event()
        token=tool_action_id.set(call)
        try:
            tool=dsh_tools.tools(self.settings,self.event,lambda:True,self.db,self.bridge)[0]
            result=[r async for r in FunctionToolExecutor._execute_local(tool,self.context,goal=goal)]
            return json.loads(result[0].content[0].text)
        finally:tool_action_id.reset(token)
    def jobs(self):return [pipeline_tools.view(v) for v in pipeline_tools.rows(self.db) if v['request']['operation']=='dsh_delegate']
    async def test_private_owner_group_read_after_origin_settled(self):
        from dsh_group_tools import GroupReadBridge
        self.settings['config']['groups']=['55555']
        await self.admit('group-history')
        self.db.execute("UPDATE pipeline_events SET status='sent' WHERE event='origin'");self.db.commit()
        job,=dsh_work.claim(self.db,self.settings,{})
        event=dsh_runtime.task_event(self.platform,self.settings,job)
        event.bot=NS(get_login_info=AsyncMock(return_value={'user_id':'99999'}),
          get_group_list=AsyncMock(return_value=[{'group_id':55555}]),
          get_group_member_info=AsyncMock(return_value={'user_id':'12345'}),
          get_group_member_list=AsyncMock(return_value=[]))
        bridge=GroupReadBridge(self.settings,event,lambda:True,self.db,NS(context=NS(event=event)),dsh_work.proof(job))
        self.assertEqual([r['id'] for r in bridge.catalog()],['hosted_qq_group_context'])
        with self.assertRaisesRegex(ValueError,'target_denied'):
            await bridge.execute('hosted_qq_group_context',{'group_id':'66666'})
        event.bot.get_login_info.assert_not_awaited()
        self.db.execute("INSERT INTO memory_pending(scope,subject,event,question,answer,at) VALUES('group:55555','12345','msg','hello group','',?)",(time.time(),))
        self.assertIn('hello group',await bridge.execute('hosted_qq_group_context',{'group_id':'55555'}))
        self.settings['config']['behavior']['ownerUin']='67890'
        self.assertEqual(bridge.catalog(),[])
        self.db.execute("UPDATE pipeline_events SET lease_owner='new' WHERE source='tool'")
        with self.assertRaisesRegex(ValueError,'lease_stale'):bridge.catalog()

    async def test_native_acceptance_parallel_progress_and_one_queued_result(self):
        first=await self.admit('first');second=await self.admit('second','other task')
        self.assertEqual(first['execution'],'pending');self.assertNotIn('sentinel',json.dumps(first));self.assertEqual(self.requests,[])
        self.assertEqual(self.context.tool_call_timeout,120)
        again=await self.admit('first');self.assertEqual(again,first);self.assertEqual(len(self.jobs()),2)
        self.db.execute("UPDATE pipeline_events SET status='sent' WHERE source='message'");self.db.commit()
        # The original foreground has finished and another turn may run.
        self.store.active=1;dsh_runtime.advance(self.core,'bot',self.settings,self.store,self.all)
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in self.entered.values())),5)
        self.assertEqual(self.store.active,1);self.assertEqual(len(self.store.dsh_tasks),2)
        self.releases['second'].set();await asyncio.wait_for(self.store.dsh_tasks[self.jobs()[1]['id']],5)
        self.assertEqual(self.jobs()[0]['state'],'claimed');self.assertEqual(self.jobs()[1]['completion_state'],'pending')
        seed(self.db,[event_message({'scope':self.work.scope,'event_id':'origin','sender_id':'12345'},'task'),{'role':'assistant','content':'','tool_calls':[{'id':'second','type':'function','function':{'name':'dsh_delegate','arguments':'{"goal":"other task"}'}}]},{'role':'tool','tool_call_id':'second','content':'accepted'}])
        before=self.db.execute('SELECT payload,sha FROM fishbot_readonly_journals').fetchall();self.store.active=0
        self.assertTrue(await tool_completion.resume_completion(self.core,'bot',self.settings,self.store,self.all));self.assertEqual(len(self.enqueued),1)
        event=self.enqueued[0];self.assertIn('result second',event.message_str);self.assertNotIn('other task',event.message_str)
        # The original pipeline's duplicate identity guards an already queued result.
        self.store.pipeline.bind(event,self.settings)
        self.db.execute("UPDATE pipeline_events SET status='sent',attempted=1,execution_started=1 WHERE event=?",(event.message_obj.message_id,));self.db.commit()
        job=self.jobs()[1];pipeline_tools.acknowledge(self.store.pipeline,job['id'],job['completion_owner'],'pending')
        self.assertEqual(self.jobs()[1]['completion_state'],'unknown')
        self.assertFalse(await tool_completion.resume_completion(self.core,'bot',self.settings,self.store,self.all));self.assertEqual(len(self.enqueued),1)
        self.assertEqual(self.db.execute('SELECT payload,sha FROM fishbot_readonly_journals').fetchall(),before)
        self.assertIsNone(pipeline_tools.claim(self.store.pipeline,'bilibili-worker'))
        self.store.active=0
    async def test_task_proof_cancel_restart_and_generation_fences(self):
        await self.admit('one');job=dsh_work.claim(self.db,self.settings,{})[0];proof=dsh_work.proof(job)
        self.db.execute("UPDATE pipeline_events SET status='completed' WHERE source='message'");self.db.commit()
        self.assertEqual(pipeline_tools.validate_parent(self.db,self.settings,proof)['scope'],self.work.scope)
        for change in ({'sender_id':'other'},{'origin_scope':'private:67890'},{'generation':2},{'delegation':{**proof['delegation'],'owner':'other'}}):
            with self.assertRaises(ValueError):pipeline_tools.validate_parent(self.db,self.settings,{**proof,**change})
        replacement=dsh_work.claim(self.db,self.settings,{})[0]
        self.assertEqual(replacement['id'],job['id']);self.assertNotEqual(replacement['lease_owner'],job['lease_owner'])
        self.assertFalse(dsh_work.finish(self.db,job['id'],job['lease_owner'],{'text':'late replaced owner'}))
        job=replacement;self.assertTrue(dsh_work.renew(self.db,self.settings,job['id'],job['lease_owner']))
        # A restart cannot replay a started native tool/write, even with a fresh lease.
        self.assertEqual(dsh_work.claim(self.db,self.settings,{}),[])
        lost=pipeline_tools.view(pipeline_tools.row(self.db,job['id']));self.assertEqual(lost['result']['error']['code'],'executor_interrupted');self.assertEqual(lost['completion_state'],'pending')
        self.assertFalse(dsh_work.finish(self.db,job['id'],job['lease_owner'],{'text':'late old success'}))
        pipeline_tools.refresh_completions(self.db,{**self.settings,'generation':2},{})
        self.assertEqual(pipeline_tools.view(pipeline_tools.row(self.db,job['id']))['completion_state'],'stale')
    async def test_store_close_joins_background_owner_before_closing_storage(self):
        await self.admit('close');dsh_runtime.advance(self.core,'bot',self.settings,self.store,self.all)
        await asyncio.wait_for(self.entered['close'].wait(),5)
        job=self.jobs()[0];task=self.store.dsh_tasks[job['id']]
        self.store.close()
        self.assertTrue(self.store.closing);self.assertFalse(self.store.storage_closed)
        self.assertEqual(self.db.execute('SELECT 1').fetchone(),(1,))
        await asyncio.gather(task,return_exceptions=True)
        self.assertTrue(self.store.storage_closed);self.assertEqual(self.store.dsh_tasks,{})
        restored=sqlite3.connect(Path(self.folder.name)/'behavior.sqlite')
        try:
            value=pipeline_tools.view(pipeline_tools.row(restored,job['id']))
            self.assertEqual(value['result']['error']['code'],'task_interrupted')
            self.assertEqual(value['completion_state'],'pending')
            self.assertEqual(dsh_work.claim(restored,self.settings,{}),[])
        finally:restored.close()

    async def test_compaction_keeps_only_unfinished_task_then_retires_consumed_result(self):
        await self.admit('one');job=dsh_work.claim(self.db,self.settings,{})[0]
        original={scoped_event_hash('private:12345','origin')}
        self.assertEqual(pipeline_tools.retire_batch(self.db,'private:12345',original),0)
        self.assertIn('原目标：unique objective sentinel',tool_completion.dsh_prompt(self.db,'one','unique objective sentinel','new result','bot_shared'))
        dsh_work.finish(self.db,job['id'],job['lease_owner'],{'execution':'completed','receipt':{'status':'not_applicable'},'text':'new result'})
        claimed=pipeline_tools.completion(self.store.pipeline,self.settings,{'enabled':False,'settingsRevision':42});self.assertIsNotNone(claimed)
        self.assertFalse(pipeline_tools.acknowledge(self.store.pipeline,job['id'],claimed['owner'],'done')['updated'])
        seed(self.db,[event_message({'scope':self.work.scope,'event_id':'dsh-result:'+job['id'],'sender_id':'12345'},'new result')])
        self.assertTrue(pipeline_tools.acknowledge(self.store.pipeline,job['id'],claimed['owner'],'done')['updated'])
        self.assertEqual(pipeline_tools.retire_batch(self.db,'private:12345',{scoped_event_hash('private:12345','dsh-result:'+job['id'])}),1)
        self.assertIsNone(pipeline_tools.row(self.db,job['id'])['request']);self.assertIsNone(pipeline_tools.row(self.db,job['id'])['result'])
    async def test_validation_and_public_failure_notice_remain_truthful(self):
        from tool_outcome import structured
        token=tool_action_id.set('invalid')
        try:
            tool=dsh_tools.tools(self.settings,self.event,lambda:True,self.db,self.bridge)[0]
            result=await structured(tool).call(self.context,goal=' ')
            self.assertIn('委托执行未完成',result);self.assertEqual(self.jobs(),[])
            with self.assertRaises(ValueError):json.loads(result)
        finally:tool_action_id.reset(token)

    async def test_cancelled_before_admission_redelivers_result_not_external_work(self):
        await self.admit('cancel');job=dsh_work.claim(self.db,self.settings,{})[0]
        dsh_work.finish(self.db,job['id'],job['lease_owner'],{'text':'only result'})
        async def wake():
            return await tool_completion.resume_completion(self.core,'bot',self.settings,self.store,self.all)
        self.assertTrue(await wake())
        old=self.enqueued[0];pipeline=self.store.pipeline
        work=pipeline.bind(old,self.settings)
        work.stage('observe');work.stop('cancelled','blocked');pipeline.finish(work,{})
        self.assertFalse(tool_completion.acknowledge_received(self.store,old,work))
        value=pipeline_tools.row(self.db,job['id']);value['request']['completion']['until']=0
        pipeline_tools.save_request(self.db,value);self.db.commit()
        self.assertTrue(await wake());self.assertEqual(len(self.enqueued),2)
        self.assertFalse(pipeline_tools.acknowledge(pipeline,job['id'],value['request']['completion']['owner'],'pending')['updated'])
        new=self.enqueued[-1];retry=pipeline.bind(new,self.settings)
        self.assertTrue(retry.ledger_owner);self.assertEqual(work.event_id,retry.event_id)
        self.assertEqual(new.message_str,old.message_str)
        self.assertEqual(dsh_work.claim(self.db,self.settings,{}),[])
        retry.stage('observe');retry.stage('admission');retry.stop('cancelled','blocked');pipeline.finish(retry,{})
        value=pipeline_tools.row(self.db,job['id']);value['request']['completion']['until']=0
        pipeline_tools.save_request(self.db,value);self.db.commit()
        self.assertFalse(await wake());self.assertEqual(self.jobs()[0]['completion_state'],'unknown')
        before=self.db.total_changes
        for _ in range(3):pipeline_tools.handle(pipeline,self.settings,'pending',{})
        self.assertEqual(self.db.total_changes,before)
        self.assertEqual(len(self.enqueued),2)

    async def test_expired_queue_owner_and_legacy_null_execution_are_not_replay_authority(self):
        await self.admit('old');job=dsh_work.claim(self.db,self.settings,{})[0]
        dsh_work.finish(self.db,job['id'],job['lease_owner'],{'text':'result'})
        async def wake():
            return await tool_completion.resume_completion(self.core,'bot',self.settings,self.store,self.all)
        def expire():
            value=pipeline_tools.row(self.db,job['id']);value['request']['completion']['until']=0
            with self.db:pipeline_tools.save_request(self.db,value)
        self.assertTrue(await wake());expire();self.assertTrue(await wake())
        old,new=self.enqueued
        self.assertEqual(self.store.pipeline.bind(old,self.settings).status,'duplicate')
        work=self.store.pipeline.bind(new,self.settings)
        self.assertTrue(work.ledger_owner)
        work.stop('cancelled','blocked');self.store.pipeline.finish(work,{})
        self.db.execute("UPDATE pipeline_events SET execution_started=NULL WHERE event=?",(work.event_id,))
        expire()
        self.assertFalse(await wake())
        self.assertEqual(self.jobs()[0]['completion_state'],'unknown')
        self.assertEqual(len(self.enqueued),2)

    async def test_result_ack_requires_journal_acceptance_and_slow_consumer_converges(self):
        await self.admit('ack');job=dsh_work.claim(self.db,self.settings,{})[0]
        dsh_work.finish(self.db,job['id'],job['lease_owner'],{'text':'ack result'})
        journal=seed(self.db,[event_message({'scope':self.work.scope,'event_id':'origin','sender_id':'12345'},'original request')])
        self.assertTrue(await tool_completion.resume_completion(self.core,'bot',self.settings,self.store,self.all))
        event=self.enqueued[0];work=self.store.pipeline.bind(event,self.settings)
        self.assertFalse(tool_completion.acknowledge_received(self.store,event,work))
        value=pipeline_tools.row(self.db,job['id']);value['request']['completion']['until']=0
        pipeline_tools.save_request(self.db,value)
        self.db.execute("UPDATE pipeline_events SET execution_started=1 WHERE event=?",(work.event_id,));self.db.commit()
        pipeline_tools.refresh_completions(self.db,self.settings,{})
        self.assertEqual(self.jobs()[0]['completion_state'],'unknown')
        # Append through the real Journal; the accepted prefix stays identical.
        before=copy.deepcopy(journal.last.wire)
        journal=seed(self.db,journal.last.base+[event_message({'scope':work.scope,'event_id':work.event_id,'sender_id':'12345'},event.message_str)])
        self.assertEqual(journal.last.wire[:len(before)],before)
        event.set_extra('_hosted_journal_scope','bot_shared')
        self.assertTrue(tool_completion.acknowledge_received(self.store,event,work))
        self.assertFalse(tool_completion.acknowledge_received(self.store,event,work))
        self.assertEqual(pipeline_tools.view(pipeline_tools.row(self.db,job['id']))['completion_state'],'done')
        self.assertIsNone(pipeline_tools.completion(self.store.pipeline,self.settings,{}))

    async def test_unknown_consumer_can_finish_without_being_replayed(self):
        await self.admit('slow');job=dsh_work.claim(self.db,self.settings,{})[0]
        dsh_work.finish(self.db,job['id'],job['lease_owner'],{'text':'result'})
        self.assertTrue(await tool_completion.resume_completion(self.core,'bot',self.settings,self.store,self.all))
        event=self.enqueued[0];work=self.store.pipeline.bind(event,self.settings)
        value=pipeline_tools.row(self.db,job['id']);value['request']['completion']['until']=0
        pipeline_tools.save_request(self.db,value)
        self.db.execute("UPDATE pipeline_events SET execution_started=1 WHERE event=?",(work.event_id,));self.db.commit()
        pipeline_tools.refresh_completions(self.db,self.settings,{})
        self.assertEqual(self.jobs()[0]['completion_state'],'unknown')
        self.assertIsNone(pipeline_tools.completion(self.store.pipeline,self.settings,{}))
        seed(self.db,[event_message({'scope':work.scope,'event_id':work.event_id,'sender_id':work.subject},event.message_str)])
        work.attempted=work.confirmed=1
        self.store.pipeline.finish(work,{})
        pipeline_tools.refresh_completions(self.db,self.settings,{})
        self.assertEqual(pipeline_tools.view(pipeline_tools.row(self.db,job['id']))['completion_state'],'done')

    async def test_actual_sdk_http_wire_records_one_call_and_acceptance_while_dsh_is_still_running(self):
        import httpx,runtime_bootstrap,tenant_tools
        from native_internal import RunControl,run
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        runtime_bootstrap.initialize_runtime_bootstrap()
        wires=[];call='wire-delegation';goal='WIRE_UNIQUE_DELEGATION_OBJECTIVE'
        self.entered[call]=asyncio.Event();self.releases[call]=asyncio.Event()
        async def provider_http(request):
            wire=await request.json();wires.append(wire)
            message={'role':'assistant','content':'正常继续聊天'};finish='stop'
            if len(wires)==1:
                message={'role':'assistant','content':None,'tool_calls':[{'id':call,'type':'function','function':{'name':'dsh_delegate','arguments':json.dumps({'goal':goal})}}]};finish='tool_calls'
            return web.json_response({'id':'fixture','model':'fixture','choices':[{'index':0,'message':message,'finish_reason':finish}],'usage':{'prompt_tokens':100,'completion_tokens':10,'total_tokens':110}})
        app=web.Application();app.router.add_post('/v1/chat/completions',provider_http)
        runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        original_reset=ToolLoopAgentRunner.reset;original_calls=ToolLoopAgentRunner._handle_function_tools
        provider=None
        try:
            # Use the production call-ID binding and actual SDK HTTP provider.
            tenant_tools._install_tool_catalog(lambda event:False)
            url='http://127.0.0.1:'+str(site._server.sockets[0].getsockname()[1])+'/v1'
            with patch.object(ProviderOpenAIOfficial,'_create_http_client',lambda p,c:httpx.AsyncClient(trust_env=False,timeout=10)):
                provider=ProviderOpenAIOfficial({'id':'dsh-acceptance-wire','type':'openai_chat_completion','model':'fixture','key':['fixture'],'api_base':url},{})
            tool=dsh_tools.tools(self.settings,self.event,lambda:True,self.db,self.bridge)[0]
            final=await run(provider,RunControl(4,4,100000,10,lambda:True),'委托调查后继续聊天','fixture system',[tool],context=self.context.context)
            self.assertEqual(final['status'],'completed');self.assertEqual(final['text'],'正常继续聊天')
            self.assertEqual(len(wires),2);self.assertEqual(self.requests,[])
            messages=wires[-1]['messages'];self.assertEqual(json.dumps(messages).count(goal),1)
            receipt=next(m for m in messages if m.get('role')=='tool');self.assertEqual(receipt['tool_call_id'],call)
            self.assertEqual(json.loads(receipt['content'])['execution'],'pending');self.assertNotIn(goal,receipt['content'])
            self.db.execute("UPDATE pipeline_events SET status='sent' WHERE source='message'");self.db.commit()
            dsh_runtime.advance(self.core,'bot',self.settings,self.store,self.all)
            await asyncio.wait_for(self.entered[call].wait(),5)
            self.assertFalse(self.releases[call].is_set())
            other=await run(provider,RunControl(2,2,100000,10,lambda:True),'后来收到的新消息','fixture system',context=self.context.context)
            self.assertEqual(other['text'],'正常继续聊天');self.assertFalse(self.releases[call].is_set())
            self.assertEqual(self.jobs()[0]['state'],'claimed')
        finally:
            ToolLoopAgentRunner.reset=original_reset;ToolLoopAgentRunner._handle_function_tools=original_calls
            if provider:await provider.client.close()
            await runner.cleanup()

if __name__=='__main__':unittest.main()
