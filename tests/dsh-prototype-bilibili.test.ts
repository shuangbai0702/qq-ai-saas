import {present} from './helpers/tool-fixture.js';
import test from 'node:test';import assert from 'node:assert/strict';import {mkdtemp,readFile} from 'node:fs/promises';import os from 'node:os';import path from 'node:path';import {createHash} from 'node:crypto';
import {createApp} from '../apps/control-api/src/app.js';import {issueTestInvite} from './helpers/invitations.js';import {openToolWork,attachToolIpc} from './helpers/tool-work.js';
import {BilibiliExecutor} from '../apps/node-agent/src/bilibili/executor.js';import {BiliWeb} from '../packages/bilibili/web-adapter.js';
import {biliOperations} from '../packages/contracts/bilibili.js';
import {bilibiliSource} from '../packages/dsh/bilibili-source.js';
// @ts-ignore explicit local mjs prototype
import {installedDsh,createKernel,delegateLocal} from '../packages/dsh/kernel.mjs';
// @ts-ignore installed native adapter; local opt-in only
import {nativeModel} from '../packages/dsh/native-model.mjs';

// No production roots, credentials, accounts or QQ processes. External reads require explicit opt-in.
test('DSH Bilibili uses actual catalog, original Work admission, SQLite receipt and executor',{timeout:120000},async t=>{
 const real=process.env.FISHBOT_DSH_PUBLIC_READ==='1',realModel=real&&process.env.FISHBOT_DSH_REAL_MODEL==='1',root=await mkdtemp(path.join(os.tmpdir(),'fishbot-dsh-bili-')),app=await createApp({root,agent:false});t.after(()=>app.app.close());
 const auth=await app.app.inject({method:'POST',url:'/v1/auth/register',payload:{inviteCode:await issueTestInvite(app.db),email:'dsh-local@example.invalid',password:'local-fixture-password',name:'local fixture'}});assert.equal(auth.statusCode,200,auth.body);
 const cookies={fish_session:auth.cookies[0].value};const created=await app.app.inject({method:'POST',url:'/v1/bots',cookies,payload:{name:'isolated dsh',protocol:'mock',apiKey:'synthetic-key'}});assert.equal(created.statusCode,201,created.body);
 const id=created.json().id;await app.db.query("UPDATE bot_config_revisions SET config=jsonb_set(config,'{behavior,ownerUin}','\"768687099\"') WHERE bot_id=$1",[id]);await app.db.query("UPDATE bots SET desired_state='running',health=$2 WHERE id=$1",[id,JSON.stringify({sampledAt:new Date().toISOString(),protocol:{online:true},ai:{ready:true}})]);
 const [bot]=await app.db.query('SELECT * FROM bots WHERE id=$1',[id]),native=await openToolWork(root,app.db,bot,'fixture-autonomous',1),closeIpc=await attachToolIpc(app.db,bot,native);t.after(async()=>{await closeIpc();await native.close();});
 await native.repo.configure(bot.tenant_id,id,1,{enabled:true,allowAnonymous:true,scopes:['public.read']});
 const key=Buffer.from((await readFile(path.join(root,'master.key'),'utf8')).trim(),'hex');let remoteReads=0;
 const web=real?new BiliWeb():new BiliWeb(async()=>{remoteReads++;return Response.json({code:0,data:{bvid:'BV1GJ411x7h7',aid:1,title:'Public fixture',owner:{mid:1,name:'fixture'},pages:[{cid:1,page:1,part:'fixture',duration:1}]}});});
 const executor=new BilibiliExecutor(app.db,root,key,web),scope='private:768687099',event='dsh-local-read';
 const workId='foreground:'+createHash('sha256').update('['+[id,scope,'768687099',event].map(v=>JSON.stringify(v)).join(', ')+']').digest('hex');
 await native.sql("INSERT INTO pipeline_events(scope,subject,event,at,source,stage,status,reason) VALUES(?,?,?,?,'message','model','received','')",[scope,'768687099',event,Date.now()/1000]);
 const identity={tenantId:bot.tenant_id,botId:id,workId,scope,delegationId:'read-1',generation:bot.generation,revision:bot.revision};let receipt:any;const receipts:any[]=[];
 const reads=real?[{operation:'video_info',args:{bvid:'BV1GJ411x7h7'}},{operation:'search',args:{query:'人工智能',limit:1}},{operation:'user_profile',args:{uid:'2'}},{operation:'comments',args:{aid:'170001',limit:1}},{operation:'transcript',args:{bvid:'BV1GJ411x7h7',segmentLimit:2}}]:[{operation:'video_info',args:{bvid:'BV1GJ411x7h7'}}];
 const source=bilibiliSource({identity,async readManifest(){const settings=await native.repo.settings(bot.tenant_id,id);return{version:1,botId:id,generation:bot.generation,revision:bot.revision,settingsRevision:settings.revision,operations:executor.catalog({config:settings.config})};},async dispatch(request:any,exec:any){
  assert.equal(exec.identity.botId,id);assert(reads.some(r=>r.operation===request.operation));
  const row=await native.repo.admit(bot,{...request,workId,stepId:String(exec.callId),authority:'foreground',senderId:'768687099',origin:{scope,eventId:event,objective:'read public video metadata'},deadlineAt:Date.now()+90000});
  await executor.execute(await native.repo.claim('isolated-dsh-worker'),exec.signal);receipt=present((await native.repo.get(bot.tenant_id,id,row.id))).result;receipts.push({operation:request.operation,execution:receipt.execution,status:receipt.receipt.status,error:receipt.error?.code});return receipt;
 }});
 const dsh=await installedDsh(),{LlmAdapter}=await dsh.load('dsh-llm');let calls=0;
 class Fixture extends LlmAdapter{async *stream(){
  const request=reads[calls++];
  if(request){const args=JSON.stringify(request.args),name='bilibili_'+request.operation;
   yield{type:'block-start',index:0,blockType:'tool-call'};yield{type:'tool-call-delta',index:0,id:'public-read-'+calls,name,argumentsDelta:args};yield{type:'block-end',index:0,block:{type:'tool-call',id:'public-read-'+calls,name,arguments:args}};yield{type:'finish',reason:'tool-calls'};
  }else{const done=receipts.filter(r=>r.execution==='completed').map(r=>r.operation),failed=receipts.filter(r=>r.execution!=='completed');
   const text='完成公共读取：'+done.join('、')+(done.length?'。来源：https://www.bilibili.com/video/BV1GJ411x7h7':'')+(failed.length?'。未完成：'+failed.map(r=>r.operation+' ('+(r.error||'unknown')+')').join('、'):'');
   yield{type:'block-start',index:0,blockType:'text'};yield{type:'text-delta',index:0,text};yield{type:'block-end',index:0,block:{type:'text',text}};yield{type:'finish',reason:'stop'};
  }
 }}
 const usage:any[]=[];let modelRequests=0;
 const adapter=realModel?await nativeModel({baseURL:'https://nai.lunarbyte.pw/v1',model:'deepseek-v4.1-flash'}):new Fixture();
 if(realModel)t.after(()=>adapter.close());
 const kernel=await createKernel({storageRoot:path.join(root,'dsh-sessions'),adapter});t.after(()=>kernel.close());
 const host={identity,assertCurrent:async()=>{},authorize:async()=>true,reserveModel:async()=>{modelRequests++;if(realModel&&modelRequests>3)throw Error('Local experiment request cap reached');return{settle:async(value:any)=>{usage.push(value);}};},discover:source.discover,validateArguments:source.validateArguments,execute:source.execute};
 const result=await delegateLocal(kernel,host,{goal:realModel?'读取 Bilibili 公开视频 https://www.bilibili.com/video/BV1GJ411x7h7 的标题、作者和时长，用中文简短回答并附视频链接。只需要基本信息，不需要评论、字幕或媒体分析。':'读取这个公开视频的详情'},{timeoutMs:90000});assert(receipt,JSON.stringify({result}));
 assert.equal(typeof result,'string');
 if(!realModel)assert.equal(receipts.length,reads.length);
 else{assert(receipts.some(r=>r.operation==='video_info'&&r.execution==='completed'));assert(result.includes('https://www.bilibili.com/video/BV1GJ411x7h7'));}
 assert.equal(receipt.schemaVersion,'fishbot.tool-result.v1');assert(['not_applicable','rejected','unknown'].includes(receipt.receipt.status));
 if(!real){assert.equal(receipt.execution,'completed');assert.equal(remoteReads,1);assert.equal((await source.discover()).every((v:any)=>v.effect==='read'),true);}
 console.log(JSON.stringify({kind:'DSH-original-Work-public-read',realNetwork:real,operations:receipts,finalOnly:typeof result,paidModelCalls:realModel?modelRequests:0,...realModel?{usage,final:result}: {},productionAccess:false}));
});


