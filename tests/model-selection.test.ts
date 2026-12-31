import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import {mkdtemp,readFile} from 'node:fs/promises';
import path from 'node:path';
import {defaultConfig} from '../packages/contracts/index.js';
import {modelSelectionChanged,validateModelSelection} from '../packages/shared/model-catalog.js';
import {permitModelFixture} from './helpers/model-fixture.js';
import {createApp} from '../apps/control-api/src/app.js';
import {issueTestInvite} from './helpers/invitations.js';

test('no model is preselected, and actual catalogue membership governs all selected purposes',async()=>{
 assert.equal(defaultConfig.model,'');
 let gets=0;
 const transport=async()=>{gets++;return Response.json({data:[{id:'real-model'},{id:'real-aux'}]})};
 assert.equal(await validateModelSelection(defaultConfig,'',undefined,transport),'https://api.deepseek.com/v1');
 assert.equal(gets,0,'unconfigured draft makes no model request');
 await assert.rejects(()=>validateModelSelection({...defaultConfig,model:'deepseek-chat'},'key',undefined,transport),/不在.*列表/);
 await assert.rejects(()=>validateModelSelection({...defaultConfig,model:'real-model'},'',undefined,transport),/API Key/);
 await assert.rejects(()=>validateModelSelection({...defaultConfig,auxiliaryModel:'real-aux'},'key',undefined,transport),/主模型/);
 assert.equal(await validateModelSelection({...defaultConfig,model:'real-model',auxiliaryModel:'real-aux'},'key',undefined,transport),defaultConfig.baseUrl);
 await assert.rejects(()=>validateModelSelection({...defaultConfig,model:'real-model',summaryModel:'imagined'},'key',undefined,transport),/不在.*列表/);
 assert.equal(modelSelectionChanged(defaultConfig,{...defaultConfig,systemPrompt:'changed persona'}),false);
 assert.equal(modelSelectionChanged(defaultConfig,{...defaultConfig,summaryModel:'real-aux'}),true);
});

test('review effort is selected from the actual review model catalogue with no extra request',async()=>{
 let gets=0;
 const transport=async()=>{gets++;return Response.json({data:[{id:'main',supported_reasoning_efforts:['medium','low','high']},{id:'aux',supported_reasoning_efforts:['high','max']},{id:'unknown'}]})};
 const config={...defaultConfig,model:'main',reasoningEffort:'medium' as const,reviewReasoningEffort:'max' as const};
 await validateModelSelection(config,'fixture',undefined,transport);
 assert.equal(gets,1);assert.equal(config.reasoningEffort,'medium');assert.equal(config.reviewReasoningEffort,'low');
 const auxiliary={...config,auxiliaryModel:'aux'};
 await validateModelSelection(auxiliary,'fixture',undefined,transport);
 assert.equal(gets,2);assert.equal(auxiliary.reviewReasoningEffort,'high');assert.equal(auxiliary.model,'main');
 const unknown={...config,auxiliaryModel:'unknown'};
 await validateModelSelection(unknown,'fixture',undefined,transport);
 assert.equal(gets,3);assert.equal(unknown.reviewReasoningEffort,null);
});

test('validateModelSelection persists upstream max output tokens per role and clears undeclared entries',async()=>{
 const transport=async()=>Response.json({data:[
  {id:'main-96k',max_output_tokens:65536,max_thinking_tokens:96000},
  {id:'sum-128k',limits:{max_completion_tokens:131072}},
  {id:'undeclared',context_length:262144},
 ]});
 const config={...defaultConfig,model:'main-96k',summaryModel:'sum-128k',auxiliaryModel:'undeclared'};
 await validateModelSelection(config,'fixture',undefined,transport);
 assert.deepEqual(config.modelOutputTokens,{main:96000,summary:131072});
 const plain={...defaultConfig,model:'undeclared',modelOutputTokens:{main:99999}};
 await validateModelSelection(plain,'fixture',undefined,transport);
 assert.equal(plain.modelOutputTokens,undefined);
 const draft={...defaultConfig,model:'',modelOutputTokens:{main:99999}};
 await validateModelSelection(draft,'',undefined,transport);
 assert.equal(draft.modelOutputTokens,undefined);
});

