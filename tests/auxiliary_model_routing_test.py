"""Trusted auxiliary routes at the SDK boundary; offline, no paid calls."""
import asyncio,contextvars,json,sys,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'adapters/astrbot'))
import model_cache as m

PHASES=('private_freshness','group_freshness','group_presence','owner_contact')
def lease(bot='one',model='aux-model'):
    return {'tenantId':'tenant-'+bot,'botId':bot,'config':{'model':'main-model','auxiliaryModel':model,'summaryModel':'sum-model','favoriteModel':'fav-model'}}
def event(owner):
    return NS(get_extra=lambda key,default=None:owner if key=='_hosted_lease' else default,get_platform_id=lambda:'fixture')

class RoutingTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_five_phases_config_and_provider_binding(self):
        provider=NS();other=NS();e=event(lease())
        m.bind_system_contract(provider,object(),e.get_extra('_hosted_lease'))
        self.addCleanup(m.unbind_system_contract,provider)
        self.assertIsNone(m.auxiliary_model(e,provider))
        for phase in PHASES:
            with m.auxiliary_scope(provider,phase):
                self.assertEqual(m.auxiliary_model(e,provider),'aux-model')
                self.assertIsNone(m.auxiliary_model(e,other))
        for phase in ('foreground','inner_execution','planning','orientation','deliberation','summary','media_caption'):
            with m.auxiliary_scope(provider,phase):self.assertIsNone(m.auxiliary_model(e,provider))
        for model in (None,'','  ',123,'x'*151,' padded '):
            owner=lease(model=model);m.bind_system_contract(provider,object(),owner)
            with m.auxiliary_scope(provider,PHASES[0]):self.assertIsNone(m.auxiliary_model(event(owner),provider))

    def test_lingering_other_bot_event_cannot_select_its_config(self):
        a=lease('a','aux-a');b=lease('b','aux-b');provider=NS()
        with m.auxiliary_scope(provider,'group_presence'):
            self.assertIsNone(m.auxiliary_model(event(a),provider))
            m.bind_system_contract(provider,object(),b)
            try:
                self.assertIsNone(m.auxiliary_model(event(a),provider))
                self.assertIsNone(m.auxiliary_model(event({**b,'tenantId':'wrong-tenant'}),provider))
                self.assertEqual(m.auxiliary_model(event(b),provider),'aux-b')
                self.assertEqual(m.auxiliary_model(event({**b,'config':a['config']}),provider),'aux-b')
                with m.decision_scope(provider,a,'group_freshness'):
                    self.assertIsNone(m.auxiliary_model(None,provider))
            finally:m.unbind_system_contract(provider)
            with m.decision_scope(provider,b,'group_freshness'):
                self.assertIsNone(m.auxiliary_model(event(a),provider))
                self.assertEqual(m.auxiliary_model(event(b),provider),'aux-b')

    async def test_nested_cancellation_and_concurrent_bot_leases_restore(self):
        provider=NS();a=lease('a','aux-a');b=lease('b','aux-b')
        ready=asyncio.Event();release=asyncio.Event()
        async def first():
            with m.auxiliary_scope(provider,'owner_contact'),m.decision_scope(provider,a,'group_freshness'):
                ready.set();await release.wait()
                self.assertEqual(m.auxiliary_model(None,provider),'aux-a')
                with m.auxiliary_scope(provider,'summary'):self.assertIsNone(m.auxiliary_model(None,provider))
                try:
                    with m.auxiliary_scope(provider,'small_summary'):raise asyncio.CancelledError()
                except asyncio.CancelledError:pass
                self.assertEqual(m.auxiliary_model(None,provider),'aux-a')
            self.assertIsNone(m.auxiliary_model(None,provider))
        async def second():
            await ready.wait()
            self.assertIsNone(m.auxiliary_model(None,provider))
            with m.auxiliary_scope(provider,'group_presence'),m.decision_scope(provider,b,'group_freshness'):
                self.assertEqual(m.auxiliary_model(None,provider),'aux-b');release.set()
                await asyncio.sleep(0)
                self.assertEqual(m.auxiliary_model(None,provider),'aux-b')
        await asyncio.gather(first(),second())

    def test_background_live_binding_and_config_removal(self):
        provider=NS();owner=lease()
        m.bind_system_contract(provider,object(),owner)
        try:
            with m.auxiliary_scope(provider,'group_presence'):
                self.assertEqual(m.auxiliary_model(None,provider),'aux-model')
                owner['config'].pop('auxiliaryModel')
                self.assertIsNone(m.auxiliary_model(None,provider))
            with m.auxiliary_scope(provider,'small_summary'):
                self.assertEqual(m.auxiliary_model(None,provider),'sum-model')
            with m.auxiliary_scope(provider,'sticker_caption'):
                self.assertEqual(m.auxiliary_model(None,provider),'fav-model')
        finally:m.unbind_system_contract(provider)

    async def test_real_payload_boundary_and_final_custom_body_merge(self):
        # Execute the actual installed wrapper functions, isolating unrelated
        # Journal machinery by stopping at the original SDK preparation call.
        from provider_wire_hooks import install_provider_hooks
        received=[]
        class Prepared(Exception):pass
        class Provider:
            async def _prepare_chat_payload(self,prompt,model=None):
                received.append((prompt,model))
                raise Prepared()
            def _apply_provider_specific_request_overrides(self,payload,extra):
                extra.update(self.provider_config['custom_extra_body'])
            text_chat=text_chat_stream=_resolve_image_part=None
        cv=contextvars.ContextVar('route-event',default=event(lease()))
        install_provider_hooks(Provider,cv,{},{},{},setting=lambda e:None,current=lambda e:True,
                               delivery_current=lambda e:True,provider_for=lambda _:None,inject=None)
        provider=Provider()
        provider.provider_config={'model':'main-model','custom_extra_body':{'model':'custom-main'}}
        m.bind_system_contract(provider,object(),cv.get().get_extra('_hosted_lease'))
        self.addCleanup(m.unbind_system_contract,provider)
        before=json.loads(json.dumps(provider.provider_config))
        for phase in (None,*PHASES,'summary'):
            with m.auxiliary_scope(provider,phase):
                with self.assertRaises(Prepared):await provider._prepare_chat_payload('body','caller-main')
                expected='aux-model' if phase in PHASES else 'caller-main'
                self.assertEqual(received[-1],('body',expected))
                payload={'model':expected};extra={}
                provider._apply_provider_specific_request_overrides(payload,extra)
                actual={**payload,**extra}
                self.assertEqual(actual['model'],'aux-model' if phase in PHASES else 'custom-main')
                token=m.begin_attempt(cv.get(),provider);rows=[]
                try:
                    with patch.object(m,'record_diagnostic',side_effect=lambda _,row:rows.append(row)):
                        m.observe_wire_request(NS(content=json.dumps({**actual,'messages':[]}).encode()))
                    self.assertEqual(rows[-1]['model'],actual['model'])
                finally:m.reset_attempt(token)
        self.assertEqual(provider.provider_config,before)

if __name__=='__main__':unittest.main(verbosity=2)