test('Bilibili source preserves authoritative constraints, Bot identity and public-read-only manifest',async()=>{
 const identity={botId:'local-bot',generation:1,revision:1};let calls=0;
 const row=(operation:keyof typeof biliOperations)=>({operation,scope:biliOperations[operation].scope,write:biliOperations[operation].write,args:biliOperations[operation].args.toJSONSchema(),status:'available_to_attempt'});
 let manifest:any={version:1,...identity,settingsRevision:1,operations:[row('video_info'),row('transcript'),row('account_info'),row('like'),row('analyze'),{operation:'not_registered',scope:'public.read',write:false,args:{}}]};
 const source=bilibiliSource({identity,readManifest:async()=>manifest,dispatch:async()=>{calls++;return{};}}),tools=await source.discover();
 assert.deepEqual(tools.map((v:any)=>v.id),['video_info','transcript']);
 assert.deepEqual(tools[0].definition.parameters,biliOperations.video_info.args.toJSONSchema());
 await assert.rejects(source.validateArguments(tools[0],{bvid:'wrong'}));
 await assert.rejects(source.validateArguments(tools[1],{bvid:'BV1GJ411x7h7',start:20,end:10}));
 await source.validateArguments(tools[0],{bvid:'BV1GJ411x7h7'});
 manifest={...manifest,botId:'other-bot'};await assert.rejects(source.discover(),/Bot manifest/);assert.equal(calls,0);
});

