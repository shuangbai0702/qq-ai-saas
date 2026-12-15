import {reserveCredits,settleCredits as settle,dispatchCredits,receiptCredits,rejectedCredits,recoverCreditReceipts,unconfirmedCredits,releaseUndispatchedCredits} from './platform-credits.js';
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import {once} from 'node:events';
import type {FastifyInstance,FastifyReply,FastifyRequest} from 'fastify';
import {z} from 'zod';
import type {Sql} from '../../../packages/database/index.js';
import {videoReasoningEffort} from '../../../packages/shared/model-catalog.js';
import {VIDEO_COMPLETION_TIMEOUT_MS} from '../../../packages/shared/model-defaults.js';
import {modelHttp,modelCredentialDestination} from '../../../packages/shared/model-http.js';
import {decrypt} from '../../../packages/shared/security.js';
import {platformModelId,platformModelPath,verifyPlatformModelCredential} from '../../../packages/shared/platform-model.js';
import type {PlatformModels} from './platform-models-admin.js';

export const platformSecretPurpose='fishbot:platform-model:v1';
const platformCredentials=z.object({primary:z.string().min(1),fallback:z.string().min(1)});
type PlatformSecrets=z.infer<typeof platformCredentials>;
const quotaRejectionCodes=new Set(['insufficient_quota','insufficient_user_quota','insufficient_token_quota','quota_exhausted']);
const contract=z.object({model:z.literal(platformModelId),messages:z.array(z.record(z.string(),z.unknown())).min(1),stream:z.boolean().optional(),max_tokens:z.number().int().min(1).max(65536).optional(),max_completion_tokens:z.number().int().min(1).max(65536).optional(),tools:z.array(z.unknown()).optional(),tool_choice:z.unknown().optional(),parallel_tool_calls:z.boolean().optional(),temperature:z.number().optional(),top_p:z.number().optional(),stop:z.union([z.string(),z.array(z.string())]).optional(),response_format:z.record(z.string(),z.unknown()).optional(),prompt_cache_key:z.string().max(256).optional()});
const invalid=(message:string,statusCode=400)=>Object.assign(new Error(message),{statusCode});
const maxFrameChars=2*1024*1024;
const maxResponseBytes=4*1024*1024;

export async function loadPlatformModelSecret(root:string,key:Buffer):Promise<PlatformSecrets|''>{
 try{
  const value=decrypt(key,platformSecretPurpose,(await readFile(path.join(root,'platform-model-secret'),'utf8')).trim());
  if(!value)return '';
  return value.startsWith('{')?platformCredentials.parse(JSON.parse(value)):{primary:'',fallback:value};
 }catch(error){if((error as NodeJS.ErrnoException).code==='ENOENT')return '';throw error}
}

async function authorizedBot(db:Sql,key:Buffer,auth:string,lock=false){
 const id=auth.match(/^Bearer (fish-platform\.([0-9a-f-]{36})\.[A-Za-z0-9_-]{43})$/i);
 if(!id||!z.uuid().safeParse(id[2]).success)throw invalid('平台模型认证无效',401);
 const [bot]=await db.query(`SELECT b.id,b.tenant_id,b.generation,b.revision,r.config FROM bots b
  JOIN bot_config_revisions r ON r.bot_id=b.id AND r.revision=b.revision WHERE b.id=$1 AND b.deleted_at IS NULL${lock?' FOR SHARE OF b':''}`,[id[2]]);
 if(!bot||bot.config?.platformModel!==true||!verifyPlatformModelCredential(key,bot,id[1]))throw invalid('平台模型认证已失效',401);
 return bot;
}

async function reserve(db:Sql,key:Buffer,auth:string,tokens:number){
 return db.transaction(async tx=>{
  const bot=await authorizedBot(tx,key,auth,true);
  return reserveCredits(tx,bot.tenant_id,bot.id,tokens);
 });
}

async function personalConnection(db:Sql,key:Buffer,auth:string){
 return db.transaction(async tx=>{
  // Revalidate revision/tenant after the failed reservation. The same Bot lock
  // used by config saves binds the current personal destination and credential.
  const bot=await authorizedBot(tx,key,auth,true),config=bot.config;
  const [secret]=await tx.query('SELECT ciphertext FROM secrets WHERE bot_id=$1 AND tenant_id=$2',[bot.id,bot.tenant_id]);
  const missing=()=>invalid('平台额度不足，且未保存完整的自备模型配置。请填写自备模型 URL、模型 ID 和 Key。',402);
  if(!secret?.ciphertext||!config.baseUrl||!config.model||config.model===platformModelId)throw missing();
  let baseUrl:string,credential:string;
  try{baseUrl=modelCredentialDestination(config.baseUrl);credential=decrypt(key,bot.tenant_id+':'+bot.id,secret.ciphertext)}catch{throw missing()}
  if(!credential||new URL(baseUrl).pathname.replace(/\/$/,'')===platformModelPath)throw missing();
  return{baseUrl,model:config.model as string,credential,reasoningEffort:config.reasoningEffort as string|undefined};
 });
}

