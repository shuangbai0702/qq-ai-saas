import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import {mkdtemp,mkdir,readFile,writeFile} from 'node:fs/promises';
import {chromium} from 'playwright';
import {createApp} from '../apps/control-api/src/app.js';
import {defaultConfig} from '../packages/contracts/index.js';
import {issueTestInvite} from './helpers/invitations.js';
import {permitModelFixture} from './helpers/model-fixture.js';

const requests:string[]=[],errors:string[]=[];
const fixture=http.createServer((req,res)=>{
 requests.push(req.method+' '+req.url);
 res.setHeader('Content-Type','application/json');res.end(JSON.stringify({data:[
  {id:'declared-medium',supported_reasoning_efforts:['low','medium','high']},
  {id:'declared-other',supported_reasoning_efforts:['low','high']},
  {id:'high-only',supported_reasoning_efforts:['high','max']},
  {id:'max-only',supported_reasoning_efforts:['max']},
  {id:'boolean-only',supports_reasoning:true},{id:'undeclared'},
 ]}));
});
await new Promise<void>(resolve=>fixture.listen(0,'127.0.0.1',resolve));permitModelFixture(fixture);
const x=await createApp({root:await mkdtemp(path.resolve('.local/model-reasoning-browser-')),databaseUrl:'',agent:false});
const browser=await chromium.launch({headless:true}),previous=process.env.APP_ORIGIN;
const output=process.env.TEST_OUTPUT_DIR||'.local/model-reasoning-browser';await mkdir(output,{recursive:true});
try{
 const address=await x.app.listen({host:'127.0.0.1',port:0});process.env.APP_ORIGIN=address;
 const context=await browser.newContext(),registration=await context.request.post(address+'/v1/auth/register',{data:{inviteCode:await issueTestInvite(x.db),email:'reasoning@fixture.test',name:'档位验证',password:'fixture-password-123'}});
 assert.equal(registration.status(),200);
 const baseUrl='http://127.0.0.1:'+(fixture.address() as any).port+'/v1';
 const made=await context.request.post(address+'/v1/bots',{data:{name:'档位测试',protocol:'mock',config:{...defaultConfig,baseUrl},apiKey:'synthetic-reasoning-key'}});
 assert.equal(made.status(),201);const id=(await made.json()).id;
 const page=await context.newPage();page.on('pageerror',error=>errors.push(error.message));
 await page.route('**/v1/platform-model/balance',route=>route.fulfill({json:{enabled:true,available:10000,granted:10000,spent:0,reserved:0}}));
 await page.goto(address+'/#/bots/'+id+'/config/model');
 const model=page.getByLabel('选择模型',{exact:true}),effort=page.getByLabel('模型思考强度',{exact:true});
 try{await model.waitFor()}catch(error){await page.screenshot({path:output+'/failure.png',fullPage:true});await writeFile(output+'/failure.html',await page.content());throw error}
 await page.getByRole('button',{name:'关闭公告',exact:true}).click();
 // Switching back to the same credentials must not revive an aborted lookup.
 const source=page.getByRole('combobox',{name:/模型来源/}),refresh=page.getByRole('button',{name:'刷新模型列表',exact:true});
 let release!:()=>void;
 const hold=new Promise<void>(resolve=>{release=resolve});
 await page.route('**/v1/model-catalog',async route=>{await hold;await route.abort()},{times:1});
 try{
  await Promise.all([page.waitForRequest('**/v1/model-catalog'),refresh.click()]);
  assert.equal(await refresh.isDisabled(),true);
  await source.selectOption('platform');
  await source.selectOption('personal');
  assert.equal(await refresh.isEnabled(),true,'aborted lookup must allow a new refresh');
 }finally{release()}
 await page.getByRole('button',{name:'刷新模型列表',exact:true}).click();
 await model.locator('option[value="declared-medium"]').waitFor({state:'attached'});
 for(const [name,value] of [['declared-medium','medium'],['declared-other','low'],['high-only','high'],['max-only','max'],['boolean-only',''],['undeclared','']] as const){
  await model.selectOption(name);assert.equal(await effort.inputValue(),value,name);
 }
 await model.selectOption('declared-medium');assert.equal(await effort.inputValue(),'medium');
 const providers:Array<{expected:string|undefined;config:Record<string,unknown>}>=[];
 async function save(expected:string|undefined){
  const response=page.waitForResponse(r=>r.url().endsWith('/v1/bots/'+id+'/config')&&r.request().method()==='PUT');
  await page.getByRole('button',{name:'保存并应用',exact:true}).click();const result=await response;assert.equal(result.status(),200,await result.text());
  const saved=await(await context.request.get(address+'/v1/bots/'+id)).json();assert.equal(saved.config.reasoningEffort,expected);assert.equal(saved.config.reviewReasoningEffort,'low','review default stays independent of manual main reasoning');
  const [bot]=await x.db.query('SELECT * FROM bots WHERE id=$1',[id]);const ctx=await x.agent.context(bot);await x.agent.ai.provision(ctx);
  const runtime=JSON.parse(await readFile(path.join(ctx.root,'ai/data/cmd_config.json'),'utf8'));providers.push({expected,config:runtime.provider[0]});
  assert.equal(JSON.parse(await readFile(path.join(ctx.root,'ai/runtime.json'),'utf8')).config.reviewReasoningEffort,'low');
  await page.reload();await model.waitFor({state:'attached'});assert.equal(await effort.inputValue(),expected??'');
 }
 await save('medium');
 await page.getByRole('button',{name:'刷新模型列表',exact:true}).click();await model.locator('option[value="declared-other"]').waitFor({state:'attached'});await model.selectOption('declared-other');await save('low');
 await effort.selectOption('high');await page.getByRole('button',{name:'刷新模型列表',exact:true}).click();await model.locator('option[value="declared-medium"]').waitFor({state:'attached'});assert.equal(await effort.inputValue(),'high','refresh preserves a manual effort');
 await save('high');
 await effort.selectOption('');await page.getByRole('button',{name:'刷新模型列表',exact:true}).click();await model.locator('option[value="declared-medium"]').waitFor({state:'attached'});assert.equal(await effort.inputValue(),'','explicit provider default survives refresh');
 await save(undefined);
 assert.deepEqual(errors,[]);assert.ok(requests.every(request=>request==='GET /v1/models'));assert.equal((await x.db.query('SELECT * FROM runtime_groups')).length,0);
 await writeFile(output+'/providers.json',JSON.stringify(providers,null,2));
 console.log('PASS browser: confirmed medium/low/high/max priority, absent/unsupported follow, manual high and follow preserved across refresh/save/reload, generated SDK configs, no inference or QQ start');
}finally{
 await browser.close();await x.app.close();fixture.closeAllConnections();await new Promise<void>(resolve=>fixture.close(()=>resolve()));
 if(previous===undefined)delete process.env.APP_ORIGIN;else process.env.APP_ORIGIN=previous;
}
