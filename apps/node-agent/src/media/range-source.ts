/** Task-owned loopback bridge. FFmpeg never receives an untrusted network URL.
 * Only a fixed, DNS-pinned Bili CDN object can be read; all reads share a budget. */
import {createServer,type ClientRequest,type IncomingMessage} from 'node:http';
import {request} from 'node:https';
import {lookup} from 'node:dns/promises';
import {randomBytes} from 'node:crypto';
import {pipeline} from 'node:stream/promises';
import {Transform} from 'node:stream';
import {mediaUrl,publicAddress} from './lifecycle.js';
import {MediaError as BiliError} from '../../../../packages/shared/media-error.js';

function raceAbort<T>(promise:Promise<T>,signal:AbortSignal):Promise<T>{
 if(signal.aborted){promise.catch(()=>{});return Promise.reject(signal.reason)}
 return new Promise<T>((resolve,reject)=>{
  let done=false;
  const onAbort=()=>{if(done)return;done=true;reject(signal.reason)};
  signal.addEventListener('abort',onAbort,{once:true});
  promise.then(
   value=>{if(done)return;done=true;signal.removeEventListener('abort',onAbort);resolve(value)},
   error=>{if(done)return;done=true;signal.removeEventListener('abort',onAbort);reject(error)}
  );
 });
}

function boundedWait(promise:Promise<unknown>,timeoutMs:number):Promise<boolean>{
 let timer:NodeJS.Timeout|undefined;
 return Promise.race([
  promise.then(()=>true,()=>true),
  new Promise<boolean>(resolve=>{timer=setTimeout(()=>resolve(false),timeoutMs);timer.unref()})
 ]).finally(()=>{if(timer)clearTimeout(timer)});
}

