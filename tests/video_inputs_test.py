"""Video preprocessing order, original-input custody and bounded failure."""
import asyncio,copy,json,sqlite3,sys,time,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'adapters/astrbot'))
import video_inputs as video
from native_ingress import bind


class VideoInputs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE pipeline_work_inputs(scope,event,subject,created,payload,identity,video,seen DEFAULT 0,status DEFAULT 'queued',addressed_self DEFAULT 0);
          CREATE TABLE fishbot_shared_inputs(scope,event);
          CREATE TABLE fishbot_readonly_journals(scope,version,payload,sha,state);''')
        self.st=NS(db=self.db,slot_changed=asyncio.Event(),input_preparations={},shared_context=True,closing=False,storage_closed=False)
        self.settings={'botId':'bot','tenantId':'tenant','generation':1,'revision':2}

    def raw(self,id,kind='video'):
        raw={'post_type':'message','message_type':'private','self_id':900000,'user_id':123456,'message_id':id,
             'message':[{'type':'text','data':{'text':'看看这个'}},{'type':kind,'data':{'url':'https://multimedia.nt.qq.com.cn/video?key=private','text':'后来一条'}}]}
        self.db.execute('INSERT INTO pipeline_work_inputs(scope,event,subject,created,payload,identity) VALUES(?,?,?,?,?,?)',
            ('private:123456',id,'123456',time.time(),json.dumps(raw),json.dumps(self.settings)))
        video.retain(self.db,'private:123456',id,raw);self.db.commit()
        return raw

    def event(self,raw):
        return NS(message_obj=NS(message_id=raw['message_id'],raw_message=raw))

    async def test_group_analysis_requires_explicit_web_setting_and_keeps_original_verdict(self):
        def group(id):
            raw=self.raw(id);raw.update(message_type='group',group_id=654321)
            self.db.execute('UPDATE pipeline_work_inputs SET scope=?,payload=? WHERE event=?',
                ('group:654321',json.dumps(raw),id));self.db.commit();return raw
        async def forbidden(*args):raise AssertionError('disabled group called DSH')
        raw=group('1')
        result=await video.prepare(self.st,raw,self.settings,analyzer=forbidden)
        self.assertEqual(result['message'][1]['data']['text'],'[QQ视频：群聊自动分析未开启]')
        settings={**self.settings,'config':{'behavior':{'groupVideoAnalysisEnabled':True}}}
        self.assertEqual(await video.prepare(self.st,raw,settings,analyzer=forbidden),result)
        raw=group('2');calls=[]
        self.db.execute('UPDATE pipeline_work_inputs SET video=NULL WHERE event=?',('2',))
        async def analyze(*args):calls.append(1);return ['群里发来的视频。']
        result=await video.prepare(self.st,raw,settings,analyzer=analyze)
        self.assertIn('[QQ视频分析]',result['message'][1]['data']['text']);self.assertEqual(calls,[1])
        self.db.execute('UPDATE pipeline_work_inputs SET video=? WHERE event=?',
            (json.dumps({'owner':'owner','revision':2,'deadline':time.time()+30,'finished':False}),'2'))
        with self.assertRaisesRegex(ValueError,'group_video_analysis_disabled'):
            video.validate(self.st,self.settings,{'scope':'group:654321','event':'2','owner':'owner'})

    async def test_native_fifo_retains_later_messages_and_preserves_original_identity(self):
        raw=self.raw('1');later=self.raw('2','text');started=asyncio.Event();release=asyncio.Event();converted=[];calls=[]
        async def analyze(settings,data,deadline,current):
            calls.append(data);started.set();await release.wait();return ['一只猫跳上桌子。']
        async def original(raw):
            converted.append(raw['message_id']);return NS(raw_message=raw,message=raw['message'])
        platform=NS(convert_message=original)
        bind(platform,lambda raw:lambda:None,prepare=lambda raw:video.prepare(self.st,raw,self.settings,analyzer=analyze))
        pending=asyncio.create_task(platform.convert_message(raw));await started.wait()
        second=asyncio.create_task(platform.convert_message(later));await asyncio.sleep(0)
        self.assertEqual(converted,[]);self.assertFalse(second.done())
        self.assertEqual(self.db.execute('SELECT count(*) FROM pipeline_work_inputs').fetchone()[0],2)
        # Another Bot has its own converter and can continue immediately.
        other=NS(convert_message=original);bind(other,lambda raw:lambda:None)
        await other.convert_message({**later,'message_id':'other'})
        release.set();first,following=await asyncio.gather(pending,second)
        self.assertEqual(converted,['other','1','2']);self.assertIs(first.raw_message,raw)
        self.assertEqual(first.message[0],raw['message'][0]);self.assertEqual(first.message[1]['data']['text'],'[QQ视频分析] 一只猫跳上桌子。')
        self.assertNotIn('video',str(first.message));self.assertEqual(following.message,later['message'])
        async def forbidden(*a):raise AssertionError('duplicate model call')
        again=await video.prepare(self.st,raw,self.settings,analyzer=forbidden)
        self.assertEqual(again['message'],first.message);self.assertEqual(len(calls),1)
        self.assertEqual(json.loads(self.db.execute('SELECT payload FROM pipeline_work_inputs WHERE event=\'1\'').fetchone()[0]),raw)

    async def test_chat_off_makes_no_model_call_and_diagnostics_follow_new_completion_only(self):
        issues=[];self.st.reflection=NS(checkpoint_issue=lambda *args,**kw:issues.append((args,kw)))
        async def forbidden(*args):raise AssertionError('chat disabled called DSH')
        settings={**self.settings,'config':{'behavior':{'enabled':False,'groupVideoAnalysisEnabled':True}}}
        raw=self.raw('1');result=await video.prepare(self.st,raw,settings,analyzer=forbidden)
        self.assertEqual(result['message'][1]['data']['text'],'[QQ视频：聊天已关闭，未分析]');self.assertEqual(issues,[])
        old=self.raw('2')
        async def failed(*args):raise OSError('fixture')
        await video.prepare(self.st,old,self.settings,analyzer=failed)
        self.assertEqual(len(issues),1);self.assertFalse(issues[-1][1]['resolved'])
        async def success(*args):return ['画面正常。']
        await video.prepare(self.st,self.raw('3'),self.settings,analyzer=success)
        self.assertEqual(len(issues),2);self.assertTrue(issues[-1][1]['resolved'])
        await video.prepare(self.st,old,self.settings,analyzer=forbidden)
        self.assertEqual(len(issues),2,'cached old failure must not reopen a recovered operational issue')

    async def test_native_mixed_voice_video_fifo_and_canceled_waiter_release(self):
        raw=self.raw('1','record');second=self.raw('2');third=self.raw('3','text');fourth=self.raw('4','text')
        voice_started=asyncio.Event();voice_release=asyncio.Event();video_started=asyncio.Event();video_release=asyncio.Event();converted=[]
        async def prepare(value):
            if value['message_id']=='1':voice_started.set();await voice_release.wait()
            if value['message_id']=='2':video_started.set();await video_release.wait()
            return value
        async def original(value):converted.append(value['message_id']);return NS(raw_message=value)
        platform=NS(convert_message=original);bind(platform,lambda raw:lambda:None,prepare=prepare)
        tasks=[asyncio.create_task(platform.convert_message(raw))];await voice_started.wait()
        tasks.extend(asyncio.create_task(platform.convert_message(value)) for value in (second,third))
        await asyncio.sleep(0);self.assertFalse(video_started.is_set());self.assertEqual(converted,[])
        tasks[2].cancel()
        with self.assertRaises(asyncio.CancelledError):await tasks[2]
        tasks.append(asyncio.create_task(platform.convert_message(fourth)))
        voice_release.set();await video_started.wait();self.assertEqual(converted,['1'])
        video_release.set();await asyncio.gather(tasks[0],tasks[1],tasks[3]);self.assertEqual(converted,['1','2','4'])

    async def test_timeout_late_result_and_recovery_never_repeat_analysis(self):
        raw=self.raw('1');late=asyncio.Event();finished=asyncio.Event()
        async def stubborn(*args):
            try:await asyncio.Future()
            except asyncio.CancelledError:await late.wait();finished.set();return ['迟到的内容']
        with patch.object(video,'HARD_TIMEOUT',.01):
            result=await asyncio.wait_for(video.prepare(self.st,raw,self.settings,analyzer=stubborn),1)
        self.assertEqual(result['message'][1]['data']['text'],'[QQ视频：内容未能分析]')
        verdict=video.load(self.db,'private:123456','1');self.assertEqual(verdict['reason'],'analysis_timeout')
        late.set();await asyncio.wait_for(finished.wait(),1)
        self.assertEqual(video.load(self.db,'private:123456','1'),verdict)
        self.db.execute('UPDATE pipeline_work_inputs SET video=?',(json.dumps({'owner':'old','deadline':time.time()-5,'finished':False}),))
        async def forbidden(*a):raise AssertionError('replayed interrupted analysis')
        self.assertEqual((await video.prepare(self.st,raw,self.settings,analyzer=forbidden))['message'][1]['data']['text'],'[QQ视频：内容未能分析]')

    async def test_original_owner_revision_retirement_and_source_validation(self):
        raw=self.raw('1');value={'owner':'owner','revision':2,'deadline':time.time()+30,'finished':False}
        self.db.execute('UPDATE pipeline_work_inputs SET video=?',(json.dumps(value),))
        data={'scope':'private:123456','event':'1','owner':'owner','resolve':True}
        async def forbidden(*a,**kw):raise AssertionError('URL already supplied by protocol')
        result=await video.source(self.st,self.settings,data,forbidden,lambda:True)
        self.assertEqual(result,{'sources':[raw['message'][1]['data']['url']]})
        for changed in ({'scope':'private:654321'},{'owner':'other'}):
            with self.assertRaises(ValueError):video.validate(self.st,self.settings,{**data,**changed})
        for changed in ({'botId':'other'},{'tenantId':'other'},{'generation':3},{'revision':3}):
            with self.assertRaises(ValueError):video.validate(self.st,{**self.settings,**changed},data)
        self.db.execute('UPDATE pipeline_work_inputs SET payload=NULL,video=NULL')
        self.assertFalse(video.finish(self.st,'private:123456','1','owner',descriptions=['late']))
        with self.assertRaisesRegex(ValueError,'video_original_input_missing'):
            await video.prepare(self.st,raw,self.settings,analyzer=forbidden)

    async def test_stale_configuration_cannot_publish_success(self):
        raw=self.raw('1');live=True
        async def analyze(*args):
            nonlocal live
            live=False;return ['旧配置结果']
        with self.assertRaises(asyncio.CancelledError):
            await video.prepare(self.st,raw,self.settings,lambda:live,analyze)
        self.assertNotIn('descriptions',video.load(self.db,'private:123456','1'))

    async def test_retired_original_cannot_be_reclaimed_between_read_and_dispatch(self):
        raw=self.raw('1');original=video.load
        def retiring(db,scope,identifier):
            value=original(db,scope,identifier)
            db.execute('UPDATE pipeline_work_inputs SET payload=NULL,video=NULL WHERE scope=? AND event=?',(scope,identifier))
            return value
        async def forbidden(*args):raise AssertionError('retired input dispatched a model call')
        with patch.object(video,'load',side_effect=retiring):
            with self.assertRaises(asyncio.CancelledError):
                await video.prepare(self.st,raw,self.settings,analyzer=forbidden)
        self.assertIsNone(original(self.db,'private:123456','1'),'preparation cannot revive retired state')

    async def test_local_bridge_redirect_does_not_forward_input_or_credentials(self):
        from aiohttp import web
        forwarded=[]
        async def redirect(request):return web.Response(status=307,headers={'Location':'/foreign'})
        async def foreign(request):forwarded.append(await request.text());return web.json_response({'descriptions':['unexpected']})
        app=web.Application();app.router.add_post('/incoming-video',redirect);app.router.add_post('/foreign',foreign)
        runner=web.AppRunner(app);await runner.setup();self.addAsyncCleanup(runner.cleanup)
        site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        port=site._server.sockets[0].getsockname()[1]
        with patch('dsh_bridge.manifest',return_value={'url':f'http://127.0.0.1:{port}/delegate','token':'x'*64}):
            with self.assertRaisesRegex(ValueError,'dsh_video_rejected'):
                await video.analyze(self.settings,{'scope':'private:123456','event':'1','owner':'nonce'},time.time()+2,lambda:True)
        self.assertEqual(forwarded,[])

    async def test_restart_gate_waits_for_earlier_video_staging_not_future_video(self):
        early=self.raw('0','text');raw=self.raw('1');later=self.raw('2','text')
        await video.ready(self.st,self.event(early),lambda:True)
        waiting=asyncio.create_task(video.ready(self.st,self.event(later),lambda:True));await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        async def analyze(*args):return ['视频内容']
        await video.prepare(self.st,raw,self.settings,analyzer=analyze)
        self.assertFalse(waiting.done(),'conversion alone is not SDK staging')
        self.db.execute('INSERT INTO fishbot_shared_inputs VALUES(?,?)',('private:123456','1'));self.st.slot_changed.set()
        await asyncio.wait_for(waiting,1)
        self.assertFalse(getattr(waiting,'_hosted_video_waiting'))

    async def test_staging_deadline_is_terminal_and_does_not_delete_original_input(self):
        self.raw('1');later=self.raw('2','text')
        with patch.object(video,'HARD_TIMEOUT',-15):
            with self.assertRaisesRegex(TimeoutError,'qq_video_staging_timeout'):
                await video.ready(self.st,self.event(later),lambda:True)
        value=video.load(self.db,'private:123456','1')
        self.assertEqual(value['staging_error'],'timeout');self.assertTrue(value['finished'])
        self.assertIsNotNone(self.db.execute('SELECT payload FROM pipeline_work_inputs WHERE event=?',('1',)).fetchone()[0])
        await asyncio.wait_for(video.ready(self.st,self.event(later),lambda:True),1)

    async def test_finished_disabled_group_video_does_not_reenter_staging_wait(self):
        raw=self.raw('1');raw.update(message_type='group',group_id=654321)
        self.db.execute('UPDATE pipeline_work_inputs SET scope=?,payload=? WHERE event=?',('group:654321',json.dumps(raw),'1'))
        async def forbidden(*args):raise AssertionError('disabled group called DSH')
        await video.prepare(self.st,raw,self.settings,analyzer=forbidden)
        self.db.execute("UPDATE pipeline_work_inputs SET status='deferred' WHERE event='1'")
        later=self.raw('2','text');before=self.db.execute('SELECT * FROM pipeline_work_inputs').fetchall()
        with patch.object(video,'HARD_TIMEOUT',-15):
            await video.ready(self.st,self.event(later),lambda:True)
        self.assertEqual(self.db.execute('SELECT * FROM pipeline_work_inputs').fetchall(),before)
        state=self.db.execute("SELECT video FROM pipeline_work_inputs WHERE event='1'").fetchone()[0]
        for addressed in (1,None):
            self.db.execute("UPDATE pipeline_work_inputs SET addressed_self=?,video=? WHERE event='1'",(addressed,state))
            with self.subTest(addressed=addressed),patch.object(video,'HARD_TIMEOUT',-15),self.assertRaisesRegex(TimeoutError,'qq_video_staging_timeout'):
                await video.ready(self.st,self.event(later),lambda:True)


if __name__=='__main__':unittest.main()