function usage(data:any):number|undefined{
 const u=data?.usage;
 if(!u)return;
 const {prompt_tokens:input,completion_tokens:output,total_tokens:total}=u;
 if([input,output,total].every(n=>Number.isSafeInteger(n)&&n>=0)&&total>0&&total===input+output)return total;
}

function publicFrame(data:any){
 if(data?.error)return {error:{message:'平台模型服务暂时无法完成请求',type:'platform_model_error'}};
 const {id,object,created,choices,usage}=data;
 return {id,object,created,model:platformModelId,choices,usage};
}

async function readCompletion(response:Response,byteLimit=maxResponseBytes){
 const reader=response.body?.getReader();
 if(!reader)throw invalid('平台模型没有返回数据',502);
 const decoder=new TextDecoder();
 const parts:string[]=[];
 let received=0;
 try{
  while(true){
   const chunk=await reader.read();
   if(chunk.done)break;
   received+=chunk.value.byteLength;
   if(received>byteLimit)throw invalid('平台模型响应过大',502);
   parts.push(decoder.decode(chunk.value,{stream:true}));
  }
  parts.push(decoder.decode());
  return JSON.parse(parts.join(''));
 }finally{
  await reader.cancel().catch(()=>{});
  reader.releaseLock();
 }
}

async function rejection(response:Response){
 if(response.ok)return {quota:false,retry:false,rejected:false};
 if(!response.body){const retry=[401,402,403,404,413,429,503].includes(response.status);return {quota:response.status===402,retry,rejected:retry};}
 let data:any;
 try{data=await readCompletion(response,16*1024)}catch(error){
  // Empty/HTML rejection bodies do not provide a completion. An oversized or
  // interrupted response remains unknown and is never automatically replayed.
  if(!(error instanceof SyntaxError))return {quota:false,retry:false,rejected:false};
 }
 if(data?.usage||data?.choices)return {quota:false,retry:false,rejected:false};
 const quota=response.status===402||[data?.error?.code,data?.error?.type].some(code=>quotaRejectionCodes.has(code));
 const retry=quota||[401,403,404,413,429,503].includes(response.status);
 // An explicit validation refusal has no completion to bill, but retrying
 // the same invalid contract against every provider is not a recovery.
 return {quota,retry,rejected:retry||([400,422].includes(response.status)&&typeof data?.error?.type==='string')};
}

interface CompletionFrame {choices?:{delta?:Record<string,unknown>;finish_reason?:string}[];usage?:unknown}

function hasOutput(frame:CompletionFrame){
 return frame.choices?.some(c=>Object.entries(c.delta??{}).some(([key,value])=>
  key!=='role'&&(typeof value==='string'?value.length>0:Array.isArray(value)&&value.length>0)));
}

// Match MainRead's first-output and idle phases. A client disconnect
// cannot revoke a dispatched charge, but cannot renew its wait indefinitely.
export function completionDeadline(video:boolean){
 const controller=new AbortController();
 const expire=()=>controller.abort(new DOMException('Provider timed out','TimeoutError'));
 let timer=setTimeout(expire,video?VIDEO_COMPLETION_TIMEOUT_MS-5000:180_000).unref();
 let detached=false;
 function idle(){
  if(video||controller.signal.aborted||detached)return;
  clearTimeout(timer);
  timer=setTimeout(expire,90_000).unref();
 }
 return {
  signal:controller.signal,
  progress(frame:CompletionFrame){
   if(usage(frame)!==undefined||frame.choices?.some(c=>c.finish_reason)||hasOutput(frame))idle();
  },
  detach(){detached=true},
  close(){clearTimeout(timer)},
 };
}

