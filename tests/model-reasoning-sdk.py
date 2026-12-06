"""Browser-saved configs reach the real AstrBot SDK's controlled HTTP wire."""
import asyncio,json,os,sys,tempfile
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]

async def main():
    with tempfile.TemporaryDirectory() as root:
        os.environ['ASTRBOT_ROOT']=root
        import runtime_bootstrap
        runtime_bootstrap.initialize_runtime_bootstrap()
        from slim_bootstrap import install
        install()
        import httpx
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
        seen=[]
        async def send(request):
            body=json.loads(request.content);seen.append(body)
            return httpx.Response(200,json={'id':'reasoning-fixture','model':body['model'],'choices':[{'index':0,'message':{'role':'assistant','content':'OK'},'finish_reason':'stop'}],'usage':{'prompt_tokens':1,'completion_tokens':1,'total_tokens':2}})
        fixtures=json.loads(Path(sys.argv[1]).read_text(encoding='utf8'))
        for item in fixtures:
            config={**item['config'],'key':['synthetic-fixture-key'],'api_base':'https://fixture.invalid/v1'}
            with patch.object(ProviderOpenAIOfficial,'_create_http_client',lambda _self,_config:httpx.AsyncClient(transport=httpx.MockTransport(send))):
                provider=ProviderOpenAIOfficial(config,{})
            try:
                result=await provider.text_chat(prompt='fixture',contexts=[],system_prompt='fixture',request_max_retries=0)
                assert result.completion_text=='OK'
                assert seen[-1].get('reasoning_effort')==item.get('expected'),seen[-1].keys()
                if item.get('expected') is None:assert 'reasoning_effort' not in seen[-1]
            finally:await provider.client.close()
        assert len(seen)==4
        print('PASS real SDK HTTP: browser-saved medium/low/high sent exactly, explicit provider default omits reasoning_effort')

if __name__=='__main__':asyncio.run(main())
