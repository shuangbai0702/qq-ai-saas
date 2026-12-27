import asyncio,json,pathlib,sqlite3,sys,tempfile,time,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
from aiohttp import web

ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'adapters/astrbot'))
sys.path.insert(0,str(ROOT/'references/astrbot'))

import agreement_state,autonomous_goals,bot_pipeline,companion_insights,core_note,dsh_tools,dsh_work,group_actions,hosted_memory,initiative,memory_scope,pipeline_tools


def _event(sender='12345',self_id='99999',msg_id='ev-1',group='',work=None,internal=None,lease=None,main_activation=False):
    extras={}
    if work is not None:extras['_hosted_pipeline']=work
    if internal is not None:extras['_hosted_internal_work']=internal
    if lease is not None:extras['_hosted_lease']=lease
    if main_activation:extras['_hosted_main_activation']=True
    sent=[]
    async def send_private_msg(**kw):
        sent.append(kw);return {'message_id':100+len(sent)}
    async def get_login_info():return {'user_id':int(self_id)}
    async def get_friend_list():return [{'user_id':12345},{'user_id':67890}]
    bot=SimpleNamespace(send_private_msg=send_private_msg,get_login_info=get_login_info,get_friend_list=get_friend_list)
    ev=SimpleNamespace(
        message_obj=SimpleNamespace(message_id=msg_id),
        bot=bot,
        unified_msg_origin='aiocqhttp:FriendMessage:'+sender,
        get_sender_id=lambda:sender,
        get_self_id=lambda:self_id,
        get_group_id=lambda:group,
        get_extra=lambda k,default=None:extras.get(k,default),
        set_extra=lambda k,v:extras.__setitem__(k,v),
        _sent=sent,
    )
    return ev


class DshClearErrorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db=sqlite3.connect(':memory:')
        self.pipeline=bot_pipeline.BotPipeline(self.db)
        self.settings={'botId':'bot-1','tenantId':'t-1','generation':1,'revision':1,'expectedUin':'99999','root':self.tmp.name,'config':{'behavior':{'ownerUin':'12345'}}}
        self.event=_event(msg_id='work-new')
        self.work=self.pipeline.bind(self.event,self.settings)
        self.context=SimpleNamespace(context=SimpleNamespace(event=self.event))
        self.bridge={'version':2,'mode':'production','url':'http://127.0.0.1:1/delegate','token':'a'*64,'botId':'bot-1','tenantId':'t-1','generation':1,'revision':1,'capabilities':['web_search'],'introductions':[]}
        self._write_bridge()

    def _write_bridge(self):
        path=pathlib.Path(self.tmp.name)/'ai'/'dsh-bridge.json'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(self.bridge),encoding='utf-8')

    def tearDown(self):
        self.db.close()

    async def test_cross_work_continue_task_rejected_synchronously_with_clear_guidance(self):
        tool=dsh_tools.tools(self.settings,self.event,lambda:True,self.db,self.bridge)[0]
        self.assertIn('跨新消息必须省略',tool.parameters['properties']['continue_task']['description'])
        self.assertIn('不代表 DSH 或联网功能故障',tool.description)
        token=group_actions.tool_action_id.set('call-new')
        try:
            notice=await tool.call(self.context,goal='查一下照片出处',continue_task='call-from-previous-message')
        finally:
            group_actions.tool_action_id.reset(token)
        self.assertIn('委托执行未完成',notice)
        self.assertIn('continue_task',notice)
        self.assertIn('联网能力本身正常',notice)
        self.assertEqual(dsh_work.pending(self.db),[])

    async def test_host_error_codes_propagate_to_actionable_failure_text(self):
        mode={'kind':'ndjson_missing'}
        async def handle(_req):
            if mode['kind']=='http_running':
                return web.json_response({'error':'dsh_already_running'},status=409)
            if mode['kind']=='http_unknown':
                return web.json_response({'error':'internal_secret_leak'},status=409)
            resp=web.StreamResponse(status=200,headers={'Content-Type':'application/x-ndjson'})
            await resp.prepare(_req)
            await resp.write(b'{"type":"error","error":"dsh_continue_session_missing"}\n')
            await resp.write_eof()
            return resp
        app=web.Application();app.router.add_post('/delegate',handle)
        runner=web.AppRunner(app);await runner.setup()
        site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        port=site._server.sockets[0].getsockname()[1]
        self.bridge['url']=f'http://127.0.0.1:{port}/delegate'
        self._write_bridge()
        try:
            tool=dsh_tools.tools(self.settings,self.event,lambda:True,self.db,self.bridge)[0]
            token=group_actions.tool_action_id.set('call-run')
            try:
                with self.assertRaises(ValueError) as e1:
                    await tool.run(self.context,goal='继续查',continue_task='old-id')
                self.assertEqual(dsh_work.error_code(e1.exception),'dsh_continue_session_missing')
                msg1=dsh_work.failure(dsh_work.error_code(e1.exception))['text']
                self.assertIn('省略 continue_task',msg1)
                self.assertIn('DSH 和联网能力本身正常',msg1)

                mode['kind']='http_running'
                with self.assertRaises(ValueError) as e2:
                    await tool.run(self.context,goal='继续查')
                self.assertEqual(dsh_work.error_code(e2.exception),'dsh_already_running')
                self.assertIn('仍在后台执行中',dsh_work.failure('dsh_already_running')['text'])

                mode['kind']='http_unknown'
                with self.assertRaises(ValueError) as e3:
                    await tool.run(self.context,goal='继续查')
                self.assertEqual(dsh_work.error_code(e3.exception),'dsh_delegation_failed')
            finally:
                group_actions.tool_action_id.reset(token)
        finally:
            await runner.cleanup()


