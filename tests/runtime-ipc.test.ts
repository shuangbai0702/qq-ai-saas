import {AutonomyConfigSchema} from '../packages/contracts/autonomous.js';
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import {runtimeIpc} from '../packages/shared/runtime-ipc.js';
import {AstrBotAdapter} from '../adapters/astrbot/index.js';
import {runtimeClient} from '../packages/shared/runtime-client.js';

test('autonomous IPC errors retain their operation and original HTTP or timeout classification',async t=>{
 const requests:string[]=[];
 const server=http.createServer(async(req,res)=>{for await(const _ of req){}requests.push(req.url!);if(req.url!.endsWith('/policy'))res.writeHead(503).end()});
 await new Promise<void>(resolve=>server.listen(0,'127.0.0.1',resolve));
 t.after(async()=>{server.closeAllConnections();await new Promise<void>(resolve=>server.close(()=>resolve()))});
 const port=(server.address() as import('node:net').AddressInfo).port;
 const client=runtimeClient({query:async(sql:string)=>sql.includes('FROM bots')?[{runtime_mode:'standalone',generation:1,revision:2}]:[{ai_port:port-1,token:'fixture-token'}]} as any);
 const bot={bot_id:'fixture',tenant_id:'tenant',generation:1,revision:2};
 await assert.rejects(()=>client(bot,'policy',{tenantId:'tenant',botId:'fixture',generation:1,revision:2,epoch:1,config:AutonomyConfigSchema.parse({}),issuedAt:1,until:2,cycleId:'',actionId:'',observedThrough:0},1000),(error:any)=>error.message==='autonomous_ipc_503'&&error.runtimeOperation==='policy');
 await assert.rejects(()=>client(bot,'snapshot',{},200),(error:any)=>error.name==='TimeoutError'&&error.runtimeOperation==='snapshot');
 assert.deepEqual(requests,['/autonomous/policy','/autonomous/snapshot']);
});

test('runtime IPC never forwards configuration bodies or trusts health across redirects',async t=>{
 let forwarded=0;
 const sink=http.createServer(async(req,res)=>{for await(const _ of req){}forwarded++;res.end(JSON.stringify({generation:1,revision:2,target:'cards'}))});
 await new Promise<void>(resolve=>sink.listen(0,'127.0.0.1',resolve));
 const target=`http://127.0.0.1:${(sink.address() as import('node:net').AddressInfo).port}/foreign`;
 const source=http.createServer((req,res)=>{res.writeHead(307,{Location:target});res.end()});
 await new Promise<void>(resolve=>source.listen(0,'127.0.0.1',resolve));
 t.after(async()=>{for(const server of [source,sink]){server.closeAllConnections();await new Promise<void>(resolve=>server.close(()=>resolve()))}});
 const port=(source.address() as import('node:net').AddressInfo).port;
 await assert.rejects(()=>runtimeIpc(port,'/members/fixture',{method:'POST',headers:{Authorization:'Bearer fixture'},body:{apiKey:'synthetic-secret'},timeoutMs:1000}));
 const adapter=new AstrBotAdapter({inspect:async()=>({pid:1,rssBytes:0})} as any,'','');
 const ctx:any={botId:'fixture',tenantId:'tenant',aiPort:port-1,generation:1,revision:2,token:'fixture',apiKey:'synthetic-secret',config:{},characterCardsEdit:{target:'cards'},toolsEdit:{},personaEdit:{}};
 for(const apply of [()=>adapter.applyCards(ctx),()=>adapter.applyTools(ctx),()=>adapter.applyPersona(ctx)])await assert.rejects(apply);
 assert.equal((await adapter.probe(ctx)).ready,false);
 assert.equal(forwarded,0,'even cross-port loopback redirects must not forward a model key or forge runtime readiness');
});

test('video source IPC fences stop and identity changes for dedicated and shared members',async t=>{
 const received:{url:string;headers:http.IncomingHttpHeaders;body:any}[]=[];
 const server=http.createServer(async(req,res)=>{let text='';for await(const part of req)text+=part;received.push({url:req.url!,headers:req.headers,body:JSON.parse(text)});res.setHeader('Content-Type','application/json');res.end('{"valid":true}')});
 await new Promise<void>(resolve=>server.listen(0,'127.0.0.1',resolve));
 t.after(async()=>{server.closeAllConnections();await new Promise<void>(resolve=>server.close(()=>resolve()))});
 const port=(server.address() as import('node:net').AddressInfo).port;
 for(const mode of ['dedicated','shared'])await t.test(mode,async()=>{
  const current={runtime_mode:mode,group_id:'group',generation:3,revision:7,desired_state:'running'};
  let member=true;
  const client=runtimeClient({query:async(sql:string,args:any[])=>{
   if(sql.includes('FROM bots')){assert.deepEqual(args,['fixture','tenant']);return [current]}
   if(sql.includes('FROM runtime_groups'))return member?[{health_port:port,token:'group-token',generation:11}]:[];
   if(sql.includes('FROM instances'))return member?[{ai_port:port-1,token:'instance-token'}]:[];
   throw new Error('unexpected SQL');
  }} as any);
  const bot={bot_id:'fixture',tenant_id:'tenant',generation:3,revision:7};
  assert.deepEqual(await client(bot,'video_input',{scope:'private:12345',event:'123',owner:'nonce'}),{valid:true});
  const last=received.at(-1)!;
  assert.equal(last.url,mode==='shared'?'/members/fixture/autonomous/video_input':'/autonomous/video_input');
  assert.equal(last.headers.authorization,'Bearer '+(mode==='shared'?'group-token':'instance-token'));
  assert.equal(last.headers['x-member-generation'],'3');assert.equal(last.headers['x-member-revision'],'7');
  assert.equal(last.headers['x-group-generation'],mode==='shared'?'11':undefined);
  assert.deepEqual(last.body,{scope:'private:12345',event:'123',owner:'nonce'});
  const count=received.length;
  await assert.rejects(()=>client({...bot,generation:2},'video_input',{scope:'private:12345',event:'123',owner:'nonce'}),/runtime_identity_changed/);
  await assert.rejects(()=>client({...bot,revision:6},'video_input',{scope:'private:12345',event:'123',owner:'nonce'}),/runtime_identity_changed/);
  current.desired_state='stopped';
  await assert.rejects(()=>client(bot,'video_input',{scope:'private:12345',event:'123',owner:'nonce'}),/runtime_not_running/);
  assert.equal(received.length,count,'stale or stopped preparation must not reach a worker');
  await client(bot,'tool',{operation:'ack',data:{id:'job',owner:'worker',status:'done'}});
  assert.equal(received.at(-1)!.body.data.status,'done','stopping cannot discard a real receipt');
  current.desired_state='running';member=false;
  await assert.rejects(()=>client(bot,'video_input',{scope:'private:12345',event:'123',owner:'nonce'}),mode==='shared'?/runtime_group_missing/:/runtime_instance_missing/);
 });
});
