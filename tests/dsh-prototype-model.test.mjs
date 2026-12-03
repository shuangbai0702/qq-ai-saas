import test from 'node:test';import assert from 'node:assert/strict';import http from 'node:http';
import {mkdtemp,readFile} from 'node:fs/promises';import os from 'node:os';import path from 'node:path';
import {nativeModel} from '../packages/dsh/native-model.mjs';
import {createKernel,delegateLocal,delegateVideo} from '../packages/dsh/kernel.mjs';

test('installed native adapter preserves complete input and accepts provider usage above 128k',async t=>{
 let wire,rejectCapacity=false,capacityRequests=0;const report='local fixture',toolPrompt='完整工具能力说明'.repeat(1800)+'_TOOL_END';
 const server=http.createServer(async(req,res)=>{
  const chunks=[];for await(const chunk of req)chunks.push(chunk);wire=JSON.parse(Buffer.concat(chunks).toString('utf8'));
  if(rejectCapacity){capacityRequests++;res.writeHead(400,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{message:'maximum context length exceeded by provider',code:'context_length_exceeded',type:'invalid_request_error'}}));return;}
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  for(const value of [{id:'local',object:'chat.completion.chunk',created:0,model:'fixture',choices:[{index:0,delta:{role:'assistant',content:report},finish_reason:null}]},{id:'local',object:'chat.completion.chunk',created:0,model:'fixture',choices:[{index:0,delta:{},finish_reason:'stop'}],usage:{prompt_tokens:180000,completion_tokens:8,total_tokens:180008}}])res.write('data: '+JSON.stringify(value)+'\n\n');
  res.end('data: [DONE]\n\n');
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));t.after(()=>new Promise(resolve=>server.close(resolve)));
 const name='FISHBOT_DSH_FIXTURE_KEY';process.env[name]='synthetic-local-key';t.after(()=>{delete process.env[name];});
 const adapter=await nativeModel({baseURL:'http://127.0.0.1:'+server.address().port+'/v1',model:'fixture',keyEnv:name});t.after(()=>adapter.close());
 const kernel=await createKernel({storageRoot:await mkdtemp(path.join(os.tmpdir(),'dsh-model-wire-')),adapter,toolPrompt});t.after(()=>kernel.close());
 const final=await delegateLocal(kernel,{identity:{tenantId:'local',botId:'local',workId:'local',scope:'private:local',delegationId:'wire'},assertCurrent:async()=>{},discover:async()=>[],authorize:async()=>false,reserveModel:async()=>({settle:async()=>{}})},{goal:'fixture'});
 assert.deepEqual(final,report);assert.equal(wire.max_completion_tokens??wire.max_tokens,8192);
 assert.equal(wire.stream,true);assert.equal(wire.messages[0].role,'system');
 assert.ok(wire.messages[0].content.includes(toolPrompt));
 const evidence='视频语音与时间证据'.repeat(4000)+'_VIDEO_END';
 const images=adapter.registerImages([{mimeType:'image/jpeg',width:320,height:180,data:(await readFile('tests/fixtures/model-vision-probe.jpg')).toString('base64')}]);
 const video=await delegateVideo(kernel,{identity:{tenantId:'local',botId:'local',workId:'video',scope:'private:local',delegationId:'video'},assertCurrent:async()=>{},reserveModel:async()=>({settle:async()=>{}})},evidence,images);
 assert.equal(video,report);assert.equal(wire.messages[1].content.find(p=>p.type==='text').text,evidence);
 rejectCapacity=true;
 const failed=await delegateLocal(kernel,{identity:{tenantId:'local',botId:'local',workId:'capacity',scope:'private:local',delegationId:'capacity'},assertCurrent:async()=>{},discover:async()=>[],authorize:async()=>false,reserveModel:async()=>({settle:async()=>{}})},{goal:'fixture capacity error'});
 assert.match(failed,/委托未完成/);assert.ok(capacityRequests>0);
 assert.ok(wire.messages[0].content.includes(toolPrompt));
});
