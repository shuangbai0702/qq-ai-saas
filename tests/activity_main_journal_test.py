"""Pinned SDK HTTP wire and durable activation accounting; no network/QQ."""
import asyncio,copy,json,os,sys,tempfile,time,unittest,uuid
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch,AsyncMock
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]
TEMP=tempfile.TemporaryDirectory();os.environ['ASTRBOT_ROOT']=TEMP.name
import runtime_bootstrap
runtime_bootstrap.initialize_runtime_bootstrap()
from slim_bootstrap import install
install()
import httpx
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
from astrbot.core.platform.platform_metadata import PlatformMetadata
from behavior import install_runtime,BehaviorStore
from activation_rounds import record,valid,settled,split_material
from context_protocol import source,model_json,SOURCE
from readonly_journal import ReadonlyJournal


class Activity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # A production worker installs once. Each test creates a new worker;
        # verify close restores the original descriptors, including inherited methods.
        from astrbot.core.pipeline.scheduler import PipelineScheduler
        from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import InternalAgentSubStage
        from aiocqhttp import CQHttp
        targets={ProviderOpenAIOfficial:['_query','text_chat','text_chat_stream','_prepare_chat_payload','_resolve_image_part','_apply_provider_specific_request_overrides','_handle_api_error'],
                 PipelineScheduler:['execute'],WakingCheckStage:['process'],AiocqhttpAdapter:['commit_event','send_by_session','_convert_handle_message_event'],
                 AiocqhttpMessageEvent:['_dispatch_send','send'],ToolLoopAgentRunner:['reset','_iter_llm_responses_with_fallback','step','_handle_function_tools'],InternalAgentSubStage:['_save_to_history'],CQHttp:['call_action']}
        self.sdk_hooks=[(owner,name,owner.__dict__.get(name)) for owner,names in targets.items() for name in names]
        # This fixture tests Journal/SDK transport, with no runtime HTTP bridge.
        # Shared cycle-budget enforcement is exercised by its dedicated tests.
        self.budget_binding=patch('model_request_budget.bind',return_value=None)
        self.budget_binding.start()
        self.requests=[];self.tool_step=False;self.request_gate=None
        async def handler(request):
            body=json.loads(request.content);self.requests.append(body)
            if getattr(self,'response_status',None):
                return httpx.Response(self.response_status,json={'error':{'message':'fixture request limit','type':'rate_limit_error','code':'rate_limit_exceeded'}})
            if self.request_gate:
                entered,release=self.request_gate;entered.set();await release.wait()
            msg={'role':'assistant','content':'[NO_REPLY]'};finish='stop'
            if self.tool_step:
                self.tool_step=False;finish='tool_calls'
                msg={'role':'assistant','content':None,'tool_calls':[{'id':'read-context','type':'function','function':{'name':'inspect_context','arguments':'{}'}}]}
            usage={'prompt_tokens':100,'completion_tokens':10,'total_tokens':110}
            base={'id':'fixture','model':'fixture','created':1}
            if body.get('stream'):
                for index,call in enumerate(msg.get('tool_calls',[])):call['index']=index
                rows=[{'choices':[{'index':0,'delta':msg,'finish_reason':None}]},
                      {'choices':[{'index':0,'delta':{},'finish_reason':finish}]},
                      {'choices':[],'usage':usage}]
                chunks=['data: '+json.dumps(dict(base,object='chat.completion.chunk',**row)) for row in rows]
                return httpx.Response(200,headers={'content-type':'text/event-stream'},text='\n\n'.join([*chunks,'data: [DONE]','']))
            return httpx.Response(200,json={**base,'usage':usage,'choices':[{'index':0,'message':msg,'finish_reason':finish}]})
        with patch.object(ProviderOpenAIOfficial,'_create_http_client',lambda p,c:httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            self.provider=ProviderOpenAIOfficial({'id':'activity-fixture','type':'openai_chat_completion','model':'fixture','key':['fixture'],'api_base':'https://fixture.invalid/v1'}, {})
        self.settings={'qq':{'tenantId':'tenant','botId':'bot','generation':1,'revision':1,'expectedUin':'90000000','root':str(Path(TEMP.name)/uuid.uuid4().hex),'config':{'systemPrompt':'Synthetic stable persona','proactive':True,'behavior':{'memory':True,'enabled':True,'memeEnabled':False,'groupParticipationGroups':[],'naturalConversation':False,'memorySummary':False}}}}
        self.core=NS(event_bus=NS(stopped_platforms=set()),provider_manager=NS(inst_map={'platform-model':self.provider}),platform_manager=NS(get_insts=lambda:[NS(meta=lambda:PlatformMetadata('aiocqhttp','fixture','qq'),bot=NS())]))
        from aiocqhttp import CQHttp
        self.native_calls=[]
        async def native(bot,action,**params):
            self.native_calls.append((action,params))
            if action=='get_login_info':return {'user_id':90000000}
            if action=='get_friend_list':return [{'user_id':12345678}]
            if action=='send_private_msg':return {'message_id':123}
            raise AssertionError(action)
        self.native_patch=patch.object(CQHttp,'call_action',native);self.native_patch.start()
        self.runtime=install_runtime(self.core,self.settings);self.runtime['manage']('qq',{'action':'list'})
        self.brain=self.core._hosted_autonomous;self.st=self.runtime['stores']['qq']
        import shared_context
        shared_context.initialize(self.st.db);self.st.shared_context=True;self.st.reflection.shared_context=True
    async def asyncTearDown(self):
        self.budget_binding.stop()
        self.runtime['close']()
        self.native_patch.stop()
        for owner,name,original in self.sdk_hooks:
            self.assertIs(owner.__dict__.get(name),original,f'leaked hook {owner.__name__}.{name}')
        await self.provider.client.close()
    def activation_request(self,identifier=None,continuation=False,action_patch=None):
        identifier=identifier or str(uuid.uuid4());cycle=str(uuid.uuid4())
        policy={'tenantId':'tenant','botId':'bot','generation':1,'revision':1,'epoch':1,'until':time.time()*1000+14000,'cycleId':cycle,'actionId':identifier,'config':{'mode':'active','rollout':'live','activityEnabled':True,'maxSleepSeconds':86400}}
        self.brain.install('qq',policy)
        work={k:policy[k] for k in ('tenantId','botId','generation','revision','epoch','cycleId')}
        work.update(id=identifier,principal='autonomous-service',expiresAt=time.time()*1000+30000,budget={'modelCalls':4,'toolCalls':4,'tokens':100000,'seconds':15,'externalActions':1})
        action={'kind':'research','target':'','objective':'Choose autonomously','autonomousMoment':not continuation,'continuationOfMoment':continuation,'goalSnapshot':{'goals':[{'id':'goal-one','title':'EXACT_CURRENT_GOAL','source':{'scope':'self'}}],'actions':[],'effects':[]}}
        if continuation:action['continuation']={'id':'effect-complete','parentActionId':'original','result':{'status':'completed','evidence':['actual result']}}
        if action_patch:action.update(action_patch)
        return {'work':work,'action':action}

    async def activate(self,identifier=None,continuation=False,action_patch=None):
        return await self.brain.execute('qq',self.activation_request(identifier,continuation,action_patch))
    async def test_receipt_evidence_keeps_protocol_origin(self):
        effects=[{'id':'video-op','source':'bilibili','status':'confirmed'},
                 {'id':'qq-op','source':'dsh','status':'confirmed'},
                 {'id':'pending','source':'bilibili','status':'unknown'}]
        with patch('pipeline_tools.work_effects',return_value=effects) as lookup:
            result=await self.activate('original-work')
        lookup.assert_called_once_with(self.st.pipeline,'original-work')
        labels={e['reference']:e['source'] for e in result['evidence']}
        self.assertEqual(labels['video-op'],'bilibili_receipt')
        self.assertEqual(labels['qq-op'],'qq_protocol_receipt')
        self.assertNotIn('pending',labels)
        self.assertEqual(result['status'],'partial')

    async def test_configured_persona_survives_pre_sdk_projection_and_next_request_prefix(self):
        from context_protocol import persona_reference,model_json
        await self.activate()
        first=copy.deepcopy(self.requests[-1]['messages'])
        persona=self.settings['qq']['config']['systemPrompt']
        self.assertIn(persona_reference(persona),first)
        self.assertEqual(model_json(first).count(persona),1)
        await self.activate()
        self.assertEqual(self.requests[-1]['messages'][:len(first)],first)
        self.assertEqual(model_json(self.requests[-1]['messages']).count(persona),1)

    async def test_due_goal_reference_reaches_sdk_once_without_a_goal_snapshot(self):
        due={'id':'00000000-0000-4000-8000-000000000099','revision':3,'status':'active','notBefore':int(time.time()*1000)-1000}
        with patch('autonomous_goals.manifest',return_value={'fixture':True}):
            await self.activate(action_patch={'activationTrigger':'handoff-due','dueGoal':due})
        self.assertEqual(len(self.requests),1)
        wire=json.dumps(self.requests[-1]['messages'],ensure_ascii=False)
        tools=json.dumps(self.requests[-1]['tools'],ensure_ascii=False)
        self.assertIn('reviewAfterSeconds',tools)
        self.assertIn('DSH会回传',tools)
        self.assertIn('平台激活',wire)
        self.assertEqual(wire.count('到期目标按进展结算或改期。'),1)
        self.assertNotIn('reviewAfterSeconds',wire)
        self.assertEqual(wire.count(due['id']),1);self.assertIn('NO_REPLY或激活完成不等于履约',json.dumps(self.requests[-1]['tools'],ensure_ascii=False))
        self.assertNotIn('EXACT_CURRENT_GOAL',wire)
        first=copy.deepcopy(self.requests[-1]['messages'])
        with patch('autonomous_goals.manifest',return_value={'fixture':True}):
            await self.activate(action_patch={'activationTrigger':'handoff-due','dueGoal':due})
        self.assertEqual(len(self.requests),2)
        self.assertEqual(self.requests[-1]['messages'][:len(first)],first)
        self.assertEqual(json.dumps(self.requests[-1]['messages']).count(due['id']),1,'unchanged Goal reference must not replay')
        self.assertNotIn('DSH会回传',model_json(self.requests[-1]['messages']))
    async def test_checkpoint_callback_supplies_authoritative_persona_for_licensed_normalization(self):
        with patch('semantic_async.finish',new_callable=AsyncMock,return_value={'retired':1,'pending':0}) as finish:
            await self.st.reflection.checkpoint_callback('bot_shared')
        self.assertEqual(finish.await_args.args[1]['_persona'],self.settings['qq']['config']['systemPrompt'])
        self.assertEqual(finish.await_args.args[2],'bot_shared')
        self.assertTrue(finish.await_args.args[3]())
    async def test_foreground_task_permit_failure_returns_tool_result_but_real_invalidation_cancels(self):
        request=self.activation_request();event=self.brain.make_event('qq',request['work'],'private:12345678','foreground request','90000000')
        valid=True
        tools=self.brain.foreground_tools('qq',event,lambda:valid)
        context=NS(context=NS(event=event))
        self.brain.policies['qq']['until']=time.time()*1000-1
        for tool in tools:
            if tool.name not in ('propose_background_task','cancel_background_task'):continue
            args={'objective':'以后提醒'} if tool.name=='propose_background_task' else {}
            result=json.loads(await tool.call(context,**args))
            self.assertEqual(result['reason'],'permit_expired');self.assertFalse(result['queued'])
            valid=False
            with self.assertRaises(asyncio.CancelledError):await tool.call(context,**args)
            valid=True
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM pipeline_handoffs').fetchone()[0],0)
    async def test_real_sdk_rate_limit_remains_failed_in_pipeline_settlement(self):
        self.response_status=429;request=self.activation_request()
        result=await self.brain.execute('qq',request)
        self.assertEqual(result['status'],'blocked',result)
        row=self.st.db.execute('SELECT status,reason FROM pipeline_events WHERE event=?',(request['work']['id'],)).fetchone()
        self.assertEqual(row[0],'blocked');self.assertNotEqual(row[1],'no_output')
        from main_model import retry_seconds
        self.assertGreater(retry_seconds(self.provider),0)
        self.assertEqual(len(self.requests),1)
        self.assertFalse(any(action.startswith('send_') for action,_ in self.native_calls))
    async def test_404_keeps_wire_but_only_successful_silence_counts(self):
        from main_model import retry_seconds
        self.response_status=404
        self.assertEqual((await self.activate())['status'],'blocked')
        self.assertGreater(retry_seconds(self.provider),0)
        wire=copy.deepcopy(self.requests[0]['messages'])
        self.assertEqual(self.st.reflection.health_snapshot('bot_shared')['newCompleteRounds'],0)
        self.response_status=None
        self.assertEqual((await self.activate())['status'],'completed')
        self.assertEqual(self.requests[-1]['messages'][:len(wire)],wire)
        self.assertEqual(retry_seconds(self.provider),0)
        self.assertEqual(self.st.reflection.health_snapshot('bot_shared')['newCompleteRounds'],1)

    async def test_scheduled_private_reply_passes_native_guard_only_with_exact_reservation(self):
        await self.scheduled_private_reply()

    async def test_scheduled_private_reply_survives_relogin_with_current_work_and_native_guard(self):
        await self.scheduled_private_reply(prior_generation=0)

    async def scheduled_private_reply(self,prior_generation=None):
        import group_actions
        from aiocqhttp import CQHttp
        from astrbot.core.platform.astr_message_event import current_message_event
        data=self.activation_request();identity=data['work'];s=self.settings['qq'];db=self.st.db
        event=self.brain.make_event('qq',identity,'private:0','test reminder','90000000');event.bot=CQHttp()
        event.set_extra('_hosted_main_activation',True);event.set_extra('_hosted_autonomous_action',data['action'])
        self.st.pipeline.bind_internal(event,s,identity,'self','test reminder')
        request={**{k:s[k] for k in ('tenantId','botId','generation','revision')},'id':'goal',
            'eventId':'original','scope':'private:12345678','senderId':'12345678','kind':'message','at':int(time.time()*1000)-2000,'delaySeconds':1}
        if prior_generation is not None:request['generation']=prior_generation
        db.execute("INSERT INTO pipeline_handoffs VALUES(?,1,?,'accepted',?,?)",('goal',json.dumps(request),json.dumps({'goalId':'goal'}),time.time()));db.commit()
        token=current_message_event.set(event);call=group_actions.tool_action_id.set('exact-call')
        try:
            with self.assertRaises(asyncio.CancelledError):await event.bot.call_action('send_private_msg',user_id=12345678,message='unauthorized')
            with patch('autonomous_goals.manifest',return_value={'fixture':True}),patch('bridge_http.post',AsyncMock(return_value=(200,{'goals':[{'id':'goal','status':'active','source':{**request,'handoffId':'goal'}}]}))),patch('external_action_budget.update',AsyncMock()),patch('external_action_budget.settle',AsyncMock()):
                result=json.loads(await group_actions.send(event,s['config'],db,'','reminder','',lambda:True,lambda *a:None,private_user='12345678',request_id='goal',pipeline=self.st.pipeline))
            self.assertEqual(result['receipt']['status'],'confirmed',result)
            with self.assertRaises(asyncio.CancelledError):await event.bot.call_action('send_private_msg',user_id=88888888,message='wrong recipient')
            group_actions.tool_action_id.set('different-call')
            with self.assertRaises(asyncio.CancelledError):await event.bot.call_action('send_private_msg',user_id=12345678,message='another call')
            self.assertEqual([a for a,p in self.native_calls].count('send_private_msg'),1)
            self.assertEqual(self.st.pipeline.internal_result(identity['id'])['effects'][0]['status'],'confirmed')
        finally:group_actions.tool_action_id.reset(call);current_message_event.reset(token)
    async def test_old_self_system_baseline_cannot_block_shared_main_activation(self):
        from model_cache import observe_wire_request
        async def guard(request):observe_wire_request(request)
        self.provider.client._client.event_hooks['request'].append(guard)
        self.st.db.execute('INSERT INTO fishbot_system_scope_contract VALUES(?,?,?)',('self','old-self-baseline',time.time()))
        self.st.db.commit()
        result=await self.activate()
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(len(self.requests),1)
        saved=copy.deepcopy(self.st.model_journals['bot_shared'].last.wire)
        self.st.model_journals.clear()
        result=await self.activate()
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(self.requests[-1]['messages'][:len(saved)],saved)
        self.assertEqual(self.st.db.execute("SELECT system_sha FROM fishbot_system_scope_contract WHERE scope='self'").fetchone()[0],'old-self-baseline')
        self.assertIsNotNone(self.st.db.execute("SELECT system_sha FROM fishbot_system_scope_contract WHERE scope='bot_shared'").fetchone())
    async def test_scheduler_snapshot_never_builds_a_second_cognitive_context(self):
        self.brain.install('qq',{'tenantId':'tenant','botId':'bot','generation':1,'revision':1,'epoch':1,'until':time.time()*1000+14000,'config':{'mode':'active','rollout':'live','minSleepSeconds':300}})
        feedback={'at':123,'phase':'foreground_result','result':{'status':'unknown','protocolAttempts':1,'protocolConfirmed':0}}
        self.brain.feedbacks['qq']=feedback
        before=self.st.db.execute('SELECT count(*) FROM pipeline_events').fetchone()[0]
        with patch.object(self.brain,'candidates',side_effect=AssertionError('scheduler must not project social history')),patch('companion_state.context',side_effect=AssertionError('scheduler must not repeat personality/memory')):
            view=await self.brain.handle('qq','snapshot',{})
        self.assertEqual(view['modelRetrySeconds'],0)
        self.assertEqual(set(view),{'modelRetrySeconds','pendingHandoffs','agreementStates','canceledHandoffs','foregroundFeedback','event','feedbackVersion','foregroundBusy','nextEventCheckSeconds','proactiveEnabled'})
        self.assertIs(view['proactiveEnabled'],True)
        self.assertIs(view['foregroundFeedback'],feedback)
        self.assertEqual(view['feedbackVersion'],123)
        self.assertEqual(view['foregroundFeedback']['result']['status'],'unknown')
        self.st.active+=1
        try:self.assertTrue(self.brain.snapshot('qq')['foregroundBusy'])
        finally:self.st.active-=1
        self.assertFalse(hasattr(self.brain,'capability_catalog'))
        self.assertFalse(hasattr(self.brain,'observed_conversations'))
        self.assertEqual(self.requests,[])
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM pipeline_events').fetchone()[0],before)

    async def test_retired_independent_execution_has_no_work_or_model_side_effect(self):
        from autonomous_runtime import PreflightRejected
        before=self.st.db.execute('SELECT count(*) FROM pipeline_events').fetchone()[0]
        for change in ({'autonomousMoment':False},{'kind':'message','target':'private:12345678'},{'kind':'profile_signature'},{'target':'group:12345678'}):
            with self.subTest(change=change),self.assertRaisesRegex(PreflightRejected,'independent_execution_retired'):
                await self.activate(action_patch=change)
        self.st.shared_context=False
        blocked=await self.activate()
        self.assertEqual(blocked['reason'],'shared_main_context_required')
        with patch.object(self.brain,'execute',side_effect=PreflightRejected('fixture_before_submission')):
            rejected=await self.brain.handle('qq','execute',{'work':{}})
        self.assertIs(rejected['continuationAccepted'],False)
        self.assertEqual(rejected['stopReason'],'not_started')
        self.assertEqual(rejected['usage']['modelCalls'],0)
        self.assertNotIn('qq',self.brain.tasks)
        self.assertEqual(self.requests,[])
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM pipeline_events').fetchone()[0],before)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
    async def test_missing_shared_marker_never_submits_or_falls_back_to_a_channel(self):
        self.st.db.execute('DELETE FROM fishbot_shared_context')
        self.st.db.commit()
        before=self.st.db.execute('SELECT scope,state,payload,sha FROM fishbot_readonly_journals').fetchall()
        result=await self.activate()
        self.assertEqual(result['status'],'blocked',result)
        self.assertEqual(self.requests,[])
        self.assertEqual(self.st.db.execute('SELECT scope,state,payload,sha FROM fishbot_readonly_journals').fetchall(),before)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)

    async def test_same_main_wire_silent_count_tools_restart_and_busy(self):
        self.tool_step=True
        with patch('execution_memory.context',side_effect=AssertionError('automatic execution replay is forbidden')) as replay:
            first=await self.activate()
        replay.assert_not_called()
        self.assertEqual(first['status'],'completed',first)
        self.assertEqual(len(self.requests),2)
        first_wire=self.requests[0]['messages'];second_wire=self.requests[1]['messages']
        for field in ('autonomous_experience','execution_experience','execution_memory_guidance'):
            self.assertNotIn(field,model_json(first_wire))
        self.assertEqual(second_wire[:len(first_wire)],first_wire)
        origin=source(first_wire[-1]);self.assertEqual(origin['kind'],'platform_service_not_user')
        self.assertNotIn('EXACT_CURRENT_GOAL',json.dumps(first_wire[-1],ensure_ascii=False))
        self.assertNotIn('currentGoals',json.dumps(first_wire[-1],ensure_ascii=False))
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],1)
        self.assertIn('bot_shared',self.st.model_journals)
        self.assertFalse(any(isinstance(k,tuple) for k in self.st.model_journals))
        saved=copy.deepcopy(self.st.model_journals['bot_shared'].last.wire)
        self.st.model_journals.clear()  # Reload the actual durable Journal.
        second=await self.activate();self.assertEqual(second['status'],'completed',second)
        self.assertEqual(self.requests[-1]['messages'][:len(saved)],saved)
        print('ACTIVITY_WIRE_AUDIT '+json.dumps({'unit':'unicode_characters_of_canonical_json',
            'initial_messages':len(first_wire),'initial_chars':len(model_json(first_wire)),
            'initial_goal_service_chars':len(model_json(first_wire[-1])),
            'second_activation_new_messages':len(self.requests[-1]['messages'])-len(saved),
            'second_activation_new_chars':sum(len(model_json(m)) for m in self.requests[-1]['messages'][len(saved):]),
            'old_prefix_equal':True,'provider_tokens':'synthetic_fixture_not_real_usage'}))
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],2)
        await self.activate(continuation=True)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],2)
        before=len(self.requests);self.st.active=1
        try:busy=await self.activate()
        finally:self.st.active=0
        self.assertEqual(busy['reason'],'foreground_work_busy');self.assertEqual(len(self.requests),before)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],2)
    async def test_periodic_goal_read_enters_sdk_once_and_survives_restart(self):
        from unittest.mock import AsyncMock
        self.st.db.execute("INSERT INTO fishbot_guidance_cadence VALUES('bot_shared',7)");self.st.db.commit()
        read=AsyncMock(return_value=(200,{'goals':[{'id':'periodic-g','title':'SHORT_PERIODIC_GOAL','status':'active','revision':3,'reason':'NOT_REPEATED_REASON'}],'complete':True}))
        with patch('autonomous_goals.manifest',return_value={'botId':'bot','url':'https://fixture.invalid','token':'fixture'}),patch('bridge_http.post',read):
            first=await self.activate();self.assertEqual(first['status'],'completed',first)
            wire=self.requests[-1]['messages'];self.assertIn('SHORT_PERIODIC_GOAL',model_json(wire));self.assertNotIn('NOT_REPEATED_REASON',model_json(wire))
            self.assertEqual(read.await_count,1)
            self.st.model_journals.clear()
            second=await self.activate();self.assertEqual(second['status'],'completed',second)
            self.assertEqual(read.await_count,1)
            self.assertEqual(self.requests[-1]['messages'][:len(wire)],wire)

    async def test_activation_and_journal_stage_rollback_atomically(self):
        await self.activate();journal=self.st.model_journals['bot_shared'];before=copy.deepcopy(journal.last.wire)
        with patch('activation_rounds.record',side_effect=RuntimeError('injected_transaction_failure')):
            result=await self.activate()
        self.assertNotEqual(result['status'],'completed',result)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],1)
        reloaded=ReadonlyJournal(self.st.db,'bot_shared')
        self.assertEqual(reloaded.last.wire,before)

    async def test_concurrent_activation_skips_while_real_provider_in_flight(self):
        entered=asyncio.Event();release=asyncio.Event();self.request_gate=(entered,release)
        request=self.activation_request()
        first=asyncio.create_task(self.brain.execute('qq',request))
        try:
            await asyncio.wait_for(entered.wait(),5)
            second=await self.brain.execute('qq',request)
            self.assertEqual(second['reason'],'foreground_work_busy')
            self.assertEqual(second['usage']['modelCalls'],0)
        finally:release.set()
        self.assertEqual((await first)['status'],'completed')
        self.assertEqual(len(self.requests),1)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],1)

    async def test_independent_dsh_execution_and_unknown_consumer_do_not_lock_main(self):
        for identifier,state,completion in (('live-dsh','sending','pending'),('old-dsh','completed','unknown')):
            request={'operation':'analyze','authority':'foreground','generation':1 if state=='sending' else 0,
                     'config_revision':1,'continuation':{'dsh':{'delegationId':identifier}},
                     'completion':{'state':completion,'owner':identifier},'objective':'DO_NOT_REPLAY_DSH_RAW'}
            result={'execution':'completed','receipt':{'status':'not_applicable'}} if state=='completed' else None
            self.st.db.execute("INSERT INTO pipeline_events(scope,subject,event,at,source,stage,status,reason,request,result) VALUES('private:12345678','12345678',?,?,'tool','model_tools',?,'',?,?)",
                (identifier,time.time(),state,json.dumps(request),json.dumps(result)))
        self.st.db.commit()
        before=self.st.db.execute("SELECT event,status,request,result FROM pipeline_events WHERE source='tool' ORDER BY event").fetchall()
        activation=self.activation_request()
        self.assertFalse(self.brain.snapshot('qq')['foregroundBusy'])
        outcome=await self.brain.execute('qq',activation)
        self.assertEqual(outcome['status'],'completed',outcome)
        self.assertEqual(len(self.requests),1)
        self.assertNotIn('DO_NOT_REPLAY_DSH_RAW',json.dumps(self.requests))
        self.assertEqual(self.st.db.execute("SELECT event,status,request,result FROM pipeline_events WHERE source='tool' ORDER BY event").fetchall(),before)

    async def test_shared_main_preserves_private_source_and_following_human_input(self):
        from context_transport import EVENT_CONTEXT_CURRENT
        from readonly_journal import Prepared
        scope='private:12345678'
        main='bot_shared'
        original=[{'role':'system','content':'Synthetic stable persona'},
                  {'role':'user','content':SOURCE+model_json({'scope':scope,'sender_id':'12345678','event_id':'human-before-activation'})+'\nRemember our exact ongoing conversation'},
                  {'role':'assistant','content':'The same main conversation remains here.'}]
        import base64,io
        from PIL import Image
        image=io.BytesIO();Image.new('RGB',(3,2),'blue').save(image,format='PNG')
        historical_image='data:image/png;base64,'+base64.b64encode(image.getvalue()).decode()
        original[1]['content']=[{'type':'text','text':original[1]['content']},{'type':'image_url','image_url':{'url':historical_image,'detail':'low'}}]
        journal=ReadonlyJournal(self.st.db,main);journal.serial=1
        prior_packet={'role':'user','content':EVENT_CONTEXT_CURRENT+'\n'+model_json({'authority':{'identity':{'scope':scope}},'policy':{},'currentGuidance':'Prior private conversation','meaning':'Trusted prior platform data'})}
        prior_state={'memory_foundation':{'conversation_summaries':[]}}
        self.assertTrue(journal.commit(Prepared(1,None,copy.deepcopy(original),copy.deepcopy(original)+[prior_packet],prior_state,1,time.time(),'initial',authority=prior_packet,retirement=self.st.reflection.reconstruction_stamp(main))))
        old_wire=copy.deepcopy(journal.last.wire)
        result=await self.activate()
        self.assertEqual(result['status'],'completed',(result,self.st.model_journals[main].refusal_evidence()))
        self.assertEqual(self.requests[0]['messages'][:len(old_wire)],old_wire)
        self.assertEqual(source(self.requests[0]['messages'][-1])['kind'],'platform_service_not_user')
        self.assertEqual(self.st.db.execute('SELECT scope FROM memory_rounds').fetchall(),[(main,)])
        self.assertFalse(any(isinstance(k,tuple) for k in self.st.model_journals))
        # The SDK's private window never received the internal activation.
        # A real following input must still append to that exact main Journal.
        saved=copy.deepcopy(self.st.model_journals[main].last.wire)
        service_policy=json.loads(self.st.model_journals[main].last.authority['content'].split('\n',1)[1])['policy']
        self.st.model_journals.clear()
        from astrbot.core.platform.astrbot_message import MessageMember
        from astrbot.core.platform.astr_message_event import current_message_event
        event=self.brain.make_event('qq',{'id':'human-after-activation'},scope,'Continue our conversation','90000000')
        event.message_obj.sender=MessageMember(user_id='12345678',nickname='Synthetic person')
        event.message_obj.raw_message={'post_type':'message','message_type':'private','message_id':'human-after-activation','user_id':12345678,'self_id':90000000,'message':[{'type':'text','data':{'text':'Continue our conversation'}}]}
        event.set_extra('_hosted_internal_work',None);event.set_extra('_hosted_initiative',False)
        from context_foundation import read
        event.set_extra('_hosted_context',model_json({'identity':{'scope':scope,'sender_id':'12345678','self_id':'90000000','owner':False},'memory_foundation':read(self.st,self.settings['qq']['config']['behavior'],scope,'12345678'),'state':{}}))
        import shared_context
        shared_context.observe(self.st.db,event,self.settings['qq']['config'])
        work=self.st.pipeline.bind(event,self.settings['qq'])
        event.set_extra('_hosted_main_journal_scope',scope)  # A delivery key cannot replace the main Journal.
        token=current_message_event.set(event)
        try:
            with patch.object(self.provider,'_materialize_context_image_parts',side_effect=AssertionError('SDK must never resolve its competing historical image copy')):
                await self.provider.text_chat(system_prompt='Synthetic stable persona',contexts=copy.deepcopy(original[1:]),
                    prompt=SOURCE+model_json({'scope':scope,'sender_id':'12345678','event_id':work.event_id})+'\nContinue our conversation')
        finally:current_message_event.reset(token)
        self.assertEqual(self.requests[-1]['messages'][:len(saved)],saved)
        self.assertEqual(model_json(self.requests[-1]['messages']).count(historical_image),1)
        self.assertEqual(event.get_extra('_hosted_journal_scope'),'bot_shared')
        self.assertEqual(set(self.st.model_journals),{'bot_shared'})
        human_policy=json.loads(self.st.model_journals[main].last.authority['content'].split('\n',1)[1])['policy']
        self.assertEqual(human_policy,service_policy)
        self.assertIn('仅当本轮身份为自主服务任务时',human_policy)
        from decision_history import apply_changes
        latest={}
        for message in self.requests[-1]['messages']:
            content=message.get('content')
            if isinstance(content,str) and content.startswith(EVENT_CONTEXT_CURRENT+'\n'):
                packet=json.loads(content.split('\n',1)[1])
                latest=apply_changes(latest,packet['eventChanges']) if 'eventChanges' in packet else packet
        self.assertEqual(latest['authority']['identity']['sender_id'],'12345678')
        suffix=model_json(self.requests[-1]['messages'][len(saved):])
        self.assertNotIn(human_policy,suffix)
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],1)

    async def test_new_sdk_image_timeout_is_explicit_and_cancels_only_its_resolver(self):
        from model_images import preparation_budget,preparation_remaining
        canceled=asyncio.Event()
        async def stalled(*args,**kwargs):
            try:await asyncio.Event().wait()
            finally:canceled.set()
        with patch('astrbot.core.provider.sources.openai_source.resolve_media_ref_to_base64_data',stalled):
            with preparation_budget(.01):
                part=await self.provider._resolve_image_part('https://fixture.invalid/new-image.png')
        self.assertEqual(part['type'],'text');self.assertIn('超时',part['text'])
        self.assertTrue(canceled.is_set());self.assertIsNone(preparation_remaining())

    async def test_other_modes_count_only_real_dialogue(self):
        identifier='service-dialogue';scope='private:12345678'
        self.st.db.execute("INSERT INTO pipeline_events(event,scope,subject,source,status,at) VALUES(?,?,'service','autonomous','completed',?)",(identifier,scope,time.time()));self.st.db.commit()
        extras={'_hosted_initiative':True,'_hosted_autonomous_action':{'kind':'message'}}
        event=NS(get_platform_id=lambda:'qq',get_extra=lambda key,default=None:extras.get(key,default),get_message_str=lambda:'Service invitation, not a QQ author')
        work=NS(event_id=identifier,scope=scope,source='autonomous',subject='12345678',confirmed_messages=0,confirmed_reply_parts=[],confirmed_media_kinds=[],summary_materials=[])
        self.runtime['settle_work_round'](self.st,event,work,self.settings['qq'])
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],0)
        work.confirmed_messages=1;work.confirmed_reply_parts=['Actually confirmed reply']
        self.runtime['settle_work_round'](self.st,event,work,self.settings['qq'])
        self.runtime['settle_work_round'](self.st,event,work,self.settings['qq'])
        self.assertEqual(self.st.db.execute('SELECT count(*) FROM memory_rounds').fetchone()[0],1)
        from shared_context import event_key
        from activation_rounds import metadata
        key=event_key({'scope':scope,'event_id':identifier})
        self.assertEqual(metadata(self.st.db,'bot_shared',key)['round_kind'],'service_dialogue')

    async def test_goal_tool_real_http_uses_bound_identity_without_bili_enabled(self):
        from aiohttp import web
        from autonomous_goals import tools
        requests=[]
        async def handler(request):
            requests.append(await request.json())
            self.assertEqual(request.headers['Authorization'],'Bearer synthetic-bridge')
            return web.json_response({'status':'updated','goal':{'id':'goal','revision':2}})
        app=web.Application();app.router.add_post('/internal/v1/bots/bot/autonomous-goals/update',handler)
        runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        try:
            settings=self.settings['qq'];directory=Path(settings['root'])/'ai';directory.mkdir(exist_ok=True)
            (directory/'bilibili-bridge.json').write_text(model_json({'version':1,'botId':'bot','generation':1,'revision':1,'settingsRevision':1,'url':'http://127.0.0.1:'+str(site._server.sockets[0].getsockname()[1]),'token':'synthetic-bridge','operations':[]}),encoding='utf-8')
            work=NS(scope='private:12345678',event_id='real-source')
            event=NS(get_extra=lambda key,default=None:work if key=='_hosted_pipeline' else default,get_sender_id=lambda:'12345678')
            tool=next(t for t in tools(settings,event,self.st.db,lambda:True) if t.name=='update_autonomous_goal')
            result=json.loads(await tool.call(NS(context=NS(event=event)),goalId='goal',expectedRevision=1,changes={'progress':'New actual understanding'}))
            self.assertEqual(result['goal']['revision'],2)
            self.assertEqual(requests[0]['trusted'],{'scope':'private:12345678','senderId':'12345678'})
            with self.assertRaises(asyncio.CancelledError):await tool.call(NS(context=NS(event=object())),goalId='goal',expectedRevision=1,changes={'status':'completed'})
            self.assertEqual(len(requests),1)
        finally:await runner.cleanup()

    async def test_autonomous_main_activation_policy_matches_foreground_zero_thrash(self):
        from astrbot.core.platform.astrbot_message import MessageMember
        from astrbot.core.platform.astr_message_event import current_message_event
        from context_protocol import SOURCE
        from context_transport import EVENT_CONTEXT_CURRENT
        import hashlib,shared_context
        s=self.settings['qq'];voice_dir=Path(s['root'])/'reply-voice';voice_dir.mkdir(parents=True,exist_ok=True)
        vbytes=b'ID3-fixture-voice';(voice_dir/'short.mp3').write_bytes(vbytes)
        (Path(s['root'])/'reply-voice.json').write_text(json.dumps({'version':1,'botId':s['botId'],'tenantId':s['tenantId'],'promptSha256':hashlib.sha256((s['config'].get('systemPrompt') or '').encode()).hexdigest(),'default':'short','prefix':'！？','suffix':'？！','bodyLengths':[2,3],'assets':{'short':{'file':'short.mp3','sha256':hashlib.sha256(vbytes).hexdigest()}}}),encoding='utf-8')
        self.brain.install('qq',{'tenantId':'tenant','botId':'bot','generation':1,'revision':1,'epoch':1,'until':time.time()*1000+14000,'cycleId':'c-pol','actionId':'a-pol','config':{'mode':'active','rollout':'live','activityEnabled':True,'maxSleepSeconds':86400}})
        # Turn 1: ordinary foreground message in active mode with foreground_tools registered
        scope='private:12345678'
        fg=self.brain.make_event('qq',{'id':'fg-pol-1'},scope,'你好','90000000')
        fg.message_obj.sender=MessageMember(user_id='12345678',nickname='User')
        fg.message_obj.raw_message={'post_type':'message','message_type':'private','message_id':'fg-pol-1','user_id':12345678,'self_id':90000000,'message':[{'type':'text','data':{'text':'你好'}}]}
        fg.set_extra('_hosted_internal_work',None);fg.set_extra('_hosted_initiative',False)
        shared_context.observe(self.st.db,fg,self.settings['qq']['config'])
        self.brain.foreground_tools('qq',fg,lambda:True)
        work=self.st.pipeline.bind(fg,self.settings['qq'])
        tok=current_message_event.set(fg)
        try:await self.provider.text_chat(prompt=SOURCE+model_json({'scope':scope,'sender_id':'12345678','event_id':work.event_id})+'\n你好',system_prompt='Test Persona',contexts=[])
        finally:current_message_event.reset(tok)
        fg_policy=next(json.loads(m['content'].split('\n',1)[1])['policy'] for m in self.requests[-1]['messages'] if isinstance(m.get('content'),str) and m['content'].startswith(EVENT_CONTEXT_CURRENT+'\n'))
        self.assertIn('[后台任务登记]',fg_policy)
        self.assertIn('[VOICE:',fg_policy)
        # Turn 2: autonomous main activation on the same Main Journal
        res=await self.activate()
        self.assertEqual(res['status'],'completed',res)
        auto_packets=[json.loads(m['content'].split('\n',1)[1]) for m in self.requests[-1]['messages'] if isinstance(m.get('content'),str) and m['content'].startswith(EVENT_CONTEXT_CURRENT+'\n')]
        # Policy stayed byte-identical, so incremental_policy must NOT re-emit a second policy block!
        self.assertEqual(len([p for p in auto_packets if 'policy' in p]),1,'autonomous main activation must reuse foreground policy with zero ~5KB delta thrash')
        self.assertEqual(auto_packets[0]['policy'],fg_policy)


def load_tests(loader, standard_tests, pattern):
    # Discovery must retain the same one-install-per-Worker boundary as direct
    # execution. Each case still runs all original assertions in its subprocess.
    import subprocess
    def isolated(name):
        def run():
            result=subprocess.run([sys.executable,'-X','utf8','-B',__file__,'Activity.'+name],capture_output=True,text=True,encoding='utf-8',errors='replace')
            if result.returncode:raise AssertionError(result.stdout+result.stderr)
        return unittest.FunctionTestCase(run,description=name)
    return unittest.TestSuite(isolated(name) for name in loader.getTestCaseNames(Activity)) if pattern is not None else standard_tests


if __name__=='__main__':
    if len(sys.argv)==1:
        # install_runtime patches SDK classes once per Worker process. Separate
        # real Workers, rather than stacking two incompatible runtime owners.
        import subprocess
        codes=[subprocess.run([sys.executable,'-X','utf8','-B',__file__,'Activity.'+name]).returncode
               for name in unittest.defaultTestLoader.getTestCaseNames(Activity)]
        sys.exit(max(codes,default=0))
    unittest.main()