async function streamModel(upstream:Response,reply:FastifyReply,signal:AbortSignal,adopt:(frame:CompletionFrame)=>Promise<void>){
 if(!upstream.body)throw invalid('平台模型没有返回数据',502);
 reply.hijack();
 const out=reply.raw;
 out.writeHead(200,{'Content-Type':'text/event-stream; charset=utf-8','Cache-Control':'no-store','X-Accel-Buffering':'no'});
 const reader=upstream.body.getReader(),decoder=new TextDecoder();
 let buffer='';
 const output=async(line:string)=>{
  if(out.destroyed||out.writableEnded)return;
  if(out.write(line))return;
  const close=new AbortController();
  const abort=()=>close.abort();
  out.once('close',abort);
  try{if(!out.destroyed)await once(out,'drain',{signal:AbortSignal.any([signal,close.signal])})}catch(error){if(!close.signal.aborted)throw error}finally{out.off('close',abort)}
 };
 try{
  while(true){
   const chunk=await reader.read();
   // Drain a complete last data line even when the provider omits the
   // trailing newline. EOF alone is never a completion or usage receipt.
   buffer+=chunk.done?decoder.decode()+'\n':decoder.decode(chunk.value,{stream:true});
   let split:number;
   while((split=buffer.indexOf('\n'))>=0){
    if(split>maxFrameChars)throw new Error('platform_stream_frame_too_large');
    const line=buffer.slice(0,split);buffer=buffer.slice(split+1);
    if(!line.startsWith('data:'))continue;
    const payload=line.slice(5).trim();
    if(payload==='[DONE]'){await output('data: [DONE]\n\n');return true;}
    const frame=JSON.parse(payload);
    await adopt(frame);
    await output('data: '+JSON.stringify(publicFrame(frame))+'\n\n');
   }
   if(chunk.done)break;
   if(buffer.length>maxFrameChars)throw new Error('platform_stream_frame_too_large');
  }
  return false;
 }finally{
  await reader.cancel().catch(()=>{});
  reader.releaseLock();
  if(!out.destroyed&&!out.writableEnded)out.end();
 }
}

