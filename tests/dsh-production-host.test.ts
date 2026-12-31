import test from 'node:test';import assert from 'node:assert/strict';
import {dshToken,dshParentMatches,awaitBilibiliReceipt,delegatedCapabilityEnabled,DSH_MAIN_REPLY_REMINDER} from '../apps/node-agent/src/dsh-host.js';
const bot={id:'bot',tenant_id:'tenant',generation:1,revision:2};
const parent={bot_id:'bot',tenant_id:'tenant',generation:1,config_revision:2,authority:'foreground',work_id:'work',origin_scope:'group:12345',origin_event:'event',sender_id:'12345'};

test('DSH private/group history shares the original history switch; QQ space follows its own feature',()=>{
 assert(delegatedCapabilityEnabled({},'chat_history'));
 assert(!delegatedCapabilityEnabled({delegatedCapabilities:{groupHistory:false}},'chat_history'));
 assert(!delegatedCapabilityEnabled({},'qq_space'));
 assert(delegatedCapabilityEnabled({behavior:{qzone:true}},'qq_space'));
 assert(!delegatedCapabilityEnabled({behavior:{qzone:false}},'qq_space'));
 assert(!delegatedCapabilityEnabled({},'ungranted'));
});

test('model proxy accepts a large UTF8 body and rechecks Work before dispatch',async()=>{
 const {DshHost}=await import('../apps/node-agent/src/dsh-host.js');
 const {Readable}=await import('node:stream');const {EventEmitter}=await import('node:events');
 const host:any=new DshHost({} as any);let bodyRead=false,checks=0;
 const id='fishbot-'+'a'.repeat(64);
 host.modelRoutes.set(id,{token:'token',signal:new AbortController().signal,assertCurrent:async()=>{checks++;assert(bodyRead);throw Error('stale_work')}});
 const raw=Buffer.from(JSON.stringify({messages:[{role:'user',content:'多字节'.repeat(1_000_000)}]}));
 const req:any=Readable.from((async function*(){yield raw.subarray(0,40);yield raw.subarray(40);bodyRead=true})());
 req.url='/model/'+id+'/v1/chat/completions';req.method='POST';req.headers={authorization:'Bearer token'};
 await assert.rejects(host.modelRequest(req,new EventEmitter()),/stale_work/);
 assert.equal(checks,1);
});
test('production delegation tokens and parent bind tenant, Bot and exact generation/revision',()=>{
 const key=Buffer.alloc(32,1),token=dshToken(key,bot);assert.equal(token.length,64);
 for(const change of [{id:'other'},{tenant_id:'other'},{generation:2},{revision:3}])assert.notEqual(token,dshToken(key,{...bot,...change}));
 assert(dshParentMatches(bot,parent));
 for(const change of [{tenant_id:'other'},{generation:2},{config_revision:3},{authority:'autonomous'},{origin_event:null}])assert(!dshParentMatches(bot,{...parent,...change}));
});

test('history callback preserves complete multibyte evidence without a local context byte limit',async()=>{
 const {DshHost}=await import('../apps/node-agent/src/dsh-host.js');
 const {Readable}=await import('node:stream');const host:any=new DshHost({} as any);
 const text='历史证据'.repeat(100_000);let received:any;
 host.callbacks.set('history',{operation:'history_content',token:'token',resolve:(value:any)=>{received=value},reject:()=>assert.fail('valid evidence rejected')});
 const bytes=Buffer.from(JSON.stringify({id:'history',ok:true,value:{text}}));
 const req:any=Readable.from([bytes.subarray(0,61),bytes.subarray(61)]);req.method='POST';req.headers={authorization:'Bearer token'};
 await host.toolResult(req,{end(){},writeHead(){assert.fail('valid callback refused')}});
 assert.equal(received.text,text);assert.equal(host.callbacks.size,0);
});
test('production Bilibili waits original receipt, preserves unknown and never claims another task',async()=>{
 let reads=0,checks=0;const result={execution:'failed',receipt:{status:'unknown'}};
 const repo={get:async()=>++reads===1?{state:'queued'}:{state:'unknown',result},claim:()=>{throw Error('must not steal executor lease')}};
 assert.equal(await awaitBilibiliReceipt(repo,bot,'id',async()=>{checks++},new AbortController().signal,Date.now()+1000),result);
 assert.equal(checks,2);assert.equal(reads,2);
 const canceled=new AbortController();canceled.abort(new Error('stale owner'));
 await assert.rejects(awaitBilibiliReceipt(repo,bot,'id',async()=>canceled.signal.throwIfAborted(),canceled.signal,Date.now()+1000),/stale owner/);
 await assert.rejects(awaitBilibiliReceipt({get:async()=>({state:'claimed'})},bot,'id',async()=>{},new AbortController().signal,Date.now()-1),/pending_do_not_repeat/);
});