class CompressionPromptAndMergeTests(unittest.TestCase):
    def test_prompts_require_consolidation_and_logical_replacement(self):
        self.assertIn('严禁把同一人物的同一主题',companion_insights.SEMANTIC_MEMORY_SYSTEM)
        self.assertIn('逻辑替换原则',companion_insights.SEMANTIC_MEMORY_SYSTEM)
        self.assertIn('replace',companion_insights.SEMANTIC_MEMORY_SYSTEM)
        self.assertIn('逻辑上已经替代旧约定',agreement_state.REVIEW_SYSTEM)
        self.assertIn('逻辑上可以替代旧状态',core_note.CORE_NOTE_UPDATE)

    def test_apply_summary_facts_merges_and_deletes_overlapping_keys_in_one_batch(self):
        db=sqlite3.connect(':memory:')
        try:
            db.executescript('''
                CREATE TABLE facts(scope TEXT,subject TEXT,name TEXT,value TEXT,event TEXT,updated REAL,version INTEGER,active INTEGER);
                CREATE TABLE fact_metadata(scope TEXT,subject TEXT,name TEXT,kind TEXT,origin TEXT,importance REAL,last_recalled REAL DEFAULT 0,recalls INTEGER DEFAULT 0,PRIMARY KEY(scope,subject,name));
                CREATE TABLE memory_blocks(scope TEXT,subject TEXT,name TEXT,block_all INTEGER DEFAULT 0,rejected_values TEXT DEFAULT '[]',updated REAL DEFAULT 0);
            ''')
            now=time.time()
            for name,val in [('说话风格要求','要温柔别敷衍'),('哄人方式的要求','别只道歉要抱抱哄着'),('旧怨：答应又犯','上次又没做到')]:
                db.execute('INSERT INTO facts VALUES(?,?,?,?,?,?,1,1)',('private:12345','12345',name,val,'ev-0',now-100))
                db.execute('INSERT INTO fact_metadata(scope,subject,name,kind,origin,importance) VALUES(?,?,?,?,?,?)',('private:12345','12345',name,'stable','semantic',0.8))
            db.commit()
            state={'facts':hosted_memory.semantic_fact_state(db,'private:12345','12345')}
            versions={r['name']:memory_scope.memory_version([r]) for r in state['facts']}
            ops=[
                {'op':'replace','scope':'private:12345','subject':'12345','name':'说话风格要求','expected_version':versions['说话风格要求'],'value':'相处时语气要温柔真诚，哄人时用贴近陪伴代替空泛道歉。','kind':'stable','importance':0.9},
                {'op':'delete','scope':'private:12345','subject':'12345','name':'哄人方式的要求','expected_version':versions['哄人方式的要求']},
                {'op':'delete','scope':'private:12345','subject':'12345','name':'旧怨：答应又犯','expected_version':versions['旧怨：答应又犯']},
            ]
            saved=hosted_memory.apply_summary_facts(db,'private:12345',{'memory':True,'memoryAutoCapture':True},{'fact_operations':ops},state,{'12345'},'ev-9',now)
            self.assertEqual(saved,3)
            remaining=hosted_memory.semantic_fact_state(db,'private:12345','12345')
            self.assertEqual([r['name'] for r in remaining],['说话风格要求'])
            self.assertIn('贴近陪伴',remaining[0]['value'])
        finally:
            db.close()


class OwnerRequestBlockedReportingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.pipeline=bot_pipeline.BotPipeline(self.db)
        initiative.initialize(self.db)
        self.cfg={'behavior':{'ownerUin':'12345','enabled':True,'quietStart':0,'quietEnd':0,'dailyProactiveLimit':5,'splitMessages':False}}
        self.lease={'botId':'bot-1','tenantId':'t-1','generation':1,'revision':1,'config':self.cfg}
        self.identity={'id':'act-1','botId':'bot-1','tenantId':'t-1','generation':1,'revision':1,'epoch':1,'principal':'autonomous-service'}
        self.work=bot_pipeline.Work('bot-1','self','service:bot-1','99999','act-1','autonomous',time.time(),self.lease)
        self.work.ledger_owner=True
        self.event=_event(sender='0',self_id='99999',msg_id='act-1',work=self.work,internal=self.identity,lease=self.lease,main_activation=True)
        now_ms=int(time.time()*1000)
        self.request={'tenantId':'t-1','botId':'bot-1','generation':1,'revision':1,'epoch':1,'id':'goal-owner-1','eventId':'orig-ev','scope':'private:12345','senderId':'12345','at':now_ms-5000,'delaySeconds':300,'kind':'research','objective':'去刷B站视频，刷不到跟我说'}
        self.db.execute("INSERT INTO pipeline_handoffs VALUES('goal-owner-1',1,?,'accepted',?,?)",(json.dumps(self.request),json.dumps({'status':'accepted','goalId':'goal-owner-1'}),time.time()))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    async def _send(self,private_user='12345',request_id='goal-owner-1',text='B站现在刷不到相关视频，先跟你报一声。',source_override=None,action='tool-1'):
        src=source_override if source_override is not None else {'handoffId':request_id,'eventId':'orig-ev','scope':'private:'+private_user,'senderId':private_user,'kind':'research','owner':True}
        token=group_actions.tool_action_id.set(action)
        try:
            with patch('autonomous_goals.scheduled_source',new=AsyncMock(return_value=src)):
                raw=await group_actions.send(self.event,self.cfg,self.db,'',text,'',lambda:True,lambda *_a,**_k:None,private_user=private_user,request_id=request_id,pipeline=self.pipeline)
                return json.loads(raw)
        finally:
            group_actions.tool_action_id.reset(token)

    async def test_owner_request_research_report_sends_once_and_respects_fences(self):
        res=await self._send()
        self.assertEqual(res['receipt']['status'],'confirmed')
        self.assertEqual(len(self.event._sent),1)
        # Reserved tool reply verifies at native dispatch layer too.
        key=group_actions.attempt_key(self.event)+':action:'+__import__('hashlib').sha256(b'tool-1').hexdigest()
        self.assertTrue(self.pipeline.reserved_tool_reply(self.identity,key,'private:12345',self.lease))
        # Second attempt for the same owner_request goal is rejected (one-shot CAS).
        res2=await self._send(action='tool-2')
        self.assertEqual(res2['receipt']['status'],'rejected')
        self.assertEqual(len(self.event._sent),1)

    async def test_quiet_hours_and_budget_block_owner_research_report(self):
        self.cfg['behavior']['quietStart']=0;self.cfg['behavior']['quietEnd']=24
        res=await self._send()
        self.assertEqual(res['receipt']['status'],'rejected')
        self.assertIn('安静时段',res['message'])
        self.cfg['behavior']['quietStart']=0;self.cfg['behavior']['quietEnd']=0
        self.cfg['behavior']['dailyProactiveLimit']=0
        res_budget=await self._send(action='tool-b')
        self.assertEqual(res_budget['receipt']['status'],'rejected')
        self.assertIn('额度',res_budget['message'])
        self.assertEqual(self.event._sent,[])

    async def test_non_owner_and_missing_request_id_are_rejected(self):
        # Non-owner contact_request research goal is NEVER allowed to send privately.
        other_req={**self.request,'id':'goal-stranger','scope':'private:67890','senderId':'67890'}
        self.db.execute("INSERT INTO pipeline_handoffs VALUES('goal-stranger',1,?,'accepted',?,?)",(json.dumps(other_req),json.dumps({'status':'accepted','goalId':'goal-stranger'}),time.time()))
        self.db.commit()
        res_non_owner=await self._send(private_user='67890',request_id='goal-stranger',source_override={'handoffId':'goal-stranger','eventId':'orig-ev','scope':'private:67890','senderId':'67890','kind':'research','owner':False})
        self.assertEqual(res_non_owner['receipt']['status'],'rejected')
        # Missing request_id gives actionable error mentioning request_id/goalId.
        res_missing=await self._send(request_id='',action='tool-no-id')
        self.assertEqual(res_missing['receipt']['status'],'rejected')
        self.assertIn('request_id',res_missing['message'])
        self.assertEqual(self.event._sent,[])

    async def test_scheduled_source_strips_owner_flag_when_goal_origin_is_not_owner_request(self):
        bridge=AsyncMock(return_value=(200,{'goals':[{'id':'goal-owner-1','status':'active','origin':'contact_request','source':{'handoffId':'goal-owner-1','scope':'private:12345','senderId':'12345','owner':True,'kind':'research'}}]}))
        with patch.object(autonomous_goals,'manifest',return_value={'url':'http://127.0.0.1:1','token':'t'}),patch('bridge_http.post',bridge):
            src=await autonomous_goals.scheduled_source(self.lease,self.event,'goal-owner-1',lambda:True)
            self.assertIsNotNone(src)
            self.assertFalse(src['owner'])


if __name__=='__main__':
    unittest.main()
