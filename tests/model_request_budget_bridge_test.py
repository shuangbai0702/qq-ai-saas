"""Real local HTTP bridge shape and ownership; no paid inference or production."""
import asyncio,json,sys,unittest
from pathlib import Path
from unittest.mock import patch
from aiohttp import web
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'adapters/astrbot'))
from model_request_budget import bind,ModelBudgetRejected
from tool_request_budget import bind as bind_tools


class Bridge(unittest.IsolatedAsyncioTestCase):
    async def test_budget_refusals_expose_only_known_codes(self):
        for reason,expected in [('model_token_budget_exhausted','model_token_budget_exhausted'),
                                ('unexpected provider body','model_budget_rejected')]:
            with patch('model_request_budget.manifest',return_value={'botId':'bot'}),patch('bridge_http.post',return_value=(409,{'error':reason})):
                with self.assertRaises(ModelBudgetRejected) as caught:
                    await bind({}, {'cycleId':'cycle','id':'action','epoch':7},lambda:True)('request','reserve',12)
            self.assertEqual(caught.exception.code,expected)
            self.assertNotIn(reason,str(caught.exception))

    async def test_real_http_reserve_and_stale_owner_settlement(self):
        calls=[];live=True
        async def handler(request):
            self.assertEqual(request.headers['Authorization'],'Bearer fixture')
            calls.append(await request.json());return web.json_response({'status':'reserved'})
        app=web.Application();app.router.add_post('/internal/v1/bots/bot/model-request-budget',handler)
        runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        try:
            bridge={'url':'http://127.0.0.1:'+str(site._server.sockets[0].getsockname()[1]),'botId':'bot','token':'fixture'}
            with patch('model_request_budget.manifest',return_value=bridge):
                transition=bind({}, {'cycleId':'cycle','id':'action','epoch':7},lambda:live)
                await transition('request','reserve',16000);live=False
                with self.assertRaises(asyncio.CancelledError):await transition('new','reserve',16000)
                await transition('request','settled',99)
            self.assertEqual(calls,[{'workId':'action','epoch':7,'requestId':'request','phase':'reserve','source':'main','tokens':16000},{'workId':'action','epoch':7,'requestId':'request','phase':'settled','source':'main','tokens':99}])
        finally:await runner.cleanup()

    async def test_cycle_fails_closed_but_foreground_has_no_new_budget_authority(self):
        self.assertIsNone(bind({}, {'id':'foreground'},lambda:True))
        with patch('model_request_budget.manifest',return_value=None):
            with self.assertRaisesRegex(RuntimeError,'bridge_unavailable'):
                await bind({}, {'cycleId':'cycle','id':'action','epoch':7},lambda:True)('request','reserve',12)

    async def test_dsh_model_and_tool_requests_bind_original_task_over_actual_http(self):
        calls=[];live=True;lease={'id':'task','owner':'owner'}
        async def handler(request):
            calls.append((request.path,await request.json()));return web.json_response({})
        app=web.Application();app.router.add_post('/internal/v1/bots/bot/model-request-budget',handler);app.router.add_post('/internal/v1/bots/bot/tool-request-budget',handler)
        runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        try:
            bridge={'url':'http://127.0.0.1:'+str(site._server.sockets[0].getsockname()[1]),'botId':'bot','token':'fixture'}
            with patch('model_request_budget.manifest',return_value=bridge),patch('tool_request_budget.manifest',return_value=bridge):
                model=bind({}, {'cycleId':'cycle','id':'original','epoch':7},lambda:live,delegation=lease)
                tool=bind_tools({}, {'cycleId':'cycle','id':'original','epoch':7},lambda:live,delegation=lease)
                await model('model-1','reserve',100);await tool('tool-1');live=False
                with self.assertRaises(asyncio.CancelledError):await tool('tool-stale')
                await model('model-1','settled',50)
            self.assertEqual(len(calls),3)
            self.assertEqual(calls[0][1]['source'],'dsh');self.assertEqual(calls[0][1]['effectId'],lease['id']);self.assertEqual(calls[0][1]['owner'],lease['owner'])
            self.assertEqual(calls[1][1],{'workId':'original','epoch':7,'requestId':'tool-1','delegation':lease})
        finally:await runner.cleanup()


if __name__=='__main__':unittest.main()