test('production host uses original model security transport, returns final only, resumes without replay',async t=>{
 const {DshHost}=await import('../apps/node-agent/src/dsh-host.js');
 const {mkdtemp,readFile,access}=await import('node:fs/promises');const path=await import('node:path');const os=await import('node:os');const http=await import('node:http');
 const root=await mkdtemp(path.join(os.tmpdir(),'fishbot-dsh-production-'));
 const final='final only\nhttps://example.com/',background='多'.repeat(3_000_000)+'_BACKGROUND_END';let modelCalls=0,visionCalls=0,toolPrompt='INITIAL_TOOL_PROMPT';
 const image=(await readFile(path.join('tests','fixtures','model-vision-probe.jpg'))).toString('base64');
 const upstream=http.createServer(async(req,res)=>{const chunks:Buffer[]=[];for await(const c of req)chunks.push(c);const raw=Buffer.concat(chunks).toString('utf8');if(req.url==='/autonomous/tool'){if(live.revision!==bot.revision){assert.equal(req.headers['x-member-revision'],String(live.revision));assert.equal(JSON.parse(raw).requestRevision,bot.revision)}res.end(JSON.stringify({valid:true}));return}
  modelCalls++;assert.equal(req.headers.authorization,'Bearer synthetic-server-key');assert.equal(req.url,'/v1/chat/completions');const body=JSON.parse(raw);assert.equal(body.model,'delegated-fixture');assert(!raw.includes('main Journal'));assert(!raw.includes(DSH_MAIN_REPLY_REMINDER));
  if(body.messages[1]?.content?.some?.((part:any)=>part.type==='image_url')){
   visionCalls++;
   assert.equal(raw.split(toolPrompt).length-1,1);assert(!raw.includes('INITIAL_TOOL_PROMPT'));
   assert.match(body.messages[0].content,/分析提供的图片/);assert.equal(body.messages.length,2);
   assert(!body.tools?.length);
   assert.equal(body.messages[1].content.find((part:any)=>part.type==='image_url').image_url.url,'data:image/jpeg;base64,'+image);
  }
  if(!body.messages[1]?.content?.some?.((part:any)=>part.type==='image_url')){assert(raw.includes(toolPrompt));assert.equal(raw.split(toolPrompt).length-1,1);if(toolPrompt==='UPDATED_TOOL_PROMPT')assert(!raw.includes('INITIAL_TOOL_PROMPT'));assert(raw.includes(background));}
  const followup=body.messages.some((m:any)=>typeof m.content==='string'&&m.content.includes('followup-goal'));
  if(followup){assert(body.messages.some((m:any)=>typeof m.content==='string'&&m.content.includes('\"goal\":\"fixture\"')));assert(body.messages.some((m:any)=>typeof m.content==='string'&&m.content.includes(final)));}
  const answer=followup?'followup conclusion':final;
  if(modelCalls===1){live.revision=3;toolPrompt='UPDATED_TOOL_PROMPT';}
  res.writeHead(200,{'Content-Type':'text/event-stream'});for(const row of [{choices:[{index:0,delta:{role:'assistant',content:answer},finish_reason:null}]},{choices:[{index:0,delta:{},finish_reason:'stop'}],usage:{prompt_tokens:100,completion_tokens:20,total_tokens:120}}])res.write('data: '+JSON.stringify(row)+'\n\n');res.end('data: [DONE]\n\n');
 });await new Promise<void>(resolve=>upstream.listen(0,'127.0.0.1',resolve));t.after(()=>new Promise<void>(resolve=>upstream.close(()=>resolve())));
 const port=(upstream.address() as import('node:net').AddressInfo).port;
 const env={port:process.env.FISHBOT_DSH_PORT,origins:process.env.FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS};process.env.FISHBOT_DSH_PORT='0';process.env.FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS='http://127.0.0.1:'+port;
 t.after(()=>{for(const [k,v] of Object.entries({FISHBOT_DSH_PORT:env.port,FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS:env.origins}))if(v===undefined)delete process.env[k];else process.env[k]=v});
 const live={...bot,desired_state:'running',runtime_mode:'dedicated',health:{sampledAt:new Date().toISOString(),protocol:{online:true},ai:{ready:true}}};
 const agent:any={root,key:Buffer.alloc(32,1),closed:false,context:async()=>({root:path.join(root,'bots',bot.id),apiKey:'synthetic-server-key',config:{baseUrl:'http://127.0.0.1:'+port+'/v1',model:'fixture',delegationModel:'delegated-fixture',toolPrompts:{dsh:toolPrompt},behavior:{ownerUin:'12345'}}}),
  db:{query:async(sql:string)=>sql.includes('SELECT r.revision,r.config,a.detail')?[{revision:2,config:{toolPrompts:{dsh:'INITIAL_TOOL_PROMPT'}}},{revision:3,config:{toolPrompts:{dsh:'UPDATED_TOOL_PROMPT'}},detail:{source:'authenticated_web_config',actorId:'user',credentialChanged:false}}]:sql.includes('SELECT runtime_mode')?[live]:sql.includes('SELECT ai_port')?[{ai_port:port-1,token:'ipc'}]:[live]},
  bilibili:{repo:{settings:async()=>({revision:1,config:{enabled:false,scopes:[]}})},catalog:()=>[]}};
 const host=new DshHost(agent,async()=>({discover:async()=>[],close:async()=>{}}));await host.start();t.after(()=>host.stop());
 const file=path.join(root,'bots',bot.id,'ai/dsh-bridge.json'),manifest=JSON.parse(await readFile(file,'utf8'));
 const payload={protocol:2,parent,delegationId:'call',input:{goal:'fixture',background}};
 const response=(body:any=payload)=>fetch(manifest.url,{method:'POST',headers:{Authorization:'Bearer '+manifest.token,'Content-Type':'application/json'},body:JSON.stringify(body)});
 const denied=await fetch(manifest.url,{method:'POST',headers:{Authorization:'Bearer invalid'},body:JSON.stringify(payload)});assert.equal(denied.status,409);assert.equal(modelCalls,0);
 const followup={...payload,delegationId:'followup-call',continueDelegationId:'call',input:{goal:'followup-goal'}};
 for(const [body,expected] of [[payload,final],[payload,final],[followup,'followup conclusion'],[followup,'followup conclusion']] as const){
  if(body===followup)toolPrompt='UPDATED_TOOL_PROMPT';
  const result=await response(body);assert.equal(result.status,200);let buffer='',text='',finals=0;
  for await(const chunk of result.body!){buffer+=Buffer.from(chunk).toString();let newline;while((newline=buffer.indexOf('\n'))>=0){const frame=JSON.parse(buffer.slice(0,newline));buffer=buffer.slice(newline+1);
   if(frame.type==='tool'){assert.equal(frame.operation,'discover');const answered=await fetch(manifest.url.replace('/delegate','/tool-result'),{method:'POST',headers:{Authorization:'Bearer '+manifest.token,'Content-Type':'application/json'},body:JSON.stringify({id:frame.id,ok:true,value:[]})});assert.equal(answered.status,200)}
   else{assert.equal(frame.type,'final');finals++;text=frame.text}
  }}assert.equal(finals,1);assert.equal(text,expected+'\n\n'+DSH_MAIN_REPLY_REMINDER);assert.equal(text.split(DSH_MAIN_REPLY_REMINDER).length-1,1);
 }assert.equal(modelCalls,2);
 const foreign=await response({...followup,parent:{...parent,origin_scope:'group:54321'}});
 assert.deepEqual(JSON.parse((await foreign.text()).trim()),{type:'error',error:'dsh_continue_session_missing'});assert.equal(modelCalls,2);
 assert(manifest.capabilities.includes('image_analysis'));
 const vision=await fetch(manifest.url,{method:'POST',headers:{Authorization:'Bearer '+manifest.token,'Content-Type':'application/json'},body:JSON.stringify({...payload,delegationId:'image-call',imageAnalysis:true})});
 assert.equal(vision.status,200);let buffer='',visionFinal='';
 for await(const chunk of vision.body!){
  buffer+=Buffer.from(chunk).toString();let newline;
  while((newline=buffer.indexOf('\n'))>=0){
   const frame=JSON.parse(buffer.slice(0,newline));buffer=buffer.slice(newline+1);
   if(frame.type==='tool'){
    assert.equal(frame.operation,'vision_images');
    const url=manifest.url.replace('/delegate','/tool-result');
    const headers={Authorization:'Bearer '+manifest.token,'Content-Type':'application/json','X-FishBot-Vision-Callback':frame.id};
    const denied=await fetch(url,{method:'POST',headers:{...headers,Authorization:'Bearer invalid'},body:'{}'});
    assert.equal(denied.status,403);
    const answered=await fetch(url,{method:'POST',headers,body:JSON.stringify({id:frame.id,ok:true,value:{eventId:'event',positions:[2],images:[{mimeType:'image/jpeg',width:320,height:180,data:image}]}})});
    assert.equal(answered.status,200);
   }else{assert.equal(frame.type,'final');visionFinal=frame.text}
  }
 }
 assert(visionFinal.startsWith('DSH 视觉观察，QQ 事件 "event"，图片位置 2。'));
 assert(visionFinal.includes(JSON.stringify(final)));
 assert(visionFinal.endsWith('\n\n'+DSH_MAIN_REPLY_REMINDER));
 assert.equal(visionCalls,1);assert.equal(modelCalls,3);
 // @ts-expect-error the installed DSH kernel bridge is an untyped local ESM module
 const {sessionIdentity}=await import('../packages/dsh/kernel.mjs');
 const visionSession=sessionIdentity({tenantId:bot.tenant_id,botId:bot.id,workId:parent.work_id,scope:parent.origin_scope,delegationId:'image-call'});
 await assert.rejects(access(path.join(root,'bots',bot.id,'dsh-sessions','_no-cwd',visionSession)));
 await host.stop();await host.stop();await assert.rejects(access(file));
});