export async function rangeSource<T>(source:string,budget:{remaining:number;received:number},signal:AbortSignal,run:(url:string)=>Promise<T>,io:{lookup?:typeof lookup;request?:typeof request;closeTimeoutMs?:number;requestTimeoutMs?:number}={}):Promise<T>{
 const route='/'+randomBytes(24).toString('hex');let failure:unknown;
 const closeTimeoutMs=io.closeTimeoutMs??3000,requestTimeoutMs=io.requestTimeoutMs??15000;
 const controller=new AbortController(),owned=AbortSignal.any([signal,controller.signal]);
 const activeRequests=new Set<ClientRequest>(),activeStreams=new Set<IncomingMessage>();
 const open=async(value:string,range:string,requestSignal:AbortSignal,redirects=0):Promise<IncomingMessage>=>{
  requestSignal.throwIfAborted();
  const openSignal=AbortSignal.any([requestSignal,AbortSignal.timeout(requestTimeoutMs)]);
  const url=mediaUrl(value),addresses=await raceAbort((io.lookup||lookup)(url.hostname,{all:true}),openSignal);
  if(!addresses.length||addresses.some(a=>!publicAddress(a.address)))throw new BiliError('private_media_address','媒体域名解析到非公网地址');
  openSignal.throwIfAborted();
  const response=await new Promise<IncomingMessage>((resolve,reject)=>{
   let settled=false;
   const finish=(fn:()=>void)=>{if(settled)return;settled=true;openSignal.removeEventListener('abort',onAbort);activeRequests.delete(req);fn()};
   const req=(io.request||request)(url,{signal:openSignal,headers:{Range:range,Referer:'https://www.bilibili.com/','User-Agent':'Mozilla/5.0'},lookup:(_h,o:any,cb:any)=>o.all?cb(null,addresses):cb(null,addresses[0].address,addresses[0].family)},res=>finish(()=>resolve(res)));
   activeRequests.add(req);
   const onAbort=()=>{req.destroy();finish(()=>reject(openSignal.reason))};
   openSignal.addEventListener('abort',onAbort,{once:true});
   req.on('error',error=>finish(()=>reject(error)));
   req.once('close',()=>finish(()=>reject(openSignal.aborted?openSignal.reason:new BiliError('media_upstream_closed','媒体上游连接提前关闭'))));
   if(openSignal.aborted){onAbort();return}
   req.end();
  });
  activeStreams.add(response);
  const untrack=()=>activeStreams.delete(response);
  response.once('close',untrack);response.once('end',untrack);
  if([301,302,303,307,308].includes(response.statusCode||0)){
   response.destroy();if(redirects>=3||!response.headers.location)throw new BiliError('media_redirect','媒体跳转超过限制');
   return open(new URL(response.headers.location,url).href,range,requestSignal,redirects+1);
  }
  const received=/^bytes (\d+)-(\d+)\/(\d+)$/.exec(String(response.headers['content-range'])),asked=/^bytes=(\d+)-(\d+)$/.exec(range)!;
  if(response.statusCode!==206||!received||Number(received[1])!==Number(asked[1])||Number(received[2])>Number(asked[2])||Number(received[2])<Number(received[1])||Number(received[2])>=Number(received[3])||Number(response.headers['content-length'])!==Number(received[2])-Number(received[1])+1){response.destroy();throw new BiliError('media_range_required','来源不支持可核实的Range；拒绝退回整流下载')}
  return response;
 };
 const pending=new Set<Promise<void>>();
 const server=createServer((req,res)=>{
  const reqAbort=new AbortController();
  const abortClient=()=>{if(!reqAbort.signal.aborted)reqAbort.abort(new BiliError('media_client_closed','本地媒体读取连接已关闭'))};
  res.once('close',abortClient);
  if(res.destroyed||res.closed){abortClient();return}
  const reqSignal=AbortSignal.any([owned,reqAbort.signal]);
  const task=(async()=>{
   if(req.url!==route||req.method!=='GET'){res.writeHead(404).end();return}
   const match=/^bytes=(\d+)-(\d*)$/.exec(req.headers.range||'bytes=0-');
   if(!match)throw new BiliError('invalid_range','媒体范围无效');
   const start=Number(match[1]),requestedEnd=match[2]?Number(match[2]):Infinity;
   if(!Number.isSafeInteger(start)||requestedEnd<start||budget.remaining<=0)throw new BiliError('media_too_large','媒体累计网络额度不足');
   // Bound each request as well as the total. FFmpeg follows Content-Range.
   const end=Math.min(requestedEnd,start+Math.min(1048576,budget.remaining)-1);
   const upstream=await open(source,`bytes=${start}-${end}`,reqSignal);
   if(reqSignal.aborted||res.destroyed||res.closed){upstream.destroy();return}
   const cancel=()=>upstream.destroy();res.once('close',cancel);
   res.writeHead(206,{'Content-Type':'video/mp4','Accept-Ranges':'bytes','Content-Range':upstream.headers['content-range']!,...(upstream.headers['content-length']?{'Content-Length':upstream.headers['content-length']}:{})});
   try{await pipeline(upstream,new Transform({transform(chunk,_encoding,done){budget.remaining-=chunk.length;budget.received+=chunk.length;if(budget.remaining<0)done(new BiliError('media_too_large','媒体超过累计网络额度'));else done(null,chunk)}}),res,{signal:reqSignal})}finally{res.off('close',cancel);upstream.destroy();activeStreams.delete(upstream)}
  })().catch(error=>{if(!owned.aborted&&!reqAbort.signal.aborted&&!res.destroyed){failure??=error;res.destroy(error as Error)}}).finally(()=>{res.off('close',abortClient)});
  pending.add(task);void task.finally(()=>pending.delete(task));
 });
 await new Promise<void>((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve)});
 try{const result=await run(`http://127.0.0.1:${(server.address() as any).port}${route}`);if(failure)throw failure;return result}
 catch(error){throw failure??error}
 finally{
  controller.abort();
  for(const req of activeRequests)try{req.destroy()}catch{}
  for(const stream of activeStreams)try{stream.destroy()}catch{}
  server.closeAllConnections();
  const closed=new Promise<void>(resolve=>server.close(()=>resolve()));
  server.unref();
  await boundedWait(Promise.allSettled([closed,Promise.allSettled([...pending])]),closeTimeoutMs);
 }
}