test('API enforces discovered models, keeps unconfigured QQ usable, and leaves unrelated saves local',async t=>{
 const seen:Array<{method:string;url:string;auth:string}>=[];
 const upstream=http.createServer((req,res)=>{seen.push({method:req.method!,url:req.url!,auth:req.headers.authorization||''});res.setHeader('Content-Type','application/json');res.end(JSON.stringify({data:[{id:'real-model'},{id:'real-aux'}]}))});
 await new Promise<void>(r=>upstream.listen(0,'127.0.0.1',r));permitModelFixture(upstream);t.after(()=>new Promise<void>(r=>upstream.close(()=>r())));
 const root=await mkdtemp(path.resolve('.local/model-selection-'));
 const {app,db,agent}=await createApp({root,agent:false});t.after(()=>app.close());
 const reg=await app.inject({method:'POST',url:'/v1/auth/register',payload:{inviteCode:await issueTestInvite(db,3),email:'models@selection.test',password:'selection-test-password',name:'selection'}});
 assert.equal(reg.statusCode,200);const cookies={fish_session:reg.cookies[0].value};
 const baseUrl=`http://127.0.0.1:${(upstream.address()as any).port}/v1`,config={...defaultConfig,baseUrl};
 const create=(cfg:any)=>app.inject({method:'POST',url:'/v1/bots',cookies,payload:{name:'selection',apiKey:'synthetic-selection-key',config:cfg}});
 const draft=await create(config);assert.equal(draft.statusCode,201,draft.body);assert.equal(seen.length,0);
 const [draftBot]=await db.query('SELECT * FROM bots WHERE id=$1',[draft.json().id]);
 const ctx=await agent.context(draftBot);assert.equal(ctx.apiKey,'','saved key cannot enable SDK fallback without a selected model');
 await agent.ai.provision({...ctx,apiKey:'synthetic-selection-key'});
 const runtime=JSON.parse(await readFile(path.join(ctx.root,'ai/data/cmd_config.json'),'utf8'));
 assert.deepEqual(runtime.provider,[]);assert.equal(runtime.provider_settings.enable,false);assert.equal(runtime.agent_runner.config.model.provider_id,'');
 assert.equal((await create({...config,model:'deepseek-chat'})).statusCode,400);
 const selected={...config,model:'real-model',auxiliaryModel:'real-aux'};
 const made=await create(selected);assert.equal(made.statusCode,201,made.body);const id=made.json().id;
 const save=(cfg:any,revision=1,apiKey?:string)=>app.inject({method:'PUT',url:`/v1/bots/${id}/config`,cookies,payload:{name:'selection',expectedRevision:revision,config:cfg,apiKey}});
 const before=seen.length;
 assert.equal((await save({...selected,systemPrompt:'Edited persona'})).statusCode,200);
 assert.equal(seen.length,before,'persona edit does not refetch models');
 const bad=await save({...selected,model:'imagined'},2);assert.equal(bad.statusCode,400);
 const [same]=await db.query('SELECT revision FROM bots WHERE id=$1',[id]);assert.equal(same.revision,2);
 const staleBefore=seen.length;assert.equal((await save({...selected,model:'real-aux'},1)).statusCode,409);assert.equal(seen.length,staleBefore);
 const changed=await save({...selected,model:'real-aux'},2);assert.equal(changed.statusCode,200,changed.body);
 assert.equal((await save({...selected,baseUrl:baseUrl+'/other'},3)).statusCode,400,'stored key never follows an edited destination');
 assert.ok(seen.every(r=>r.method==='GET'&&r.url==='/v1/models'),'validation never performs paid inference');
});