test('authenticated Bilibili scopes require explicit host grant and current authoritative manifest',async()=>{
 const identity={botId:'auth-bot',generation:1,revision:1};const dispatched:any[]=[];
 const row=(operation:keyof typeof biliOperations)=>({operation,scope:biliOperations[operation].scope,write:biliOperations[operation].write,args:biliOperations[operation].args.toJSONSchema(),status:'available_to_attempt'});
 let manifest:any={version:1,...identity,settingsRevision:1,operations:[row('account_info'),row('like'),row('comment'),row('coin'),row('dm_send')]};
 const source=bilibiliSource({identity,allowedScopes:['private.read','like.write','comment.write'],readManifest:async()=>manifest,dispatch:async(r:any)=>{dispatched.push(r);return{execution:'unknown',receipt:{status:'unknown'}};}});
 const tools=await source.discover();assert.deepEqual(tools.map((t:any)=>[t.id,t.effect]),[['account_info','read'],['like','write'],['comment','write']]);
 const like=tools.find((t:any)=>t.id==='like');await source.validateArguments(like,{bvid:'BV1GJ411x7h7',value:true});
 const result=await source.execute(like,{bvid:'BV1GJ411x7h7',value:true},{});assert.equal(result.execution,'unknown');assert.equal(result.receipt.status,'unknown');assert.equal(dispatched.length,1);
 await assert.rejects(source.validateArguments(like,{bvid:'BV1GJ411x7h7',value:'true'}));
 manifest={...manifest,settingsRevision:2,operations:manifest.operations.filter((r:any)=>r.operation!=='like')};
 await assert.rejects(source.execute(like,{bvid:'BV1GJ411x7h7',value:true},{}),/permission/);assert.equal(dispatched.length,1);
});