test('cold boot retires only its own production bridge before optional DSH startup',async()=>{
 const {DshHost}=await import('../apps/node-agent/src/dsh-host.js');const {mkdtemp,mkdir,writeFile,readFile,access}=await import('node:fs/promises');const path=await import('node:path');const os=await import('node:os');
 const root=await mkdtemp(path.join(os.tmpdir(),'dsh-bridge-cold-'));const file=path.join(root,'bots',bot.id,'ai/dsh-bridge.json');await mkdir(path.dirname(file),{recursive:true});
 const agent:any={root,db:{query:async()=>[bot]}};const host=new DshHost(agent);
 await writeFile(file,JSON.stringify({mode:'production',botId:bot.id,tenantId:'foreign'}));await host.clearPreviousBridges();assert((await readFile(file,'utf8')).includes('foreign'));
 await writeFile(file,JSON.stringify({mode:'production',botId:bot.id,tenantId:bot.tenant_id,generation:0}));await host.clearPreviousBridges();await assert.rejects(access(file));
});

test('bridge publication rejects delayed old configurations and joins shutdown',async()=>{
 const {DshHost}=await import('../apps/node-agent/src/dsh-host.js');const {mkdtemp,readFile,access}=await import('node:fs/promises');const path=await import('node:path');const os=await import('node:os');
 const root=await mkdtemp(path.join(os.tmpdir(),'dsh-publish-order-')),live={...bot,desired_state:'running'};
 let hold=false,ready=()=>{},release=()=>{};let entered=Promise.resolve();
 const barrier=()=>{hold=true;entered=new Promise<void>(r=>ready=r)};
 const metadata={id:'registered_search',capability:'web_search',delegation:{group:'网络',description:'源工具自己的介绍'}};
 const agent:any={root,key:Buffer.alloc(32,1),closed:false,db:{query:async()=>[{...live}]},bilibili:{repo:{settings:async()=>({config:{enabled:false}})},catalog:()=>[]},
  context:async()=>{const snapshot={root:path.join(root,'bots',live.id),apiKey:'fixture',config:{delegatedCapabilities:{webSearch:live.revision===2},behavior:{}}};if(hold){hold=false;ready();await new Promise<void>(r=>release=r)}return snapshot}};
 const host:any=new DshHost(agent);host.server={close:(done:()=>void)=>done()};host.search={discover:async()=>[metadata],close:async()=>{}};
 const file=path.join(root,'bots',live.id,'ai/dsh-bridge.json');await host.publish();const initial=await readFile(file,'utf8');assert(initial.includes(metadata.delegation.description));
 barrier();const old=host.publish();await entered;live.revision=3;const latest=host.publish();release();await Promise.all([old,latest]);
 const saved=JSON.parse(await readFile(file,'utf8'));assert.equal(saved.revision,3);assert(!saved.capabilities.includes('web_search'));assert(!JSON.stringify(saved.introductions).includes(metadata.delegation.description));
 const stable=await readFile(file,'utf8');await host.publish();assert.equal(await readFile(file,'utf8'),stable);
 barrier();const pending=host.publish();await entered;const stopped=host.stop();release();await Promise.all([pending,stopped]);await assert.rejects(access(file));await host.publish();await assert.rejects(access(file));
});

