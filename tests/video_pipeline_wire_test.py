"""Original QQ -> DSH/FFmpeg -> native AstrBot -> actual Provider HTTP wire."""
import asyncio,copy,json,os,sys,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent))
from activity_main_journal_test import Activity,ProviderOpenAIOfficial


class VideoWire(Activity):
    async def test_dsh_video_text_fifo_final_wire_and_original_verdict_reuse(self):
        from aiohttp import web
        import httpx,shared_context
        from aiocqhttp import Event
        from native_ingress import bind
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
        from astrbot.core.platform.astr_message_event import current_message_event
        from context_protocol import SOURCE,model_json,source
        lease=self.settings['qq'];st=self.st;started=asyncio.Event();release=asyncio.Event();video_requests=[];main_requests=[]
        async def protocol(*a,**kw):raise AssertionError('Source is already bound to original QQ video')
        platform=AiocqhttpAdapter.__new__(AiocqhttpAdapter);platform.bot=NS(call_action=protocol)
        platform.meta=lambda:self.core.platform_manager.get_insts()[0].meta()
        actual_meta=platform.meta();platform.meta=lambda:actual_meta
        self.core.platform_manager.get_insts=lambda:[platform]
        bind(platform,lambda raw:self.runtime['acquire_raw_ingress']('qq',raw),prepare=lambda raw:self.runtime['prepare_raw_ingress']('qq',raw))
        async def ipc(request):
            self.assertEqual(request.headers['Authorization'],'Bearer fixture-ipc')
            self.assertEqual(request.headers['X-Member-Generation'],'1');self.assertEqual(request.headers['X-Member-Revision'],'1')
            try:return web.json_response(await self.runtime['autonomous']('qq','video_input',await request.json()))
            except ValueError:return web.json_response({},status=409)
        async def model(request):
            body=await request.json()
            if request.path.startswith('/main/'):
                self.assertNotIn('reasoning_effort',body)
                main_requests.append(body)
                self.assertTrue(body['stream'])
                frame={'id':'main-fixture','object':'chat.completion.chunk','created':1,'model':'fixture',
                       'usage':{'prompt_tokens':100,'completion_tokens':10,'total_tokens':110},
                       'choices':[{'index':0,'delta':{'role':'assistant','content':'[NO_REPLY]'},'finish_reason':'stop'}]}
                return web.Response(text='data: '+json.dumps(frame)+'\n\ndata: [DONE]\n\n',content_type='text/event-stream')
            self.assertEqual(request.headers['Authorization'],'Bearer video-fixture-key');video_requests.append(body)
            self.assertEqual(body.get('reasoning_effort'),'high')
            self.assertEqual(body['model'],'video-fixture');self.assertEqual(len(body['messages']),2)
            self.assertEqual(body.get('max_completion_tokens',body.get('max_tokens')),32768)
            self.assertIn('视频转成供主线阅读的精炼描述',body['messages'][0]['content'])
            wire=json.dumps(body,ensure_ascii=False)
            for absent in ('UNRELATED_DSH_TOOL_PROMPT','Synthetic stable persona','QQ消息来源','private-video-token','原有历史'):
                self.assertNotIn(absent,wire)
            self.assertFalse(body.get('tools'))
            images=[p for p in body['messages'][1]['content'] if p.get('type')=='image_url']
            self.assertEqual(len(images),4);self.assertTrue(all(p['image_url']['url'].startswith('data:image/jpeg;base64,/9j/') for p in images))
            started.set();await release.wait()
            chunks=[{'choices':[{'index':0,'delta':{'role':'assistant','content':'彩色测试画面中的图形随时间变化。'},'finish_reason':None}]},
                    {'choices':[{'index':0,'delta':{},'finish_reason':'stop'}],'usage':{'prompt_tokens':100,'completion_tokens':20,'total_tokens':120}}]
            return web.Response(text=''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n',content_type='text/event-stream')
        app=web.Application(client_max_size=8*1024*1024);app.router.add_post('/autonomous/video_input',ipc)
        async def models(request):
            self.assertEqual(request.headers['Authorization'],'Bearer video-fixture-key')
            return web.json_response({'data':[{'id':'fixture','reasoning_efforts':['low']},
                                              {'id':'video-fixture','reasoning_efforts':['low','high']}]})
        app.router.add_get('/v1/models',models)
        app.router.add_post('/v1/chat/completions',model);app.router.add_post('/main/v1/chat/completions',model)
        runner=web.AppRunner(app);await runner.setup();server=web.TCPSite(runner,'127.0.0.1',0);await server.start()
        port=server._server.sockets[0].getsockname()[1]
        directory=tempfile.TemporaryDirectory();node=None
        try:
            node=await asyncio.create_subprocess_exec('node','--import','tsx','tests/helpers/dsh-video-host.ts',directory.name,lease['root'],str(port),stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            while True:
                line=await asyncio.wait_for(node.stdout.readline(),30)
                if b'VIDEO_HOST_READY' in line:break
                if not line:raise AssertionError((await node.stderr.read()).decode())
            await self.provider.client.close()
            with patch.object(ProviderOpenAIOfficial,'_create_http_client',lambda p,c:httpx.AsyncClient(trust_env=False,timeout=20)):
                self.provider=ProviderOpenAIOfficial({'id':'video-main','type':'openai_chat_completion','model':'fixture','api_base':f'http://127.0.0.1:{port}/main/v1','key':['fixture']},{})
            self.core.provider_manager.inst_map['platform-model']=self.provider
            def raw(id,parts):
                return Event.from_payload({'post_type':'message','message_type':'private','sub_type':'friend','self_id':90000000,'user_id':12345678,'message_id':id,'time':int(time.time()),'sender':{'user_id':12345678,'nickname':'Fixture'},'message':parts,'raw_message':''})
            staged=[]
            async def stage(raw):
                message=await platform.convert_message(raw);event=platform.create_event(message)
                event.set_extra('_hosted_lease',lease);event.set_extra('_hosted_generation',1)
                shared_context.observe(st.db,event,lease['config']);st.slot_changed.set();staged.append(event)
                return event
            video=raw(201,[{'type':'text','data':{'text':'看看这个视频'}},{'type':'video','data':{'file':'fixture.mp4','url':'https://multimedia.nt.qq.com.cn/fixture?private-video-token'}}])
            pending=asyncio.create_task(stage(video));await asyncio.wait_for(started.wait(),30)
            following=asyncio.create_task(stage(raw(202,[{'type':'text','data':{'text':'后面这条也照常处理'}}])))
            await asyncio.sleep(0);self.assertFalse(following.done());self.assertEqual(staged,[]);self.assertEqual(main_requests,[])
            release.set();first,later=await asyncio.wait_for(asyncio.gather(pending,following),20)
            self.assertEqual([str(e.message_obj.message_id) for e in staged],['201','202'])
            self.assertEqual(first.message_obj.raw_message,video);self.assertEqual(first.message_obj.timestamp,video['time'])
            event=first;work=st.pipeline.bind(event,lease)
            event.set_extra('_hosted_context',model_json({'identity':{'scope':work.scope,'sender_id':work.subject,'self_id':'90000000','owner':False},'state':{}}))
            token=current_message_event.set(event)
            try:await self.provider.text_chat(system_prompt='Synthetic stable persona',contexts=[],prompt=SOURCE+model_json({'scope':work.scope,'sender_id':work.subject,'event_id':work.event_id})+'\n'+event.get_message_str(),func_tool=None)
            finally:current_message_event.reset(token)
            messages=main_requests[0]['messages'];origins=[source(m) for m in messages if source(m)]
            self.assertEqual([str(o['event_id']) for o in origins],['201','202'])
            payload=model_json(messages);self.assertEqual(payload.count('[QQ视频分析]'),1)
            self.assertIn('彩色测试画面中的图形随时间变化。',payload)
            for absent in ('fixture.mp4','private-video-token','image_url','Video Attachment','frame-'):
                self.assertNotIn(absent,payload)
            # Re-conversion reuses the original verdict, without another DSH call.
            await platform.convert_retained_message(video);self.assertEqual(len(video_requests),1)
            self.assertEqual(len(main_requests),1);self.assertEqual(set(st.model_journals),{'bot_shared'})
            self.assertEqual(list((Path(directory.name)/'media-tasks').iterdir()),[])
            self.assertFalse((Path(lease['root'])/'dsh-sessions').exists(),'No persistent DSH conversation/video copy')
            print('VIDEO_WIRE_RESULT '+json.dumps({'dshRequests':1,'mainRequests':1,'maxOutputTokens':video_requests[0].get('max_completion_tokens',video_requests[0].get('max_tokens')),'events':['201','202'],'videoDescriptionCopies':1,'frameCount':4,'mainVideoBytes':0,'realQQSends':0,'paidModelCalls':0}))
        finally:
            release.set()
            if node:
                if node.stdin:node.stdin.close()
                try:await asyncio.wait_for(node.wait(),10)
                except asyncio.TimeoutError:node.kill();await node.wait()
            await runner.cleanup();directory.cleanup()


if __name__=='__main__':unittest.main(defaultTest='VideoWire.test_dsh_video_text_fifo_final_wire_and_original_verdict_reuse')