export function registerPlatformModel(app:FastifyInstance,db:Sql,key:Buffer,models:PlatformModels,transport=modelHttp){
 app.addHook('onReady',async()=>{await recoverCreditReceipts(db)});
 const error=(reply:FastifyReply,status:number,message:string)=>reply.code(status).send({error:{message,type:'platform_model_error'}});
 app.post(platformModelPath+'/chat/completions',{bodyLimit:16*1024*1024,config:{rateLimit:{max:180,timeWindow:'1 minute'}},onRequest:async(req,reply)=>{
  if(!await models.available())return error(reply,503,'平台模型暂不可用');
  try{await authorizedBot(db,key,req.headers.authorization||'')}catch(cause){
   const failure=cause as Error & {statusCode?:number};
   if(failure.statusCode!==401)throw cause;
   return error(reply,401,failure.message);
  }
 }},async(req:FastifyRequest,reply:FastifyReply)=>{
  const parsed=contract.safeParse(req.body);
  if(!parsed.success)return error(reply,400,'平台模型请求格式无效');
  const {max_tokens,max_completion_tokens,...request}=parsed.data;
  const outputLimit=max_completion_tokens??max_tokens??32768;
  const providers=await models.providers();
  if(!providers.length)return error(reply,503,'平台模型暂不可用');
  const bodyFor=(model:string,reasoningEffort?:string)=>JSON.stringify({...request,model,max_tokens:outputLimit,...(reasoningEffort?{reasoning_effort:reasoningEffort}:{}),...(request.stream?{stream_options:{include_usage:true}}:{})});
  let provider=providers[0];
  const firstProvider={baseUrl:provider.base_url,model:provider.model};
  const initialBody=bodyFor(firstProvider.model);
  const fallbackModelExtra=Math.max(0,...providers.map(p=>Buffer.byteLength(bodyFor(p.model))-Buffer.byteLength(initialBody)));
  const media=request.messages.some(message=>Array.isArray(message.content)&&message.content.some(part=>part?.type==='image_url'||part?.type==='input_audio'));
  // UTF-8 byte count bounds byte-tokenized text. Media uses a full-context hold.
  const hold=(media?1_048_576:Buffer.byteLength(initialBody)+fallbackModelExtra+4096)+outputLimit;
  let id:string|undefined,personal:Awaited<ReturnType<typeof personalConnection>>|undefined;
  try{id=await reserve(db,key,req.headers.authorization||'',hold)}catch(e){
   const failure=e as Error & {statusCode?:number};if(!failure.statusCode)throw e;
   if(failure.statusCode!==402)return error(reply,failure.statusCode,failure.message);
   try{personal=await personalConnection(db,key,req.headers.authorization||'')}catch(cause){const f=cause as Error & {statusCode?:number};if(!f.statusCode)throw cause;return error(reply,f.statusCode,f.message)}
  }
  let settled=false,uncertainty='transport_unconfirmed';
  const adopt=async(frame:unknown)=>{
   const used=usage(frame);
   if(!id||used===undefined||settled)return;
   await receiptCredits(db,id,used);
   await settle(db,id,used);
   settled=true;
   await models.observe(provider,'available',200).catch(()=>{});
   if(used>hold)app.log.error({reservation:id,used,hold},'platform-model provider exceeded reservation');
  };
  // An HTTP client leaving does not revoke the provider call. Keep reading for its usage receipt.
  const video=media&&req.headers['x-fishbot-model-purpose']==='video';
  const deadline=completionDeadline(video),{signal}=deadline;
  if(reply.raw.destroyed)deadline.detach();
  else reply.raw.once('close',deadline.detach);
  try{
   const send=async(baseUrl:string,credential:string,model:string)=>{
    // Select after routing, including a fallback provider with different capabilities.
    const effort=video?await videoReasoningEffort(baseUrl,credential,model,signal,transport):personal?.reasoningEffort;
    const body=bodyFor(model,effort);
    signal.throwIfAborted();
    if(id)await dispatchCredits(db,id,provider.id);
    return transport(baseUrl+'/chat/completions',{
    method:'POST',headers:{Authorization:'Bearer '+credential,'Content-Type':'application/json'},body,signal,
   })};
   let upstream=await send(personal?.baseUrl??provider.base_url,personal?.credential??models.credential(provider),personal?.model??provider.model);
   let rejected=personal?{quota:false,retry:false,rejected:false}:await rejection(upstream);
   const retryable=()=>!personal&&rejected.retry;
   for(let next=1;retryable()&&next<providers.length;next++){
    await upstream.body?.cancel().catch(()=>{});
    await models.observe(provider,rejected.quota||upstream.status===429?'limited':'failed',upstream.status).catch(()=>{});
    app.log.info({reservation:id,providerId:provider.id},'platform-model rejected; using next priority');
    if(id)await rejectedCredits(db,id);
    provider=providers[next];
    upstream=await send(provider.base_url,models.credential(provider),provider.model);
    rejected=await rejection(upstream);
   }
   if(!upstream.ok){
    if(!personal)await models.observe(provider,rejected.quota?'limited':'failed',upstream.status).catch(()=>{});
    await upstream.body?.cancel().catch(()=>{});
    if(id&&rejected.rejected){await receiptCredits(db,id,0);await settle(db,id,0);settled=true;}
    if(video&&(upstream.status===408||upstream.status===504))return error(reply,504,'视频模型网关超时，用量尚未确认');
    if(rejected.quota)return error(reply,503,'平台模型供应商额度暂不可用');
    return error(reply,upstream.status===429?429:502,personal?'自备模型服务暂时无法完成请求':'平台模型服务暂时无法完成请求');
   }
   // Keep an upstream JSON completion intact for the SDK's non-stream path.
   const jsonResponse=upstream.headers.get('content-type')?.split(';',1)[0].trim().toLowerCase()==='application/json';
   if(request.stream&&!jsonResponse){
    // Some providers attach cumulative usage to content/finish frames. Keep
    // the latest receipt until completion; never settle an intermediate total.
    let receipt:CompletionFrame|undefined;
    const completed=await streamModel(upstream,reply,signal,async frame=>{
     deadline.progress(frame);
     if(usage(frame)!==undefined)receipt=frame;
     // A later delta makes the previous total partial. [DONE] proves the
     // stream ended, not how many tokens that unmetered tail contained.
     else if(frame.usage!=null||hasOutput(frame))receipt=undefined;
    });
    const terminal=Array.isArray(receipt?.choices)&&(!receipt.choices.length||receipt.choices.some(c=>typeof c.finish_reason==='string'&&c.finish_reason.length));
    if(receipt&&(completed||terminal))await adopt(receipt);
    else if(completed)uncertainty='usage_missing';
   }else{
    const result=await readCompletion(upstream);
    await adopt(result);
    if(personal&&!Array.isArray(result?.choices))return error(reply,502,'自备模型未返回兼容的响应');
    if(!personal&&!settled){uncertainty='usage_missing';await models.observe(provider,'unconfirmed',upstream.status).catch(()=>{});return error(reply,502,'平台模型未返回可核对的用量，本次额度暂时保留')}
    return publicFrame(result);
   }
  }catch(cause){
   app.log.warn({reservation:id,providerId:personal?undefined:provider.id,error:cause instanceof Error?cause.name:'UnknownError'},'platform-model completion unconfirmed');
   if(!personal)await models.observe(provider,'unconfirmed').catch(()=>{});
   if(video&&signal.aborted&&!reply.sent&&!reply.raw.destroyed)return error(reply,504,'视频模型等待超时，用量尚未确认');
   if(!reply.sent&&!reply.raw.destroyed)return error(reply,502,personal?'自备模型未完成请求，请检查个人接口配置或稍后重试':'平台模型未完成请求，本次用量暂无法确认');
  }finally{
   deadline.close();
   reply.raw.off('close',deadline.detach);
   if(id&&!settled){
    await releaseUndispatchedCredits(db,id).catch(cause=>app.log.error({reservation:id,error:cause instanceof Error?cause.name:'UnknownError'},'platform-model undispatched release failed'));
    await unconfirmedCredits(db,id,uncertainty).catch(cause=>app.log.error({reservation:id,error:cause instanceof Error?cause.name:'UnknownError'},'platform-model reconciliation state write failed'));
    app.log.info({reservation:id},'platform-model usage was not settled from a completion receipt');
   }
  }
 });
}