test('DSH host sends 64K default max_tokens and automatically falls back to 32K on 400 rejection',async t=>{
 const http=await import('node:http');
 const {DshHost}=await import('../apps/node-agent/src/dsh-host.js');
 const {clearRememberedOutputLimits}=await import('../packages/shared/model-defaults.js');
 const {mkdtemp,readFile}=await import('node:fs/promises');const path=await import('node:path');const os=await import('node:os');
 clearRememberedOutputLimits();t.after(()=>clearRememberedOutputLimits());
 const root=await mkdtemp(path.join(os.tmpdir(),'dsh-output-fallback-'));
 const sentLimits:number[]=[];
 const upstream=http.createServer(async(req,res)=>{
  const chunks:Buffer[]=[];for await(const c of req)chunks.push(c);
  if(req.url==='/autonomous/tool'){res.end(JSON.stringify({valid:true}));return}
  const body=JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const limit=body.max_completion_tokens??body.max_tokens;
  sentLimits.push(limit);
  if(limit>32768){
   res.writeHead(400,{'Content-Type':'application/json'});
   res.end(JSON.stringify({error:{param:'max_tokens',message:'max_tokens must be <= 32768'}}));
   return;
  }
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  for(const row of [{choices:[{index:0,delta:{role:'assistant',content:'dsh fallback ok'},finish_reason:null}]},{choices:[{index:0,delta:{},finish_reason:'stop'}],usage:{prompt_tokens:20,completion_tokens:10,total_tokens:30}}])res.write('data: '+JSON.stringify(row)+'\n\n');
  res.end('data: [DONE]\n\n');
 });
 await new Promise<void>(resolve=>upstream.listen(0,'127.0.0.1',resolve));t.after(()=>new Promise<void>(resolve=>upstream.close(()=>resolve())));
 const port=(upstream.address() as import('node:net').AddressInfo).port;
 const env={port:process.env.FISHBOT_DSH_PORT,origins:process.env.FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS};
 process.env.FISHBOT_DSH_PORT='0';process.env.FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS='http://127.0.0.1:'+port;
 t.after(()=>{for(const [k,v] of Object.entries({FISHBOT_DSH_PORT:env.port,FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS:env.origins}))if(v===undefined)delete process.env[k];else process.env[k]=v});
 const live={...bot,desired_state:'running',runtime_mode:'dedicated',health:{sampledAt:new Date().toISOString(),protocol:{online:true},ai:{ready:true}}};
 const agent:any={root,key:Buffer.alloc(32,1),closed:false,
  context:async()=>({root:path.join(root,'bots',bot.id),apiKey:'synthetic-key',config:{baseUrl:'http://127.0.0.1:'+port+'/v1',model:'fallback-model',behavior:{ownerUin:'12345'}}}),
  db:{query:async(sql:string)=>sql.includes('SELECT ai_port')?[{ai_port:port-1,token:'ipc'}]:[live]},
  bilibili:{repo:{settings:async()=>({revision:1,config:{enabled:false,scopes:[]}})},catalog:()=>[]}};
 const host=new DshHost(agent,async()=>({discover:async()=>[],close:async()=>{}}));await host.start();t.after(()=>host.stop());
 const manifest=JSON.parse(await readFile(path.join(root,'bots',bot.id,'ai/dsh-bridge.json'),'utf8'));
 for(const delegationId of ['fb-1','fb-2']){
  const res=await fetch(manifest.url,{method:'POST',headers:{Authorization:'Bearer '+manifest.token,'Content-Type':'application/json'},body:JSON.stringify({protocol:2,parent,delegationId,input:{goal:'check fallback'}})});
  assert.equal(res.status,200);
  let buffer='',finalText='';
  for await(const chunk of res.body!){buffer+=Buffer.from(chunk).toString();let newline;while((newline=buffer.indexOf('\n'))>=0){const frame=JSON.parse(buffer.slice(0,newline));buffer=buffer.slice(newline+1);
   if(frame.type==='tool'){const answered=await fetch(manifest.url.replace('/delegate','/tool-result'),{method:'POST',headers:{Authorization:'Bearer '+manifest.token,'Content-Type':'application/json'},body:JSON.stringify({id:frame.id,ok:true,value:[]})});assert.equal(answered.status,200)}
   else{assert.equal(frame.type,'final');finalText=frame.text}
  }}
  assert(finalText.includes('dsh fallback ok'));
 }
 assert.deepEqual(sentLimits,[65536,32768,32768]);
});
